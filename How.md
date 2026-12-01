# PrintQ — Complete User & Technical Guide

**PrintQ** is a multi-tenant, slow-network-optimized QR Print Queue & Shop Automation platform built for print/xerox shops. Customers scan a QR code on their own phone, upload files cleanly without WhatsApp Web or USB drives, and track live print & payment status — while the shop's PC agent prints automatically with smart priority ordering and blank sheet dividers.

---

## 1. Portals & Roles (Strict 3-Portal Separation)

| Role | URL Path | Purpose | Seeded Dev Credentials |
| :--- | :--- | :--- | :--- |
| **Portal Directory** | `/` | Quick directory showing all 3 portals + LAN/tunnel QR URL | Public |
| **Consumer Storefront** | `/s/{shop_slug}` | Upload files, customize print options, view price, pay UPI/Cash, track live queue & **My Orders** | e.g. `/s/test-shop` |
| **Shop Owner / Staff Dashboard** | `/dashboard` | Live print queue, Priority selector, Paid/Unpaid toggle, Auto-Print, Auto-WhatsApp, Pricing & Settings, Reports, QR poster | `staff@test-shop.local` / `staff123` |
| **Platform Admin Console** | `/admin` | Onboard new shops, adjust per-shop commission % & plans, collect/settle monthly platform commissions | `admin@printq.local` / `admin123` |

---

## 2. End-to-End Workflow (How Everything Works)

```
Customer Phone                   PrintQ Server (FastAPI)              Shop Windows PC (agent.py)
──────────────                   ───────────────────────              ──────────────────────────
1. Scan Shop QR ─────────────► Serves lightweight /s/{slug} HTML
   (/s/{slug})                   (no external JS CDNs, gzip enabled)

2. Upload PDF/DOCX/PPT/IMG ──► Async convert to PDF + page count 
   & pick print options          + itemized ₹ price preview (min_order enforced)

3. Place Order (counter) ────► Creates Job (status="queued",
                                 priority=0 Normal, payment_status="unpaid")
                                                │
4. Poll /jobs/{token}/status ◄──────────────────┼───── Poll ETag /api/jobs (every 3s,
   & My Orders tab                              │      returns 304 Not Modified when idle)
                                                │
                                                └────► 5. Pick top-1 job (Urgent → Medium → Normal)
                                                          PATCH status="printing"
                                                          Print to B&W / Colour / A3 printer
                                                          Drop 1 blank A4 separator sheet (zero ink)
                                                          PATCH status="ready"
                                                          Open Shop Owner WhatsApp (whatsapp://send)
                                                          Auto-collect after delay (→ "collected")
```

### Detailed Feature Breakdown

#### A. Supported File Formats & Auto-Cleanup
- **Accepted formats:** `.pdf`, `.doc`, `.docx`, `.ppt`, `.pptx`, `.xls`, `.xlsx`, `.odt`, `.odp`, `.ods`, `.txt`, `.csv`, `.rtf`, `.jpg`, `.jpeg`, `.png`, `.webp`, `.bmp`, `.gif`, `.tiff`, `.zip`.
- **Limits:** Default up to `500 MB` per file, `1024 MB` total per job, `20` files per order. Uses chunked uploads (`/upload-chunk/*`) cleanly for larger files.
- **Privacy:** Uploaded files and converted PDFs are **not mounted publicly** and are automatically purged after `24` hours (`AUTO_DELETE_HOURS=24`). Thumbnails use short-lived HMAC tokens.

#### B. Order Priority Queue (`Normal` / `Medium` / `Urgent`)
- **Default is always `Normal` (`0`):** Customers cannot self-mark urgent orders.
- **Change anytime, including mid-queue:** In `/dashboard`, the shop owner sees a **Priority** dropdown beside every order (`Normal`, `⏫ Medium`, `⚡ Urgent`) calling `PATCH /api/dashboard/jobs/{id}/priority`.
- **Immediate cut-in:** `agent.py` fetches the freshly sorted queue (`Urgent → Medium → Normal`, FIFO within same level) before every single print job, so bumping an order while another job finishes puts the urgent order **next** immediately, and updates `queue_position` & ETA on the customer's phone.

