# PrintQ — QR-Based Print Shop SaaS

A production-ready multi-tenant SaaS for xerox/print/binding shops. Customers scan a shop QR code → upload files → pick options → see live price → submit. The shop agent auto-prints with the correct settings.

---

## Quick Start (Dev)

```powershell
cd backend
python -m venv .venv
.venv\Scripts\activate

pip install -r requirements.txt
python seed.py

uvicorn app.main:app --reload --port 8000
```

| URL | Purpose |
|-----|---------|
| `http://localhost:8000/s/test-shop` | Customer upload page |
| `http://localhost:8000/dashboard` | Staff dashboard |
| `http://localhost:8000/admin` | Admin panel |
| `http://localhost:8000/docs` | API docs |

**Default credentials**
- Staff: `staff@test-shop.local` / `staff123`
- Admin: `admin@printq.local` / `admin123`

---

## Architecture

```
Customer (phone browser)
        ↓  HTTPS
  Cloud API (FastAPI + SQLite/PostgreSQL + file storage)
        ↓  polls every 3–5 s
  Shop Agent (Windows PC)  →  SumatraPDF  →  Printer
```

---

## Project Structure

```
printq/
├── backend/
│   ├── app/
│   │   ├── main.py          # FastAPI app, routers, lifespan
│   │   ├── config.py        # Settings (pydantic-settings, .env)
│   │   ├── database.py      # SQLAlchemy engine + session
│   │   ├── models.py        # ORM models
│   │   ├── schemas.py       # Pydantic schemas
│   │   ├── auth.py          # JWT + bcrypt
│   │   ├── pricing.py       # Pure pricing engine (unit-tested)
│   │   ├── file_handler.py  # Upload, PDF conversion, thumbnails
│   │   ├── tasks.py         # Background: convert → count → price
│   │   ├── cleanup.py       # Auto-delete old files (runs hourly)
│   │   └── routers/
│   │       ├── shop_public.py  # /s/{slug}/* — customer-facing
│   │       ├── jobs.py         # /api/jobs/* — agent API
│   │       ├── dashboard.py    # /api/dashboard/* — staff JWT
│   │       ├── admin.py        # /api/admin/* — admin JWT
│   │       ├── payments.py     # /api/payments/* — Razorpay
│   │       └── qr.py           # /api/shop/{slug}/qr.png
│   ├── seed.py              # Creates test shop + users + pricing
│   ├── requirements.txt
│   ├── .env.example         # Copy to .env and fill in secrets
│   └── Dockerfile
├── agent/
│   ├── agent.py             # Shop agent (polls → prints → reports)
│   ├── config.ini           # Server URL, API key, printer names
│   ├── build.bat            # PyInstaller → dist/PrintQAgent.exe
│   ├── test_agent.py        # Smoke test
│   └── requirements_agent.txt
├── frontend/
│   ├── index.html           # Customer upload + order page
│   ├── dashboard.html       # Staff queue + pricing + settings
│   └── admin.html           # Admin panel (create shops, GMV)
├── docker-compose.yml
└── README.md
```

---

## Milestones

| # | Milestone | Status |
|---|-----------|--------|
| 1 | Core MVP (upload, pricing, queue) | ✅ Done |
| 2 | Shop Agent (poll, print, ticket) | ✅ Done |
| 3 | Multi-tenant + auth + QR poster | ✅ Done |
| 4 | Payments + 5% commission (Razorpay) | ✅ Done |
| 5 | Polish (live status, notifications, auto-delete) | ✅ Done |
| 6 | Docker + packaging (PyInstaller) | ✅ Done |
| 7 | Admin panel + subscription plans | ✅ Done |

---

## Running Tests

```powershell
# Unit tests (no network, runs in sandbox)
cd backend
.venv\Scripts\pytest tests/test_pricing.py -v

# API integration tests (requires port binding)
.venv\Scripts\pytest tests/test_api.py -v
```

---

## Shop Agent Setup

1. Download `SumatraPDF` from https://www.sumatrapdfreader.org/ and install it.
2. Edit `agent/config.ini`:
   - Set `url` to your cloud server URL
   - Set `api_key` from your shop dashboard → Settings → API Key
   - Set `bw` and `color` to your Windows printer names (exactly as shown in Devices & Printers)
3. Run: `python agent/agent.py`
4. For auto-start: `python agent/agent.py --install-autostart`

**Build .exe for distribution:**
```bat
cd agent
build.bat
# Output: dist\PrintQAgent.exe
```

---

## Payments (Razorpay)

1. Create a Razorpay account at https://dashboard.razorpay.com
2. Copy your Key ID and Secret to `.env`
3. For split payments: set up a Razorpay Route linked account for each shop, then set `razorpay_account_id` on the Shop record via admin API.
4. Set webhook URL to `https://your-domain.com/api/payments/webhook` in Razorpay dashboard.

**Demo mode:** If `RAZORPAY_KEY_ID=rzp_test_XXXX`, payments run in demo mode (no real money moves, useful for testing).

---

## Production Deploy

```bash
# Copy and fill in secrets
cp backend/.env.example backend/.env
# Edit backend/.env — set SECRET_KEY, BASE_URL, RAZORPAY_* etc.

docker compose up -d
docker compose exec api python seed.py
```

For HTTPS: use Caddy (uncomment in docker-compose.yml) or Nginx with Let's Encrypt.

---

## Commission & Monetisation

- Platform earns **5%** on every job (configurable per shop).
- **Online payments:** Razorpay Route auto-splits 95% → shop, 5% → platform.
- **Counter/cash:** Commission ledger entry created at job time. Shop dashboard shows "Commission due". Monthly invoice generated for settlement.
- All commission tracked in `commission_ledger` table. View in admin panel.

---

## Security

- Files stored with random UUIDs, never publicly browsable.
- Signed short-lived URLs for thumbnails (TODO: add presigned S3 for prod).
- Auto-delete after 24h (configurable).
- Per-shop data isolation enforced at every query.
- Rate limiting: add nginx `limit_req` or use a WAF in production.
- HTTPS enforced via Caddy/Nginx.
