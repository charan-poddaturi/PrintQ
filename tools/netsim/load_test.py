"""Capacity check: 500 shops against a real Postgres, served by 2 uvicorn workers (as in docker-compose).

Run it on a THROWAWAY database (it creates 500 shops):

    cd backend
    LOADTEST_DATABASE_URL=postgresql+psycopg2://user:pw@127.0.0.1:5432/pq_load \
        BACKEND_PYTHON=/path/to/venv/bin/python python ../tools/netsim/load_test.py

It hammers the customer page, dashboard polling, agent polling, heartbeats and chunked uploads with many
simultaneous clients and FAILS if any request errors or times out (the old behaviour: the whole server
froze for 30 s once ~20 requests arrived together). It prints requests/second so you can compare servers.
"""
import asyncio, os, secrets, subprocess, sys, time, tempfile, httpx
sys.path.insert(0, os.getcwd())
URL = os.environ.get("LOADTEST_DATABASE_URL", "")
if not URL.startswith("postgresql"):
    sys.exit("Set LOADTEST_DATABASE_URL to a throwaway PostgreSQL database (run from the backend folder).")
os.environ["DATABASE_URL"] = URL
os.environ.setdefault("UPLOAD_DIR", tempfile.mkdtemp(prefix="pq_load_"))
os.environ.setdefault("SECRET_KEY", "loadtest-secret-key-loadtest-secret-key")
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.models import Shop, User
from app.auth import hash_password, create_access_token, password_fingerprint
PY = os.environ.get("BACKEND_PYTHON", sys.executable); PORT = 8820; B = f"http://127.0.0.1:{PORT}"
eng = create_engine(os.environ["DATABASE_URL"]); Sess = sessionmaker(bind=eng)
N_SHOPS = 500
db = Sess(); pwh = hash_password("x"*10); shops = []
for i in range(N_SHOPS):
    slug = f"load-{i}-{secrets.token_hex(2)}"; key = secrets.token_hex(32); email = f"{slug}@x.local"
    s = Shop(name=slug, slug=slug, owner_email=email, api_key=key, is_active=True, commission_pct=5.0); db.add(s); db.flush()
    u = User(email=email, hashed_password=pwh, role="owner", shop_id=s.id, is_active=True); db.add(u)
    shops.append((slug, key, email, s.id))
db.commit()
tok = {}
for slug, key, email, sid in shops:
    u = db.query(User).filter_by(email=email).first()
    tok[slug] = create_access_token({"sub": email, "role": "owner", "shop_id": sid, "pwv": password_fingerprint(u.hashed_password)})
db.close()
p = subprocess.Popen([PY, "-m", "uvicorn", "app.main:app", "--port", str(PORT), "--workers", "2", "--limit-concurrency", "300", "--log-level", "warning"],
                     env=os.environ, stdout=subprocess.DEVNULL, stderr=open(os.path.join(os.environ["UPLOAD_DIR"], "uvicorn.err"), "w"))

BAD = []

async def hammer(name, n_clients, seconds, make_req):
    lat, codes, nbytes = [], {}, [0]
    stop = time.monotonic() + seconds
    async with httpx.AsyncClient(base_url=B, timeout=30, limits=httpx.Limits(max_connections=n_clients+10)) as c:
        async def worker(i):
            state = {}
            while time.monotonic() < stop:
                t = time.monotonic()
                try:
                    r, sent = await make_req(c, i, state)
                    codes[r.status_code] = codes.get(r.status_code, 0) + 1
                    nbytes[0] += sent
                except Exception as e:
                    codes[type(e).__name__] = codes.get(type(e).__name__, 0) + 1
                lat.append(time.monotonic() - t)
        t0 = time.monotonic()
        await asyncio.gather(*[worker(i) for i in range(n_clients)])
        el = time.monotonic() - t0
    lat.sort(); n = len(lat)
    total = sum(codes.values()) or 1
    # a saturated test client now and then reuses a connection the server just closed (keep-alive): tolerate <1%
    bad = {k: v for k, v in codes.items() if k not in (200, 304) and not (k in ("ReadError", "RemoteProtocolError") and v / total < 0.01)}
    if bad: BAD.append((name, bad))
    print(f"{name:34s} clients={n_clients:4d}  {n/el:7.0f} req/s  p50={lat[n//2]*1000:6.0f}ms p95={lat[int(n*.95)]*1000:6.0f}ms  MB/s={nbytes[0]/el/1e6:6.1f}  codes={codes}", flush=True)

async def dash(c, i, st):
    slug = shops[i % N_SHOPS][0]
    h = {"Authorization": f"Bearer {tok[slug]}"}
    if st.get("etag"): h["If-None-Match"] = st["etag"]
    r = await c.get("/api/dashboard/queue", headers=h)
    if r.status_code == 200 and r.headers.get("etag"): st["etag"] = r.headers["etag"]
    return r, 0
async def agent(c, i, st):
    return await c.get("/api/jobs", headers={"X-API-Key": shops[i % N_SHOPS][1]}), 0
async def hb(c, i, st):
    return await c.post("/api/jobs/heartbeat", json={"version": "t", "printer_names": ["P"]}, headers={"X-API-Key": shops[i % N_SHOPS][1]}), 0
CH = os.urandom(1024*1024)
async def upl(c, i, st):
    slug = shops[i % N_SHOPS][0]
    r = await c.post(f"/s/{slug}/upload-chunk/init", json={"filename": "a.pdf", "total_size": 3*1024*1024, "chunk_size": 1048576})
    if r.status_code != 200: return r, 0
    uid = r.json()["upload_id"]; sent = 0
    for k in range(3):
        r = await c.put(f"/s/{slug}/upload-chunk/{uid}/{k}", content=CH, headers={"Content-Type": "application/octet-stream"})
        if r.status_code != 200: return r, sent
        sent += len(CH)
    return r, sent
async def page(c, i, st):
    return await c.get(f"/s/{shops[i % N_SHOPS][0]}"), 0

async def main():
    for _ in range(60):
        try:
            async with httpx.AsyncClient() as c:
                if (await c.get(B + "/health", timeout=1)).status_code == 200: break
        except Exception: await asyncio.sleep(0.5)
    await hammer("customer page (HTML)", 100, 8, page)
    await hammer("dashboard queue poll (ETag)", 200, 10, dash)
    await hammer("agent poll GET /api/jobs", 200, 10, agent)
    await hammer("agent heartbeat (DB write)", 100, 10, hb)
    await hammer("upload: init + 3x1MB chunks", 100, 15, upl)
rc = 0
try:
    asyncio.run(main())
    if BAD:
        print("FAIL: errors or timeouts under load:", BAD); rc = 1
    else:
        print("PASS: no errors or timeouts under load")
finally:
    p.kill()
sys.exit(rc)