#### C. Printing Agent (`agent/agent.py`) & Blank Separator Sheets
- **Printer routing:** Automatically sends B&W jobs to the B&W printer, Colour jobs to the Colour printer, and A3 sheets to the A3 printer via `SumatraPDF.exe` (Windows) or `lp` (CUPS on Linux/macOS).
- **Reusable separator sheet:** When `separator_page = true`, the agent drops a single completely blank A4 PDF (`blank_separator.pdf`, 303 bytes, zero ink) after each order so stacked hardcopies stay cleanly separated and the blank sheets can be reloaded back into the paper tray. For orders with binding/special paper/notes, it prints a text Job Ticket instead.
- **Idempotency (No duplicate ghost prints):** Local `agent_state.db` records `(job_id, print_attempt)` across `printed`, `ready`, and `collected` states. Clicking `Reprint` increments `print_attempt` on the server so reprints work cleanly without accidental double-prints.
- **Automatic Lifecycle (`printing → ready → collected`):** Once printing completes, the agent sets `ready`, starts the `auto_collect_seconds` timer (default `120s`, set `-1` for manual collection only), and automatically marks `collected` once the pickup window elapses.

#### D. Shop Owner Direct WhatsApp Notification
- **Print Agent (`auto_whatsapp = true`):** Immediately when an order finishes printing and becomes `ready`, the shop PC opens `whatsapp://send?phone=91<10digits>&text=...` inside the shop owner's own **WhatsApp Desktop** app (with `https://wa.me/...` fallback), pre-filled with the customer's Token and ₹ total.
- **Browser Dashboard (`Auto-WhatsApp` toggle):** Enabling `Auto-WhatsApp` in `/dashboard` automatically opens pre-filled `https://wa.me/91...` from the shop owner's browser when an order flips to `ready`, plus every row has a manual `💬 WhatsApp` button.

#### E. Rush-Proof `Paid / Unpaid` Counter Control & Zero-KYC Auto-UPI
1. **Shop Owner Payment Box (`/dashboard`):**
   - Every row shows **`🔴 UNPAID`**, **`🟡 UPI CLAIMED`** (with last-4/UTR if entered), or **`🟢 PAID (Cash / UPI)`**.
   - Owner marks cash paid in 1 click (`💵 Cash`), confirms UPI (`📲 UPI` / `✓ Confirm UPI`), or clicks `Undo` if tapped by mistake.
   - **`🔴 Unpaid (N)`** toolbar chip filters only unpaid orders during peak rush.
   - **Anti-Escape Guard:** Clicking `Collected` on any unpaid order triggers a confirmation warning (`Token X (₹Y) is still UNPAID!`).
2. **Customer Payment Box (`/s/{shop_slug}` Confirmation & `My Orders`):**
   - If the shop owner entered a **UPI ID** (e.g. `myshop@okicici`) in **Settings**, the customer gets a **"Pay ₹XX via UPI App"** button + inline **"Show UPI QR"** (`/s/{slug}/jobs/{token}/upi-qr.svg`, pre-filled exact ₹ amount and `PrintQ-{token}` remark).
   - Customer can tap **"✓ I Paid via UPI"** (switches order to `🟡 Verifying UPI` — never self-marks `paid`) or **"💵 Paying Cash"** (`POST /s/{slug}/jobs/{token}/pay-intent`, phone-verified).
3. **Optional Auto-UPI Webhook (`POST /api/upi-webhook/{shop_slug}`):**
   - Visible with shop `X-API-Key` in **Dashboard → Settings**.
   - An Android SMS / notification forwarder app on the shop owner's phone forwards incoming bank/UPI alerts (`amount`, `12-digit UTR`, `PrintQ-{token}`, or `raw_text`) to `POST /api/upi-webhook/{shop_slug}`.
   - PrintQ deduplicates by `upi_utr`, matches unique unpaid orders, and automatically flips `🔴 UNPAID` → `🟢 PAID (UPI)`.

