# PrintQ — Fast QR Print Queue & Shop Automation SaaS

A lightweight, slow-network-optimized multi-tenant SaaS for print, xerox, and binding shops. Customers scan a shop QR code, upload documents from their phone (no WhatsApp Web login or USB drives), choose print options, see live pricing, and pay via Cash or Counter UPI — while the shop's Windows PC agent automatically prints by priority with reusable blank sheet dividers and notifies customers via the owner's own WhatsApp.

For complete step-by-step usage, onboarding, and deployment instructions, see **[How.md](./How.md)**.

---

## Key Features

- **Zero External JS CDNs & Slow-Network Ready:** Pure vanilla HTML/JS frontends, inline SVG favicon & dynamic UPI QR (`~1.5 KB`), `GZip` compression, `ETag / 304 Not Modified` agent polling, SQLite WAL + composite indexes, and PostgreSQL 16 for VPS scale.
- **Broad Document Support:** Accepts PDF, Word (`.doc`/`.docx`), PowerPoint (`.ppt`/`.pptx`), Excel (`.xls`/`.xlsx`), OpenDocument (`.odt`/`.odp`/`.ods`), text/CSV/RTF, images (`.jpg`/`.png`/`.webp`/`.bmp`/`.gif`/`.tiff`), and `.zip` archives with LibreOffice headless + Liberation/DejaVu fonts.
- **Ready alert:** The customer's phone buzzes when the order is really marked ready (Web Push; needs HTTPS. On iPhone only while the page is open). No time guesses.
- **ID card on one page:** The customer photographs front and back; both print at card size on one A4 page.
- **Telugu & Hindi:** Language buttons on the customer page.
- **Day-end summary:** Dashboard → Reports shows today's cash, UPI and unpaid orders (days are counted in Indian time).
- **Priority Print Queue:** Defaults to `Normal`; shop owners can bump any order to `⏫ Medium` or `⚡ Urgent` anytime (including mid-queue) from `/dashboard`. The agent re-fetches the sorted queue before every print job so urgent orders print next immediately.
- **Dedicated Worker + Multi-Worker API (`backend/worker.py`):** In production Docker, `api` runs with `--workers 2` (`CONVERSION_MODE=worker`) while a dedicated `worker` container executes CPU/RAM-heavy LibreOffice conversions atomically via PostgreSQL `FOR UPDATE SKIP LOCKED` — keeping uploads & queue polling fast during college exam rushes.
- **Automated Lifecycle & Blank Separator Sheets (`agent/agent.py`):**
  - **Multi-printer shops:** the agent finds every printer on the shop PC by itself. The owner ticks which to use and what each can print in `/dashboard` → **Settings → Printers**; orders are routed per file (B&W → a B&W printer, Colour → a colour printer, A3 → an A3 printer, load-balanced when several fit), printers print in parallel, and one printer's fault (out of paper, jam) never stops the others. Owner can override any file with **Print on** in the order details. One-printer shops need no setup. Legacy `[printers]` slots in `config.ini` remain only as a safety net.
  - `python agent.py --test-print "Printer name"` prints one test page through the real print path (`--color` to test colour). Run it once per printer before going live.
  - Keeps a readable copy of every order file in `agent\cache\orders` (`Charan_2026-12-11_16-32_H-006.pdf`: customer name, order time, token). The agent deletes everything in its cache after 24 hours.
  - Drops 1 reusable blank A4 separator sheet (`blank_separator.pdf`, zero ink) between orders (or prints a text job ticket for manual binding/paper/notes).
  - Automatically advances `queued → printing → ready → collected` (`auto_collect_seconds`, default 30 minutes; paid or not).
  - Manual 1-click `💬 WhatsApp` + optional Dashboard `Auto-WhatsApp` (PC agent auto-launch defaults `false` so WhatsApp never steals focus during billing).
- **Rush-Proof Counter Payments & Optional Auto-UPI:**
  - Shop dashboard shows high-contrast `🔴 UNPAID`, `🟡 UPI CLAIMED`, or `🟢 PAID (Cash / UPI)` boxes beside every order with 1-click **`✓ Confirm UPI`** & **`💵 Cash`** primary controls, an `🔴 Unpaid (N)` filter chip, and an Unpaid guard before marking `Collected`.
  - Setting a **Shop UPI ID** displays a dynamic pre-filled UPI QR (`/s/{slug}/jobs/{token}/upi-qr.svg`) and `upi://pay` button directly to customers without gateway KYC or MDR fees.
  - Advanced, not shown in the owner UI: `POST /api/upi-webhook/{shop_slug}` (protected by its own `X-Webhook-Secret`, UTR-deduplicated) for Android SMS/notification forwarders alongside manual 1-click confirm.
