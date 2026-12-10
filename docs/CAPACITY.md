# How many shops can one server handle?

Measured with `tools/netsim/load_test.py` (500 shops in PostgreSQL, 2 uvicorn workers as in docker-compose,
100-200 clients hammering at once). The test machine had 2 CPU cores and the load generator ran on the same
machine, so a real 2-core server should do at least as well.

| What | Result (requests/second) |
|---|---|
| Customer page (HTML) | ~120-150 |
| Owner dashboard poll (mostly "not modified") | ~65-70 |
| Agent poll for new orders | ~90-100 |
| Agent heartbeat (database write) | ~100 |
| Chunked upload ingest | ~75-100 MB/s (about 25 files of 3 MB per second) |

No errors or timeouts at these levels. Beyond them, requests slow down instead of failing.

## What one shop costs the server
An idle shop (dashboard open, agent running) makes about **0.5 requests/second**: dashboard every 3 s,
agent every 5 s (up to 30 s when idle), heartbeat every 30 s. Customers add a few requests per order
plus the upload itself.

## What this means
- **One small server (2 cores): roughly 50-100 shops** with normal shop traffic. This is an estimate from the
  numbers above, not a promise. Measure with the real shops before you sell the next batch.
- **500 shops x 10 people uploading at the same moment (5,000 uploads at once) is not possible on one cheap
  server.** At ~3 Mbps per phone that is about 15 Gbps of upload traffic, far more than a normal VPS network
  link (typically 0.1-1 Gbps). Real shops have 1-3 people uploading at once, so 500 shops would still need
  about 1,000-1,500 simultaneous uploads (3-4.5 Gbps).
- **Fixed in this version:** the server used to freeze for 30 seconds whenever about 20 requests arrived
  together (database work ran on the main loop). It now slows down gracefully instead.

## Order of upgrades when you grow
1. Bigger server (more cores, set `--workers` to the core count) and a faster network plan.
2. A separate database server, with PgBouncer in front.
3. Several app servers behind a load balancer. This needs uploaded files on shared storage (S3-compatible)
   instead of the server's own disk, and the rate limiter state in Redis.
4. More `worker` containers (`docker compose up -d --scale worker=4`) for Word/PowerPoint conversion.
5. Less polling: raise the dashboard poll from 3 s to 5 s, or switch to push updates.
