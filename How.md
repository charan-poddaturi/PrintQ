# PrintQ — Complete User & Technical Guide

**PrintQ** is a multi-tenant, slow-network-optimized QR Print Queue & Shop Automation platform built for print/xerox shops. Customers scan a QR code on their own phone, upload files cleanly without WhatsApp Web or USB drives, and track live print & payment status — while the shop's PC agent prints automatically with smart priority ordering and blank sheet dividers.

---

## 1. Portals & Roles (Strict 3-Portal Separation)

| Role | URL Path | Purpose | Seeded Dev Credentials |
| :--- | :--- | :--- | :--- |
| **Portal Directory** | `/` | Quick directory showing all 3 portals + LAN/tunnel QR URL | Public |
| **Consumer Storefront** | `/s/{shop_slug}` | Upload files, customize print options, view price, pay UPI/Cash, track live queue & **My Orders** | e.g. `/s/test-shop` |
| **Shop Owner / Staff Dashboard** | `/dashboard` | Live print queue, Priority selector, Paid/Unpaid toggle, Auto-Print, Auto-WhatsApp, Pricing & Settings, Reports, QR poster | `staff@test-shop.local` / `staff123` |
| **Platform Admin Console** | `/admin` | Onboard new shops (or approve owners who signed up and paid at `/join`), set the setup-fee UPI ID, adjust per-shop commission %, collect/settle monthly platform commissions | `admin@printq.local` / `admin123` |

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
- **Limits:** A new shop accepts up to `100 MB` per file (raise one shop up to the server ceiling `MAX_FILE_SIZE_MB`, default `500`), `300 MB` total per order, `20` files per order. Uses chunked uploads (`/upload-chunk/*`) cleanly for larger files. To protect the shared disk, each shop can receive `5000 MB` a day, one network `2000 MB` a day, and uploads pause (503) when less than `2048 MB` of disk is free (`UPLOAD_DAILY_MB_PER_SHOP`, `UPLOAD_DAILY_MB_PER_IP`, `MIN_FREE_DISK_MB`).
- **Privacy:** Uploaded files and converted PDFs are **not mounted publicly** and are deleted `10` minutes after an order is collected or cancelled (`FINISHED_DELETE_MINUTES=10`; the wait lets the shop undo a wrong tap), and always purged after `24` hours (`AUTO_DELETE_HOURS=24`), so a failed order can still be retried. A finished order keeps its row (reports and commission), but not its files. Thumbnails use short-lived HMAC tokens.

#### B. Order Priority Queue (`Normal` / `Medium` / `Urgent`)
- **Default is always `Normal` (`0`):** Customers cannot self-mark urgent orders.
- **Change anytime, including mid-queue:** In `/dashboard`, the shop owner sees a **Priority** dropdown beside every order (`Normal`, `⏫ Medium`, `⚡ Urgent`) calling `PATCH /api/dashboard/jobs/{id}/priority`.
- **Immediate cut-in:** `agent.py` fetches the freshly sorted queue (`Urgent → Medium → Normal`, FIFO within same level) before every single print job, so bumping an order while another job finishes puts the urgent order **next** immediately, and updates `queue_position` & ETA on the customer's phone.

#### C. Printing Agent (`agent/agent.py`) & Blank Separator Sheets
- **Printer routing & N-up imposition:** Automatically sends B&W jobs to the B&W printer, Colour jobs to the Colour printer, and A3 sheets to the A3 printer via `SumatraPDF.exe` (Windows) or `lp` (CUPS on Linux/macOS). Multi-page sheets (`2-up`, `4-up`, `6-up`) are pre-imposed cleanly in the backend PDF stream via `pypdf` (`{copies}x` is reserved solely for copy count; page ranges pass as bare numbers).
- **Resilient outbox & hardware fault auto-pause:** Failed status updates during brief Wi-Fi drops are queued in a local `pending_sync` SQLite outbox and flushed every poll cycle; pre-flight checks (`win32print` / `lpstat`) auto-pause on `Out of Paper` / `Paper Jam` / `Offline`, prevent Windows PC sleep (`SetThreadExecutionState`), and surface interrupted `printing` jobs (>10 min) for 1-click Reprint / Mark Ready in `/dashboard`.
- **Reusable separator sheet:** When `separator_page = true`, the agent drops a single completely blank A4 PDF (`blank_separator.pdf`, spec-exact xref offsets, zero ink) after each order so stacked hardcopies stay cleanly separated and the blank sheets can be reloaded back into the paper tray. For orders with binding/special paper/notes, it prints a text Job Ticket instead.
- **Idempotency (No duplicate ghost prints):** Local `agent_state.db` records `(job_id, print_attempt)` across `printed`, `ready`, and `collected` states. Clicking `Reprint` increments `print_attempt` on the server so reprints work cleanly without accidental double-prints.
- **Automatic Lifecycle (`printing → ready → collected`):** Once printing completes, the agent sets `ready`, and 30 minutes later (`auto_collect_seconds`, default `1800`, `-1` for manual only) marks the order `collected` by itself. Customers who have not been marked paid stay listed under **Unpaid**. To keep unpaid orders waiting instead, add `auto_collect_unpaid = false` to `config.ini`. Half-printed orders are never collected automatically.