---

## 3. How to Use (Quick Setup Guides)

### A. Shop Owner Setup (5 Minutes at Shop)
1. **Create Shop in Admin (`/admin`):** Log in to `/admin`, click **Add Shop**, enter Shop Name, Owner Email, negotiated `Commission %`, and `Plan`. Note the generated `Shop Slug`, temporary password, and `X-API-Key` (you can also view `X-API-Key` later inside `/dashboard` → **Settings**).
2. **Configure Shop Dashboard (`/dashboard`):**
   - Log in with the owner credentials.
   - **Pricing Tab:** Set B&W/Colour single/double rates, binding fees, paper options, and **Minimum Order Charge**.
   - **Settings Tab:** Enter the shop's **UPI ID** (e.g. `shopname@okicici`) and ensure **Shop Open** is toggled ON.
   - **QR Code Tab:** Download/print the counter QR poster (`GET /api/shop/{slug}/qr.png`) and stick it on the counter/desk.
   - **Queue Toolbar:** Toggle **Auto-Print** ON (prints automatically) and optionally **Auto-WhatsApp** ON.
3. **Install & Configure Print Agent on Shop Windows PC:**
   - Install **SumatraPDF** (and add to `PATH` or configure `sumatra_path` in `agent/config.ini`).
   - Run the interactive setup wizard:
     ```powershell
     cd agent
     python agent.py --setup
     ```
     - Enter Cloud Server URL (e.g., `https://your-domain.com`) and the shop's `X-API-Key`.
     - Select B&W, Colour, and A3 printers from the auto-detected list.
     - Keep blank separator sheet (`Y`), auto-WhatsApp (`Y`), auto-collect (`120` seconds, or `-1` for manual), and Windows startup auto-start (`Y`).
   - Start the agent:
     ```powershell
     python agent.py
     ```
   - Confirm the top bar in `/dashboard` shows **green `Printer Online`**.
4. *(Optional)* **Auto-UPI Android Bridge:** Install an Android SMS/Notification forwarder on the shop owner's phone pointing `POST` requests to `https://your-domain.com/api/upi-webhook/{shop_slug}` with header `X-API-Key: <shop_api_key>` and JSON body `{"raw_text": "<notification text>"}`.

### B. Running Locally (Development / Shop Demo)
1. **Start Backend Server:**
   ```powershell
   cd backend
   .venv\Scripts\python.exe -m alembic upgrade head
   .venv\Scripts\python.exe seed.py
   .venv\Scripts\uvicorn.exe app.main:app --host 0.0.0.0 --port 8000
   ```
2. **Verify Tests & Smoke Checks:**
   ```powershell
   cd backend
   .venv\Scripts\pytest.exe tests/ -v --tb=short
   cd ..\agent
   ..\backend\.venv\Scripts\python.exe test_agent.py --port 8000
   ```

### C. Deploying to Production VPS (Docker + PostgreSQL + Caddy HTTPS)
Files included in repository root: `docker-compose.yml`, `Caddyfile`, `.env.example`, `backend/Dockerfile`.
1. Point your domain's DNS `A` record to your VPS public IP (e.g. DigitalOcean Bangalore / AWS Lightsail Mumbai).
2. Copy `.env.example` to `.env` on the VPS and set strong values:
   - `SITE_ADDRESS=your-domain.com` (Caddy automatically provisions & renews Let's Encrypt HTTPS certificates)
   - `POSTGRES_PASSWORD=<strong-password>`
   - `SECRET_KEY=<long-random-secret>`
3. Launch the stack:
   ```bash
   docker compose up -d --build
   ```
   The API container automatically runs `alembic upgrade head && python seed.py && uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1`, backed by PostgreSQL 16 and LibreOffice + Liberation/DejaVu fonts for faithful Office document conversion.
4. Immediately log in to `https://your-domain.com/admin` and change seeded passwords or create production shop accounts.