- **Production Seeding Guard (`seed.py`):** `docker-compose.yml` sets `APP_ENV=production` & `ENABLE_SEED=false` so demo shops/passwords (`admin123`) are never created on a live VPS; supports `ADMIN_EMAIL` + `ADMIN_PASSWORD` clean admin bootstrapping instead.
- **Strict 3-Role Portals & Commission Tracking:**
  - **Portal Directory (`/`):** Quick links + LAN/tunnel QR URL.
  - **Customer Storefront (`/s/{slug}`):** Isolated upload, options, live queue tracker, and token+phone-verified `My Orders`.
  - **Shop Dashboard (`/dashboard`):** Queue management, live `Printer Online` status (names the faulty printer), per-shop **Printers** card, inline Pricing & Min-Order editor, Reports, Commission ledger, Settings (UPI ID + webhook details), and downloadable Shop QR poster.
  - **Platform Admin (`/admin`):** Multi-tenant shop creation, per-shop negotiable commission %, subscription plans, and monthly `Mark Settled` reconciliation.

---

## Quick Start (Local Development)

**Windows, one click:** double-click `start_lan_demo.bat`. It prepares the database, prints the addresses and starts the server.
Use `start_public_demo.bat` instead to get a public `https` address that works on mobile data (needs `cloudflared`).
Step by step for a live shop demo: `docs/DEMO_DAY.md`.

Or by hand:

```powershell
cd backend
python -m venv .venv
.venv\Scripts\activate

pip install -r requirements.txt
.venv\Scripts\python.exe -m alembic upgrade head
.venv\Scripts\python.exe seed.py

.venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000
```

| URL | Portal | Seeded Login |
| :--- | :--- | :--- |
| `http://localhost:8000/` | Portal Directory | — |
| `http://localhost:8000/s/test-shop` | Customer Order & My Orders | Public |
| `http://localhost:8000/dashboard` | Shop Owner / Staff Dashboard | `staff@test-shop.local` / `staff123` *(dev only)* |
| `http://localhost:8000/admin` | Platform Admin Console | `admin@printq.local` / `admin123` *(dev only)* |
| `http://localhost:8000/docs` | OpenAPI / Swagger Docs | — |

---

## Onboarding a new shop

**You (platform admin), from any phone:** open `/admin`, sign in, and use **Create Shop** (shop name, owner email, phone, address, setup fee, commission %: both money terms are set per shop). It shows the owner's login, a printable QR poster and a WhatsApp button to send the details. The owner's dashboard shows their fixed commission and your UPI ID, plus the setup fee until you tap **Mark paid** in the shops list.

**The owner, by themselves:** send them `/join` (the admin page has a Copy / Share button). They fill in the shop details, pay the setup fee (default ₹2,000) to your UPI ID from any UPI app or by scanning the QR, and enter the payment ID. The signup appears under **New shop signups** on `/admin`. Check the payment in your UPI app, then tap **Approve**. The shop goes live at 5% commission, and you can message the owner on WhatsApp from the same screen. Reject sends the owner your reason when they try to sign in.

**Terms and Conditions:** `/terms` is a public page with one part for shop owners and one for customers (plain text, no JavaScript; edit `frontend/terms.html`). Signup requires the "I agree" box, owners you add yourself get an **I agree** bar on their dashboard, and `/admin` shows who has agreed and when. **Connect your PC:** while the shop PC is not connected, the owner's dashboard shows a big "Connect your PC" button with a pointing hand that opens the download steps.

Set your UPI ID, name and fee once under **Let owners sign up themselves** on `/admin`. Signups stay closed until a UPI ID is saved. There is no payment gateway: you confirm each payment yourself. New signups also send a Telegram alert if Telegram is configured.

**Connecting the shop printers:** on the shop PC, open the dashboard → **Settings → Connect your shop PC → Download PrintQ for this shop**, extract the zip and double-click **PrintQ**. A box says it is connected, the page turns green, and the printers appear on their own. There is nothing to type: the zip already has that shop's address and key. You can do the same for any shop from `/admin` with the **💻 PC app** button. The server fetches the latest release of the app from GitHub (build it once under Actions → **Build shop PC app** → Run workflow) and adds each shop's `config.ini`.

---

## Shop Agent Setup (Windows / CUPS)

1. Install **SumatraPDF** (`https://www.sumatrapdfreader.org/`) on the shop's Windows PC (on Linux/macOS, CUPS `lp` is used).
2. Run the 2-minute interactive wizard:
   ```powershell
   cd agent
   python agent.py --setup
   ```
   Set the Cloud Server URL, the Shop pairing code (the downloaded app already has one inside and pairs by itself), separator sheet, auto-WhatsApp, and auto-collect delay. Printers are found automatically — choose which to use in `/dashboard` → **Settings → Printers**.
   For developers, with no questions: `python agent.py --setup --server https://your-site --code PQ-1-A1B2-C3D4` (admin → **🔑 Code** makes the code).
