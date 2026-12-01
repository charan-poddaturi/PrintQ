# PrintQ — Free Cloud Deployment & System Design Guide

## 1. Best $0/Month (Free) Deployment Options

### Option A: Render Free Tier (Easiest — GitHub Push -> Live HTTPS URL)
1. Push the `printq/` repository to GitHub.
2. Go to [render.com](https://render.com) → **New → Blueprint** → select your repo (uses `render.yaml`).
3. Click **Apply** — Render builds `backend/Dockerfile` (includes LibreOffice + Poppler), creates a free PostgreSQL DB, seeds `test-shop`, and gives you a permanent `https://printq.onrender.com` URL.
- **Pros:** $0/mo, auto-HTTPS, custom domain supported, PostgreSQL included.
- **Free-tier trade-offs:** Spins down after 15 min idle (~30–50s cold wake-up on first scan) and Render Free PostgreSQL expires after 30 days unless switched to **Neon.tech Free** (`0.5 GB` permanent free PostgreSQL — just paste Neon's `DATABASE_URL` into Render env vars).

### Option B: Koyeb Free + Neon Free (Zero DB Expiry, Fast Global Edge)
1. Create a free PostgreSQL DB at [neon.tech](https://neon.tech) and copy its `DATABASE_URL`.
2. Deploy `backend/Dockerfile` on [koyeb.com](https://www.koyeb.com) (Free Web Service, 512 MB RAM) setting `DATABASE_URL`, `SECRET_KEY`, and `UPLOAD_DIR=/tmp/printq_uploads`.

### Option C: VPS (DigitalOcean Bangalore / AWS Lightsail Mumbai) + Docker + Caddy — Recommended Production Setup
1. Spin up an Ubuntu 22.04/24.04 VPS in **Bangalore (`blr1`)** or **Mumbai (`ap-south-1`)** (1 GB+ RAM recommended; open ports `22`, `80`, `443`).
2. SSH into your VPS and run:
```bash
git clone https://github.com/charan-poddaturi/PrintQ.git
cd PrintQ
chmod +x vps_setup.sh
./vps_setup.sh
```
3. `vps_setup.sh` installs Docker, generates strong secrets in `.env`, starts **PostgreSQL 16 + FastAPI (with LibreOffice) + Caddy**, runs `alembic upgrade head`, and seeds the initial shop.
   - Enter your domain (e.g. `printq.in` pointed via A-record to your VPS IP) for automatic Let's Encrypt HTTPS, **or** press Enter to test over HTTP on `http://<VPS_IP>/`.

---

## 2. System Design & Performance Architecture Applied

| Layer | Optimization Implemented | Why It Matters |
|---|---|---|
| **Network / 3G** | `GZipMiddleware(minimum_size=500)` + 2 MB chunked upload w/ retry | Cuts HTML/JSON payloads by ~70–80% on mobile 3G and prevents large-upload timeouts |
| **Agent Polling** | `ETag` + `304 Not Modified` on `GET /api/jobs` | Idle 3-second agent polls transfer 0 JSON bytes and skip file serialization |
| **Database Queries** | Batch `GROUP BY` in `/queue`, batch `.in_()` maps in `jobs.py` | Eliminates 100+ N+1 queries per poll (`101 -> 2` queries on dashboard queue) |
| **Database Engine** | Composite index `(shop_id, status, created_at)` + FK indexes; SQLite WAL mode + `pool_pre_ping` / `pool_recycle=300` | Keeps queries fast at scale and avoids stale connection drops on serverless Postgres (Neon) |
| **Memory (512 MB Free Tier)** | `_CONVERSION_SEMAPHORE = Semaphore(1)` + `gc.collect()` in `tasks.py` + 1 MB streaming uploads | Serializes heavy LibreOffice conversions and streams uploads to disk so 512 MB RAM containers don't OOM |
| **CPU / QR Caching** | In-memory QR poster PNG cache + `Cache-Control: public, max-age=300` | Avoids regenerating PIL/QR images on repeated views |
| **Security & Privacy** | No public `/uploads` mount; HMAC-signed thumbnails; JWT-protected PDF downloads; 24h auto-delete cleanup | Prevents unauthorized access to Aadhaar/marksheet PDFs |