#### D. Shop Owner Direct WhatsApp Notification
- **Browser Dashboard (`💬 WhatsApp` button & `Auto-WhatsApp` toggle):** Every row has a 1-click `💬 WhatsApp` button (pre-filled pickup alert from the shop's own WhatsApp), and the Queue toolbar includes an optional `Auto-WhatsApp` browser toggle.
- **Print Agent (`auto_whatsapp = false` by default):** Disabled by default on the counter PC so `whatsapp://send` never steals window focus while the shopkeeper is billing or editing files. Opt-in via `--setup` (`y/N`) or `agent/config.ini` if dedicated counter focus is desired.

#### E. Rush-Proof `Paid / Unpaid` Counter Control & Zero-KYC Auto-UPI
1. **Shop Owner Payment Box (`/dashboard` — Primary Daily Workflow):**
   - Every row shows **`🔴 UNPAID`**, **`🟡 UPI CLAIMED`** (with last-4/UTR if entered), or **`🟢 PAID (Cash / UPI)`**.
   - **1-click primary confirmation:** When a customer pays cash or their Soundbox/PhonePe/GPay Business chimes, the owner clicks **`💵 Cash`** or **`✓ Confirm UPI` / `📲 UPI`** — zero third-party fragility. Clicking `Undo` reverts mistakes.
   - **`🔴 Unpaid (N)`** toolbar chip filters only unpaid orders during peak rush.
   - **Anti-Escape Guard:** Clicking `Collected` on any unpaid order triggers a confirmation warning (`Token X (₹Y) is still UNPAID!`).
2. **Customer Payment Box (`/s/{shop_slug}` Confirmation & `My Orders`):**
   - If the shop owner entered a **UPI ID** (e.g. `myshop@okicici`) in **Settings**, the customer gets a **"Pay ₹XX via UPI App"** button + inline **"Show UPI QR"** (`/s/{slug}/jobs/{token}/upi-qr.svg`, pre-filled exact ₹ amount and `PrintQ-{token}` remark).
   - Customer can tap **"✓ I Paid via UPI"** (switches order to `🟡 Verifying UPI` — never self-marks `paid`) or **"💵 Paying Cash"** (`POST /s/{slug}/jobs/{token}/pay-intent`, phone-verified).
3. **Optional Auto-UPI Webhook (`POST /api/upi-webhook/{shop_slug}`):**
   - Not shown on the owner's screen any more (to keep it simple and to keep the shop key out of sight). The endpoint still works for anyone who already uses it, with its own secret (not the shop PC key): the owner makes it in Settings, Connect your shop PC, More, **Make a secret**.
   - Optionally use an Android SMS/notification forwarder on the counter phone (remember to **disable Android battery optimization** so the OS doesn't kill it in background). Note that SMS formats differ across banks, so keep manual **`✓ Confirm UPI`** as your primary fast fallback.

---

## 3. How to Use (Quick Setup Guides)

### A. Shop Owner Setup (5 Minutes at Shop)
1. **Add the shop.** Either:
   - **You, from any phone:** log in to `/admin`, use **Create Shop**: shop name, owner email (their login), phone, address, setup fee and commission % (both agreed with the owner, so each shop can differ). Send the owner their login with the **Send on WhatsApp** button. When the owner pays the setup fee, tap **Mark paid** in the shops list; the fee disappears from their dashboard (**Undo** brings it back). You can change a shop's fee, commission, name, phone or address later in the same list. Each shop row also says whether the owner has agreed to the Terms; new owners see an **I agree** bar on their dashboard until they tap it, and the WhatsApp message links `/terms`.
   - **The owner, by themselves:** send them `/join`. They enter their details, pay the setup fee (default ₹2,000) to your UPI ID and enter the payment ID. Check the payment in your UPI app, then tap **Approve** under **New shop signups** on `/admin`. The shop goes live at 5% commission. Owners must tick "I agree" to the Terms and Conditions (`/terms`, a plain page for shop owners and customers) before they can sign up.
   - Set your UPI ID, name and fee once under **Let owners sign up themselves** on `/admin`. Signups stay closed until a UPI ID is saved.
2. **Configure Shop Dashboard (`/dashboard`):**
   - Log in with the owner credentials.
   - **Pricing Tab:** Set B&W/Colour single/double rates, binding fees, paper options, and **Minimum Order Charge**.
   - **Settings Tab:** Enter the shop's **UPI ID** (e.g. `shopname@okicici`) and ensure **Shop Open** is toggled ON.
   - **QR Code Tab:** Download/print the counter QR poster (`GET /api/shop/{slug}/qr.png`) and stick it on the counter/desk.
   - **Queue Toolbar:** Toggle **Auto-Print** ON (prints automatically) and optionally **Auto-WhatsApp** ON.
3. **Connect the shop PC.** On the shop PC, open `/dashboard` → **Settings → Connect your shop PC** → **Download PrintQ for this shop**. Extract the zip, double-click **PrintQ**, and click OK on the “PrintQ is connected” box. The page turns green and printers appear in **Settings → Printers**; tick the ones you use. Nothing is typed: the zip has the shop's address and key inside. You can do the same from `/admin` with the **💻 PC app** button. (Developers can run `python agent.py --setup --server URL --code CODE` instead.) Build the app once with GitHub → Actions → **Build shop PC app** → Run workflow.
4. *(Optional, advanced)* **Auto-UPI Android Bridge:** Install an Android SMS/Notification forwarder on the shop owner's phone pointing `POST` requests to `https://your-domain.com/api/upi-webhook/{shop_slug}` with header `X-Webhook-Secret: <secret from Settings, Connect your shop PC, More>` and JSON body `{"raw_text": "<notification text>"}`.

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

### C. Deploying to Production VPS (Docker + Dedicated Worker + Caddy HTTPS)
Files included in repository root: `docker-compose.yml`, `Caddyfile`, `backend/.env.example`, `backend/Dockerfile`, `backend/worker.py`.
1. Point your domain's DNS `A` record to your VPS public IP (e.g. DigitalOcean Bangalore / AWS Lightsail Mumbai).
2. Set strong environment variables (`.env` next to `docker-compose.yml`):
   - `SITE_ADDRESS=your-domain.com` (Caddy automatically provisions & renews Let's Encrypt HTTPS certificates)
   - `POSTGRES_PASSWORD=<strong-password>`
   - `SECRET_KEY=<long-random-secret>`
   - `ENABLE_SEED=false` *(Default in Docker — prevents `admin123` / `staff123` / `test-shop` from ever being seeded in production)*
   - `ADMIN_EMAIL=you@yourdomain.com` & `ADMIN_PASSWORD=<strong-password>` *(First boot creates your real admin account cleanly without demo shops)*
3. Launch the multi-container stack:
   ```bash
   docker compose up -d --build
   ```
   - `api`: Runs `alembic upgrade head && python seed.py && uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2` with `CONVERSION_MODE=worker` (fast non-blocking API).
   - `worker`: Dedicated container running `python worker.py` (claims `pending` files atomically via PostgreSQL `FOR UPDATE SKIP LOCKED`, runs LibreOffice/PDF conversion & hourly cleanup isolated from API RAM/CPU).
   - `db`: PostgreSQL 16.
   - `caddy`: Caddy 2 HTTPS reverse proxy.
4. Once `ADMIN_EMAIL` is created, remove `ADMIN_PASSWORD` from `.env` if desired and manage shops at `https://your-domain.com/admin`.

**Connect-PC prompt:** until a shop's PC has connected, the owner sees a big blue "Connect your PC" button with a pointing hand at the top of the dashboard. It takes them straight to the download steps in Settings and goes away by itself once the PC is connected. If the PC was connected before and goes offline, the button turns orange ("Fix the connection"). Staff do not see it.

**One look for every page:** all colours, the font, corner radius and shadows live in one file, `frontend/theme.css`, and every page links it (change a value there and the whole product changes). Black and white do the work, blue is only for links, and green/amber/red are only for status. `/` is a short start page (open a shop, shop sign in, how customers use it) with no demo logins.

**Quick Print:** the button asks first. It explains that Quick Print only works on the shop PC (the one running PrintQ), then opens `http://127.0.0.1:8766/`. It is hidden on phones.

**Screen sizes:** every page fits a phone first. On a PC (900px and wider) the start page shows two columns with a phone preview, the sign-up page puts the pitch beside the form, and the dashboard header and tabs line up with the page. The customer order page stays one centred column because customers use it on a phone.

**Order tracker (customer page):** after placing an order the customer sees one card: the number of orders ahead of them (a row of dots shows where they stand), their place in line, the estimated wait, and the steps Uploaded → Queued → Printing → Ready → Collected. Below it are the order details (files, pages, total, time placed). It refreshes every 5 seconds by itself, and switches to "You are next", "Printing now" and a green "Ready to collect". The wait is an estimate (5 minutes per order ahead). The status link works with the token alone, so it only returns numbers, never names, phone numbers or file names. Telugu and Hindi are included.
