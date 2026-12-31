# Varna: decisions

Each decision: what, why, and what it costs. Newest last. "Owner" is Charan.

## D-1 Name: Varna (2026-12-25)
Replaces PrintQ everywhere a person or the shop PC can see it. Scope was widened by the owner shortly after, to "even the domain and all", so the work covers internal names as well, except the ones in D-4. Logo letter and colours were checked (the page logo shows V).

## D-2 Simplicity for the shop owner comes before every feature
A shop with one printer must see no new steps; no terminal, no config files for owners. Any feature that adds a step for the owner needs the owner's agreement first.

## D-3 Safety rules that every change must respect
Never print twice and never lose an order. Do not weaken security (pairing lockout, hashed shop keys, constant-time compares, rate limits, size caps). Alembic owns the schema. Every change comes with a test written first. One stage at a time. Never push to `main`. Never claim real printer, phone, Docker or Windows behaviour that was not run.

## D-4 Names that keep the old spelling (and why)
Rule: rename it unless renaming can lose data, double an action, or invalidate something a person holds. The authoritative list is `RULES` in `backend/tests/test_brand.py`; the test fails if anything else says printq.

| Name | Where | Why it stays |
|---|---|---|
| Postgres database and user `printq` | `docker-compose.yml`, `scripts/backup.sh`, `scripts/restore_test.sh`, `docs/RUNBOOK.md` | The live data sits in a volume created under that name. |
| `printq_<time>.sql.gz[.age]` | backup scripts, `docs/PILOT.md` | Existing backups, the daily check, the restore drill and clean-up all match this name. |
| `# printq-managed` | `scripts/install_cron.sh` | The marker the installer uses to find and replace its own 3 cron lines; a new marker would install them twice. |
| `printq-web-push-v1` | `backend/app/push.py` | Seed of the push key pair; changing it cancels every customer's push subscription. |
| `printq_strong_password` | `backend/app/main.py` | The production guard refuses the old default password. |
| GitHub repository `charan-poddaturi/PrintQ`, `~/PrintQ` | config, docs | The owner renames the repository himself (D-8). |
| Old cookie `printq_admin_session`, header value `PrintQ` | `backend/app/auth.py` | Accepted for 24 h so open sessions and tabs survive the upgrade. Nothing new is written under them. Delete the two legacy names after a few days. |
| `printq_*` / `pq_lang` browser keys | shim in `index.html`, `dashboard.html`, `admin.js` | Copied to `varna_*` once and removed. Keep the shim for a few months, then delete it. |
| `PRINTQ_CONFIG`, `PRINTQ_CRON_LOG` | shop PC app, `install_cron.sh` | Old variable names still honoured; the new name wins. |
| `PrintQ.exe`, `PrintQ-ShopPC.zip`, start-up entry `PrintQAgent` | `agent_bundle.py`, `config.py`, agent | A shop PC installed before the rename keeps working; a release built before it is still accepted; the new app removes the old start-up entry. |
| `printq.db` (dev only) | `backend/app/config.py` | A laptop that already has it and no `varna.db` keeps using it. |

## D-5 Business model
No subscriptions. ₹2,000 one-time onboarding plus 5% commission by default; the admin slider links both per shop. Commission is on the print amount only, booked when an order is collected. No payment gateway: cash or UPI straight to the shop (delivery orders: UPI first).

## D-6 Files and privacy
Customer files are deleted when an order finishes (after 10 minutes); unfinished or failed orders keep files 24 hours. Delivery room and handover code are cleared 24 hours after a delivery order ends. Phone numbers stay as they are. The handover code is shown only to the customer.

## D-7 Delivery
Shops near colleges may deliver; the owner has a switch; the admin approves per shop (off by default). Customer picks the shop, uploads, pays UPI first, the order prints only after that. Own delivery first; freelance riders later (stage 2); area-list shop discovery later (stage 1d). Cash is refused for delivery.

## D-10 Deleting a shop (2026-12-30)
Admin only (owners cannot delete their shop, so a shop with unpaid commission cannot vanish). Default is **archive**: the shop is switched off and hidden, files and customers' personal details are removed, order and commission records stay for the accounts. **Erase** is offered only for a shop with no money records. Never while an order is open or commission is unpaid. The admin types the shop's name. The database change is saved before any file is removed.

## D-11 Freelance riders and their wallet (2026-12-31)
Riders are not shop users: own table, own sign-in (phone + password), a token that opens only `/api/rider/*` (and nothing else opens those). Browser only, no app: the page is `/rider`.
- **Pay:** a rider gets a share of the **delivery fee** (admin setting, default 80%), not a share of the order value (1% of a Rs.40 order is about 40 paise). The **shop pays**: the rider's share is added to the shop's commission bill; the admin pays riders (patch B).
- **Wallet = ledger** of what Varna owes the rider (earning, withdrawal, reversal, admin adjustment; balance is the sum, never below zero). Varna holds and moves no money: no gateway, no stored value.
- **Withdraw:** the whole balance at once, from a minimum (admin setting, default Rs.100), one open request per rider (database-enforced). The admin pays by UPI outside the app and must record the UPI reference (UTR); or taps Not paid with a reason and the money goes back to the wallet.
- **Safety:** sign-up is approved by the admin; suspending a rider ends his session at once; changing the UPI ID needs the password again (a lost phone must not redirect the money); same wrong-password limit as owners; an order pays its rider once (unique job + kind).
- **Shop with rider earnings** can only be archived, never erased (the earnings are the shop's bill).
- **Open:** rider terms and conditions wording is not written (needs the owner's, ideally a lawyer's, approval before real riders sign up); whether riders count as "gig workers" under Indian rules is not checked.

## D-8 Not doing now
- No move to AWS Amplify (needs a server, a database and file uploads).
- No code-signing certificate (cost).
- No staging server until 10 to 15 shops.
- No change of production DNS or infrastructure by an AI session: the owner does these himself.
- No repository rename by an AI session.

## D-9 Tests and CI use `varna_*` throwaway names
CI Postgres user `varna`, databases `varna_migrate`, `varna_test`, `varna_race`. The compose job in CI uses the compose defaults (`printq`).
