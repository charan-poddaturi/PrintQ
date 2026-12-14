"""Pure-Python asyncio TCP/HTTP network condition proxy for slow/flaky link testing.

Enforces directional bandwidth ceiling (Mbps), base RTT delay (ms), probabilistic
packet-loss retransmission stalls (loss_pct), and programmable blackout drops or
mid-stream TCP resets (network switches / Wi-Fi dropouts). Also tracks exact
client<->proxy wire bytes.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
from typing import Optional

from profiles import NetProfile


class TokenBucket:
    def __init__(self, rate_bytes_per_sec: float):
        self.rate = max(1024.0, float(rate_bytes_per_sec))
        self.capacity = max(32768.0, self.rate * 0.25)
        self.tokens = self.capacity
        self.updated = time.monotonic()

    async def consume(self, nbytes: int) -> None:
        if nbytes <= 0:
            return
        while True:
            now = time.monotonic()
            elapsed = now - self.updated
            self.updated = now
            self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
            if self.tokens >= nbytes:
                self.tokens -= nbytes
                return
            need = (nbytes - self.tokens) / self.rate
            await asyncio.sleep(min(need, 0.2))


class NetSimProxy:
    def __init__(
        self,
        upstream_host: str,
        upstream_port: int,
        profile: NetProfile,
        listen_host: str = "127.0.0.1",
        listen_port: int = 0,
        seed: int = 42,
    ):
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.profile = profile
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.rng = random.Random(seed)

        self.up_bucket = TokenBucket(profile.rate_mbps * 1_000_000 / 8.0)
        self.down_bucket = TokenBucket(profile.rate_mbps * 1_000_000 / 8.0)

        self.blackhole_until: float = 0.0
        self.cut_next_tx_after_bytes: Optional[int] = None
        self.cut_next_rx_after_bytes: Optional[int] = None

        self.tx_bytes: int = 0
        self.rx_bytes: int = 0
        self.connections: int = 0
        self.forced_cuts: int = 0

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._server: Optional[asyncio.AbstractServer] = None
        self._ready = threading.Event()
        self._active_writers: set[asyncio.StreamWriter] = set()

    def reset_counters(self) -> None:
        self.tx_bytes = 0
        self.rx_bytes = 0
        self.connections = 0
        self.forced_cuts = 0

    def trigger_drop(self, duration_sec: float, reset_active: bool = True) -> None:
        self.blackhole_until = time.monotonic() + float(duration_sec)
        if reset_active and self._loop and self._loop.is_running():
            def _close_all():
                for w in list(self._active_writers):
                    try:
                        w.close()
                    except Exception:
                        pass
            self._loop.call_soon_threadsafe(_close_all)

    def cut_next_upload_at(self, nbytes: Optional[int]) -> None:
        self.cut_next_tx_after_bytes = nbytes

    def cut_next_download_at(self, nbytes: Optional[int]) -> None:
        self.cut_next_rx_after_bytes = nbytes

    async def _pump(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        direction: str,
    ) -> None:
        bucket = self.up_bucket if direction == "up" else self.down_bucket
        half_rtt = (self.profile.rtt_ms / 1000.0) / 2.0
        conn_bytes = 0
        first_chunk = True
        try:
            while True:
                data = await reader.read(16384)
                if not data:
                    break
                if time.monotonic() < self.blackhole_until:
                    self.forced_cuts += 1
                    break

                conn_bytes += len(data)
                if direction == "up":
                    self.tx_bytes += len(data)
                    if self.cut_next_tx_after_bytes is not None and conn_bytes >= self.cut_next_tx_after_bytes:
                        self.cut_next_tx_after_bytes = None
                        self.forced_cuts += 1
                        break
                else:
                    self.rx_bytes += len(data)
                    if self.cut_next_rx_after_bytes is not None and conn_bytes >= self.cut_next_rx_after_bytes:
                        self.cut_next_rx_after_bytes = None
                        self.forced_cuts += 1
                        break

                if first_chunk and half_rtt > 0:
                    await asyncio.sleep(half_rtt)
                    first_chunk = False
                if self.profile.loss_pct > 0 and self.rng.random() * 100.0 < self.profile.loss_pct:
                    await asyncio.sleep(max(0.05, (self.profile.rtt_ms / 1000.0) * 1.5))
                await bucket.consume(len(data))

                if time.monotonic() < self.blackhole_until:
                    self.forced_cuts += 1
                    break
                writer.write(data)
                await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def _handle_client(
        self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
    ) -> None:
        if time.monotonic() < self.blackhole_until:
            await asyncio.sleep(min(0.5, max(0.0, self.blackhole_until - time.monotonic())))
            try:
                client_writer.close()
            except Exception:
                pass
            return

        self.connections += 1
        try:
            up_reader, up_writer = await asyncio.open_connection(
                self.upstream_host, self.upstream_port
            )
        except Exception:
            client_writer.close()
            return

        self._active_writers.add(client_writer)
        self._active_writers.add(up_writer)
        try:
            await asyncio.gather(
                self._pump(client_reader, up_writer, "up"),
                self._pump(up_reader, client_writer, "down"),
            )
        finally:
            self._active_writers.discard(client_writer)
            self._active_writers.discard(up_writer)

    async def _serve(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_client, self.listen_host, self.listen_port
        )
        sock = self._server.sockets[0]
        self.listen_port = sock.getsockname()[1]
        self._ready.set()
        async with self._server:
            await self._server.serve_forever()

    def start(self) -> int:
        def _runner():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            try:
                self._loop.run_until_complete(self._serve())
            except (asyncio.CancelledError, Exception):
                pass
            finally:
                try:
                    self._loop.close()
                except Exception:
                    pass
                self._ready.set()

        self._thread = threading.Thread(target=_runner, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5)
        return self.listen_port

    def stop(self) -> None:
        if self._loop and self._loop.is_running():
            def _shutdown():
                for w in list(self._active_writers):
                    try:
                        w.close()
                    except Exception:
                        pass
                if self._server:
                    self._server.close()
                for t in asyncio.all_tasks(self._loop):
                    t.cancel()
            self._loop.call_soon_threadsafe(_shutdown)
        if self._thread:
            self._thread.join(timeout=2)