3. Start the agent:
   ```powershell
   python agent.py
   ```
   Or build a standalone Windows executable using `agent\build.bat` (`dist\PrintQAgent.exe`).

---

## Production Deploy (VPS + Docker + Caddy HTTPS)

PrintQ ships ready for VPS deployment (`docker-compose.yml` + `Caddyfile` + PostgreSQL 16):

```bash
# On VPS: copy example env and set SITE_ADDRESS, POSTGRES_PASSWORD, SECRET_KEY
cp .env.example .env

# Start PostgreSQL, 2 FastAPI workers, dedicated LibreOffice worker, and Caddy HTTPS
docker compose up -d --build
```

For full VPS setup, `ENABLE_SEED=false` + `ADMIN_EMAIL` bootstrap, DNS, and Caddy configuration, see [How.md](./How.md) and [DEPLOYMENT_GUIDE.md](./DEPLOYMENT_GUIDE.md).

---

## Running Tests

```powershell
# All backend unit + live API integration tests (49 tests)
cd backend
.venv\Scripts\pytest.exe tests/ -v --tb=short

# Print agent smoke test against running server on port 8000
cd ..\agent
..\backend\.venv\Scripts\python.exe test_agent.py --port 8000
```

---

## Project Structure

```
printq/
├── backend/
│   ├── alembic/                 # Alembic schema migrations
│   ├── app/
│   │   ├── main.py              # FastAPI app, GZip middleware, portal routes
│   │   ├── config.py            # Environment settings
│   │   ├── database.py          # SQLite WAL / PostgreSQL engine & session
│   │   ├── models.py            # 11 ORM models + composite indexes
│   │   ├── schemas.py           # Pydantic v2 schemas
│   │   ├── auth.py              # JWT auth + HMAC signed thumbnail URLs
│   │   ├── network.py           # LAN / X-Forwarded-Host base URL resolver
│   │   ├── pricing.py           # Deterministic pricing & page-range engine
│   │   ├── file_handler.py      # PDF/Office/image/ZIP conversion & thumbnails
│   │   ├── tasks.py             # Semaphore-bounded background file processing
│   │   ├── cleanup.py           # Hourly expired-file cleanup scheduler
│   │   └── routers/
│   │       ├── shop_public.py   # /s/{slug}/* consumer storefront, pay-intent, UPI QR
│   │       ├── jobs.py          # /api/jobs/* agent polling (ETag/304) & status
│   │       ├── dashboard.py     # /api/dashboard/* staff queue, priority, payment, settings
│   │       ├── admin.py         # /api/admin/* shops, commission %, monthly settlement
│   │       ├── payments.py      # /api/upi-webhook/{slug} (UPI SMS forwarder)
│   │       └── qr.py            # /api/shop/{slug}/qr.png downloadable poster
│   ├── tests/                   # test_pricing.py + test_api.py (49 tests)
│   ├── seed.py                  # Dev seeder (guarded by ENABLE_SEED in prod)
│   ├── worker.py                # Dedicated LibreOffice/PDF conversion + cleanup worker
│   └── Dockerfile               # Python 3.11 + LibreOffice + Liberation/DejaVu fonts
├── agent/
│   ├── agent.py                 # Shop print agent, separator PDF, WhatsApp, auto-collect
│   ├── test_agent.py            # Live agent smoke tests
│   └── build.bat                # PyInstaller Windows build script
├── frontend/
│   ├── portal.html              # / Portal Directory
│   ├── index.html               # /s/{slug} Customer upload, UPI QR & My Orders
│   ├── dashboard.html           # /dashboard Shop queue, priority, Paid/Unpaid, pricing
│   └── admin.html               # /admin Platform shop & commission management
├── docker-compose.yml           # PostgreSQL 16 + FastAPI + Caddy 2 HTTPS
├── Caddyfile                    # Automatic HTTPS reverse proxy (600MB upload limit)
├── How.md                       # Complete user & operations guide
└── README.md
```

### Automated checks (no printer needed)
```powershell
cd backend; pytest -q            # server (SQLite; CI also runs it on PostgreSQL 16, see AGENTS.md)
cd ..; pytest agent -q           # agent (fake printers)
python tools\netsim\browser_resilience.py   # real browser: offline upload resume, offline dashboard clicks, slow 3G
python tools\netsim\e2e_fake_printers.py    # real server + real agent, two fake printers
```
Capacity: see `docs/CAPACITY.md` (how many shops one server handles) and `tools/netsim/load_test.py` (needs a throwaway Postgres: `LOADTEST_DATABASE_URL=postgresql+psycopg2://... python ../tools/netsim/load_test.py`, run from `backend`).

The two `tools\netsim` scripts need `pip install playwright` + `playwright install chromium`; set `BACKEND_PYTHON` to the backend venv's python.
