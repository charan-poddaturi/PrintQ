# PrintQ security notes

Short, plain-language list of what protects the site and what to do yourself. Last audit: December 2026.

## What is built in
- **Passwords**: stored as bcrypt hashes (never readable). Sign-in is limited to 8 wrong tries per account+device and 40 per device in 15 minutes.
- **Admin page**: the admin cookie is `HttpOnly`, `SameSite=Lax`, `Secure` on https, and every change needs an `X-Requested-With` header, so another website cannot act for you.
- **Roles**: `admin` (platform), `owner` and `staff` (a shop). Staff run the counter (queue, payments, open/close). Only owners change prices, the UPI ID, the PC app download, pairing codes, disconnecting the shop PC, the payment-SMS secret and see earnings history.
- **Shop PC keys**: only a SHA-256 hash (and the first 8 characters, to tell keys apart) is stored, so a database leak or a backup does not reveal a working key. The downloaded app holds a one-time pairing code that lasts 24 hours, not a key. An owner or the admin can cut a shop PC off at once (the old key is refused immediately), and each reset is logged. The UPI payment-SMS webhook has its own secret (also stored only as a hash); neither secret opens the other's routes.
- **Shop isolation**: every dashboard lookup is filtered by the signed-in user's own shop.
- **Network**: no CORS (pages and API are the same site), HSTS on https, `Referrer-Policy`, `Permissions-Policy`, `X-Frame-Options: DENY`, `nosniff`, and a Content-Security-Policy. `/docs` and `/openapi.json` are off in production. `/admin` and `/dashboard` carry `noindex`.
- **Abuse limits**: 1 MB cap on normal requests; uploads limited per file, per chunk and per upload session; rate limits on orders, uploads, status checks, sign-ups, sign-ins and wrong shop-PC keys.
- **Database**: PostgreSQL is only reachable from inside Docker (no published port). Backups are owner-only files, encrypted with `age` (the private key is not on the server), and only encrypted files are ever copied off the server.
- **Secrets**: `.env` is `chmod 600`, git-ignored, and was checked: no secret has ever been committed.

## Do these yourself
1. After you change your admin password, remove the old `ADMIN_PASSWORD=` line from `.env` on the server (`sed -i '/^ADMIN_PASSWORD=/d' .env`), then `docker compose up -d`.
2. Keep the server updated: `apt update && apt upgrade` monthly, and run `./scripts/upgrade.sh` for new PrintQ versions.
3. Run `pip-audit -r backend/requirements.txt` now and then (or after each upgrade) and fix what it reports.
4. Keep the backup key (shown once by `vps_setup.sh` / `scripts/backup_key.sh`) in a password manager plus one more place, and set up an off-server backup copy (`OFFSITE_TELEGRAM=1`, `OFFSITE_RCLONE_TARGET` or `OFFSITE_SSH_TARGET` in `.env`).
5. Turn on two-step login (2FA) on MilesWeb, GitHub and DuckDNS/your domain registrar.

## Known limits (accepted for now)
- Customer pages still allow inline scripts in the Content-Security-Policy (`'unsafe-inline'`); the admin page does not. All shop-controlled text is escaped.
- A sign-in token lasts 24 hours and can only be cancelled early by changing the password.
- Rate-limit counters live in server memory, per worker; a restart resets them.
- The database user is also the table owner (one role). Splitting migrate/runtime roles is a later hardening step.
- Order codes like `A-042` are short so customers can type them; the order-status page shows status, payment state, price and queue position only (no name, phone or files).
