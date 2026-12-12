"""
Multi-printer tests for the PrintQ agent. No real printer and no server needed: printers, health and the
network are faked, so these run on any OS.
"""
import json
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest
import requests

import test_agent  # noqa: F401  (creates the temporary config.ini the agent needs before it is imported)
import agent as ag


# ---------------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------------

def P(name, color=False, bw=True, sizes=("A4",), duplex=False, default=False, display=None):
    return {"id": None, "os_name": name, "display_name": display, "color": color, "bw": bw,
            "paper_sizes": list(sizes), "duplex": duplex, "default": default}


def F(color="bw", size="A4", sides="single"):
    return {"color_mode": color, "paper_size": size, "sides": sides}


def OK(*names):
    return {n: {"ok": True, "printer": n, "faults": []} for n in names}


def BAD(name, *faults):
    return {name: {"ok": False, "printer": name, "faults": list(faults or ["Out of Paper"])}}


def job(job_id, files, attempt=1):
    """files: list of (file_id, color_mode, paper_size[, printer_override_name])"""
    out = []
    for f in files:
        fid, color, size = f[0], f[1], f[2]
        ov = {"id": 1, "os_name": f[3]} if len(f) > 3 else None
        out.append({"id": fid, "page_count": 1, "printer_override": ov,
                    "options": {"color_mode": color, "paper_size": size, "sides": "single", "copies": 1}})
    return {"id": job_id, "token_number": f"T{job_id}", "print_attempt": attempt, "files": out}


class Shop:
    """A fake shop PC: printers, health, a job queue and a log of everything printed / reported."""

    def __init__(self, monkeypatch, printers, parallel=False, health=None, print_delay=0.0):
        self.mp = monkeypatch
        self.printers = printers
        self.health = dict(health or {})
        self.queue = []
        self.printed = []            # (job_id, file_id, printer)
        self.patches = []            # (path, payload)
        self.heartbeats = []
        self.lock = threading.Lock()
        self.print_delay = print_delay
        self.gate = None             # threading.Event: print_file blocks until set
        self.active = {}             # printer -> concurrently printing now
        self.max_active = 0
        self.max_active_per_printer = 0
        self.fail_files = set()
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        ag.init_db(self.conn)
        names = {p["os_name"] for p in printers}
        monkeypatch.setattr(ag, "_server_printers", [])
        monkeypatch.setattr(ag, "_discovery_real", True)
        monkeypatch.setattr(ag, "discover_printer_info", lambda force=False: [
            {"name": n, "color": None, "a3": None, "duplex": None, "virtual": False} for n in sorted(names)])
        if printers:
            ag.apply_server_printers(printers, names)
        monkeypatch.setattr(ag, "get_printer_health", lambda n: self.health.get(n, {"ok": True, "printer": n, "faults": []}))
        monkeypatch.setattr(ag, "download_file", lambda job_id, file_id, expected_sha256="": Path(f"job_{job_id}_file_{file_id}.pdf"))
        monkeypatch.setattr(ag, "print_file", self._print_file)
        monkeypatch.setattr(ag, "api_patch", self._api_patch)
        monkeypatch.setattr(ag, "_cached_queued_jobs", [])
        monkeypatch.setattr(ag, "fetch_queued_jobs", self._fetch)
        monkeypatch.setattr(ag, "maybe_heartbeat", lambda *a, **k: self.heartbeats.append(k))
        monkeypatch.setattr(ag, "print_separator_page", lambda printer: self.patches.append(("separator", printer)) or True)
        monkeypatch.setattr(ag, "print_job_ticket", lambda job: None)
        monkeypatch.setattr(ag, "predownload_queued_jobs", lambda jobs, max_prefetch=3: 0)
        monkeypatch.setattr(ag, "notify_owner_whatsapp", lambda job: None)
        monkeypatch.setattr(ag, "flush_pending_sync", lambda conn: None)
        monkeypatch.setattr(ag, "SEPARATOR_PAGE", False)
        self.engine = ag.PrintEngine(self.conn, parallel=parallel)
        self.state = ag._LoopState()

    def _fetch(self):
        ag._cached_queued_jobs = list(self.queue)           # the real fetch also fills this cache
        return list(self.queue)

    def _api_patch(self, path, data):
        with self.lock:
            self.patches.append((path, data))
        return True

    def _print_file(self, pdf, opts, copies, printer=None):
        name = printer
        with self.lock:
            self.active[name] = self.active.get(name, 0) + 1
            self.max_active = max(self.max_active, sum(self.active.values()))
            self.max_active_per_printer = max(self.max_active_per_printer, self.active[name])
        try:
            if self.gate is not None:
                assert self.gate.wait(10), "gate never opened"
            if self.print_delay:
                time.sleep(self.print_delay)
            m = re.match(r"job_(\d+)_file_(\d+)\.pdf", Path(pdf).name)
            ident = (int(m.group(1)), int(m.group(2)))
            ok = ident not in self.fail_files
            if ok:
                with self.lock:
                    self.printed.append((*ident, name))
            return ok
        finally:
            with self.lock:
                self.active[name] -= 1

    def cycle(self):
        self.state.health_ts = {}      # always re-read the (fake) printer health
        return ag.run_cycle(self.conn, self.engine, self.state)

    def wait_idle(self, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if not self.engine.busy():
                return
            time.sleep(0.01)
        raise AssertionError("engine still busy")

    def finish(self):
        self.engine.stop()

    def statuses(self, job_id):
        return [d["status"] for p, d in self.patches if p == f"/api/jobs/{job_id}/status" and "status" in d]

    def printed_on(self, job_id):
        return sorted((f, p) for j, f, p in self.printed if j == job_id)


@pytest.fixture
def shop_factory(monkeypatch):
    made = []

    def make(printers, **kw):
        s = Shop(monkeypatch, printers, **kw)
        made.append(s)
        return s
    yield make
    for s in made:
        s.finish()


# ---------------------------------------------------------------------------------------------------
# choose_printer (pure routing)
# ---------------------------------------------------------------------------------------------------

LASER = P("HP Laser", default=True, duplex=True)
LASER2 = P("Brother Laser")
INKJET = P("Canon Colour", color=True)
A3JET = P("Epson A3", color=True, sizes=("A4", "A3"))


@pytest.mark.parametrize("label, opts, printers, health, load, override, expect, why_part", [
    ("one printer", F(), [LASER], {}, {}, None, "HP Laser", None),
    ("colour needs colour printer", F("color"), [LASER, INKJET], {}, {}, None, "Canon Colour", None),
    ("b&w prefers the dedicated b&w printer", F(), [INKJET, LASER], {}, {}, None, "HP Laser", None),
    ("b&w falls back to colour printer when laser is faulty", F(), [LASER, INKJET], BAD("HP Laser"), {}, None, "Canon Colour", None),
    ("A3 goes to the A3 printer", F("bw", "A3"), [LASER, A3JET], {}, {}, None, "Epson A3", None),
    ("paper size is case-insensitive", F("bw", "a3"), [P("X", sizes=("a4", "a3"))], {}, {}, None, "X", None),
    ("no A3 printer -> wait, never print on A4", F("bw", "A3"), [LASER, INKJET], {}, {}, None, None, "No printer set up for A3 black & white"),
    ("A3 colour with no capable printer", F("color", "A3"), [LASER, INKJET], {}, {}, None, None, "No printer set up for A3 colour"),
    ("colour job, no colour printer", F("color"), [LASER], {}, {}, None, None, "No printer set up for A4 colour"),
    ("all capable printers faulty -> wait with reason", F("color"), [INKJET, A3JET],
     {**BAD("Canon Colour", "Out of Paper"), **BAD("Epson A3", "Paper Jam")}, {}, None, None, "Canon Colour: Out of Paper"),
    ("less loaded printer wins", F(), [LASER, LASER2], {}, {"HP Laser": 2, "Brother Laser": 0}, None, "Brother Laser", None),
    ("tie goes to the main printer", F(), [LASER2, LASER], {}, {}, None, "HP Laser", None),
    ("tie without main printer: name order", F(), [P("B"), P("A")], {}, {}, None, "A", None),
    ("double-sided prefers a duplex printer", F(sides="double"), [LASER2, LASER], {}, {"HP Laser": 3}, None, "HP Laser", None),
    ("double-sided without any duplex printer still prints", F(sides="double"), [LASER2, P("Z")], {}, {}, None, "Brother Laser", None),
    ("owner override wins", F(), [LASER, LASER2], {}, {}, "Brother Laser", "Brother Laser", None),
    ("override to a faulty printer waits, is not rerouted", F(), [LASER, LASER2], BAD("Brother Laser", "Paper Jam"), {}, "Brother Laser", None, "Brother Laser: Paper Jam"),
    ("override to a printer that is not enabled is ignored", F(), [LASER], {}, {}, "Gone Printer", "HP Laser", None),
    ("b&w-off printer never gets b&w", F(), [P("Photo", color=True, bw=False), LASER], {}, {}, None, "HP Laser", None),
])
def test_choose_printer_table(label, opts, printers, health, load, override, expect, why_part):
    name, why = ag.choose_printer(opts, printers, health, load, override)
    assert name == expect, label
    if why_part is None:
        assert why is None, label
    else:
        assert name is None and why_part in why, f"{label}: {why!r}"


def test_plan_spreads_five_bw_orders_by_load_and_respects_queue_cap():
    printers = [LASER, LASER2, INKJET]
    jobs = [job(i, [(i * 10, "bw", "A4")]) for i in range(1, 6)]
    ready, waiting = ag.plan_jobs(jobs, printers, {}, {}, lambda j, f: False)
    used = [list(a.values())[0] for _, a in ready]
    assert not waiting and len(ready) == 5
    assert "Canon Colour" not in used                       # colour printer keeps its ink
    assert used.count("HP Laser") == 3 and used.count("Brother Laser") == 2
    # with a cap of 2 waiting files per printer, the 5th order is held for the next cycle
    ready2, waiting2 = ag.plan_jobs(jobs, printers, {}, {}, lambda j, f: False, max_pending=2)
    assert len(ready2) == 4 and not waiting2


def test_plan_waiting_job_never_blocks_the_ones_behind_it():
    printers = [LASER, INKJET]
    jobs = [job(1, [(10, "bw", "A3")]),                    # no A3 printer
            job(2, [(20, "color", "A4")]),                 # colour printer is out of paper
            job(3, [(30, "bw", "A4")])]
    ready, waiting = ag.plan_jobs(jobs, printers, BAD("Canon Colour"), {}, lambda j, f: False)
    assert [j["id"] for j, _ in ready] == [3]
    reasons = {j["id"]: r for j, r in waiting}
    assert "No printer set up for A3" in reasons[1] and "Canon Colour: Out of Paper" in reasons[2]


def test_plan_job_starts_only_when_all_its_files_can_print():
    printers = [LASER, INKJET]
    j = job(1, [(10, "bw", "A4"), (11, "color", "A4")])
    ready, waiting = ag.plan_jobs([j], printers, BAD("Canon Colour"), {}, lambda j, f: False)
    assert not ready and len(waiting) == 1
    ready, waiting = ag.plan_jobs([j], printers, {}, {}, lambda j, f: False)
    assert ready[0][1] == {10: "HP Laser", 11: "Canon Colour"}


def test_plan_skips_files_already_printed_and_finishes_fully_printed_jobs():
    j = job(1, [(10, "bw", "A4"), (11, "bw", "A4")])
    ready, _ = ag.plan_jobs([j], [LASER], BAD("HP Laser"), {}, lambda jb, f: f["id"] == 10)
    assert not ready                                       # file 11 still needs the faulty printer
    ready, _ = ag.plan_jobs([j], [LASER], BAD("HP Laser"), {}, lambda jb, f: True)
    assert ready and ready[0][1] == {10: None, 11: None}   # nothing left to print: only needs reporting


def test_plan_picks_override_from_the_queue_payload():
    j = job(1, [(10, "bw", "A4", "Brother Laser")])
    ready, _ = ag.plan_jobs([j], [LASER, LASER2], {}, {}, lambda jb, f: False)
    assert ready[0][1] == {10: "Brother Laser"}


# ---------------------------------------------------------------------------------------------------
# server printer list is trusted only if this PC really has that printer
# ---------------------------------------------------------------------------------------------------

def test_server_printer_names_must_exist_on_this_pc(monkeypatch):
    monkeypatch.setattr(ag, "_server_printers", [])
    raw = [
        {"id": 1, "os_name": "HP Laser", "color": False, "bw": True, "paper_sizes": ["A4"], "duplex": True, "default": True},
        {"id": 2, "os_name": "Evil & calc.exe", "color": True},
        {"os_name": 5}, "junk", None, {"os_name": "x" * 500},
    ]
    got = ag.apply_server_printers(raw, {"HP Laser", "Canon"})
    assert [p["os_name"] for p in got] == ["HP Laser"]
    assert got[0]["duplex"] is True and got[0]["default"] is True and got[0]["paper_sizes"] == ["A4"]


def test_failed_discovery_never_switches_the_agent_back_to_legacy(monkeypatch):
    monkeypatch.setattr(ag, "_server_printers", [dict(LASER)])
    monkeypatch.setattr(ag, "_discovery_real", False)
    monkeypatch.setattr(ag, "discover_printer_info", lambda force=False: [])
    assert ag.apply_server_printers([{"os_name": "HP Laser"}]) == [dict(LASER)]   # unchanged
    assert ag.apply_server_printers("not a list") == [dict(LASER)]


# ---------------------------------------------------------------------------------------------------
# the engine: fault isolation, no head-of-line blocking, resume
# ---------------------------------------------------------------------------------------------------

def test_printer_2_fault_does_not_stop_printer_1_sequential(shop_factory):
    s = shop_factory([LASER, INKJET], health=BAD("Canon Colour", "Out of Paper"))
    s.queue = [job(1, [(10, "color", "A4")]), job(2, [(20, "bw", "A4")])]
    s.cycle()
    assert s.printed == [(2, 20, "HP Laser")]               # b&w order printed although the colour order is first in line
    assert s.statuses(2) == ["printing", "ready"] and s.statuses(1) == []
    waiting = s.state.waiting
    assert waiting and waiting[0]["job_id"] == 1 and "Canon Colour: Out of Paper" in waiting[0]["reason"]
    # printer refilled: the waiting order starts on the very next cycle
    s.health.clear()
    s.cycle()
    assert (1, 10, "Canon Colour") in s.printed and s.statuses(1) == ["printing", "ready"]
    assert s.state.waiting == []


def test_dashboard_is_told_at_once_when_an_order_starts_or_stops_waiting(shop_factory):
    s = shop_factory([LASER, INKJET], health=BAD("Canon Colour", "Out of Paper"))
    s.queue = [job(1, [(10, "color", "A4")])]
    s.cycle()
    sent = [h for h in s.heartbeats if h.get("waiting") and h["force"]]
    assert len(sent) == 1                      # told immediately, not 30 s later
    assert sent[0]["waiting"][0]["job_id"] == 1 and "Canon Colour" in sent[0]["waiting"][0]["reason"]
    s.cycle()
    assert len([h for h in s.heartbeats if h.get("waiting") and h["force"]]) == 1   # same situation: no repeat chatter
    s.health.clear()                                                        # refilled
    s.state.waiting_hb_at = 0.0                                             # (skip the 5 s rate limit)
    s.cycle()
    cleared = [h for h in s.heartbeats if h.get("waiting") == [] and h["force"]]
    assert cleared                         # [] = nothing waits any more


def test_whole_queue_pauses_only_when_every_printer_is_faulty(shop_factory):
    s = shop_factory([LASER, INKJET], health={**BAD("HP Laser"), **BAD("Canon Colour", "Paper Jam")})
    s.queue = [job(1, [(10, "bw", "A4")])]
    s.cycle()
    assert s.printed == [] and s.statuses(1) == []
    assert s.heartbeats and s.heartbeats[-1].get("pause_reason")
    s.health.pop("HP Laser")                                 # one printer comes back
    s.cycle()
    assert s.printed == [(1, 10, "HP Laser")]


def test_a3_order_without_a3_printer_stays_queued_with_a_reason(shop_factory):
    s = shop_factory([LASER, INKJET])
    s.queue = [job(1, [(10, "bw", "A3")])]
    for _ in range(3):
        s.cycle()
    assert s.printed == [] and s.statuses(1) == []
    assert s.state.waiting == [{"job_id": 1, "reason": "No printer set up for A3 black & white"}]


def test_owner_override_prints_there_and_waits_when_that_printer_is_faulty(shop_factory):
    s = shop_factory([LASER, LASER2], health=BAD("Brother Laser", "Paper Jam"))
    s.queue = [job(1, [(10, "bw", "A4", "Brother Laser")])]
    s.cycle()
    assert s.printed == [] and "Brother Laser: Paper Jam" in s.state.waiting[0]["reason"]
    s.health.clear()
    s.cycle()
    assert s.printed == [(1, 10, "Brother Laser")]
    status = [d for p, d in s.patches if "status" in d and d["status"] == "ready"][0]
    assert status["files_printed"] == [{"file_id": 10, "printer": "Brother Laser"}]


def test_parallel_two_printers_print_at_the_same_time(shop_factory):
    s = shop_factory([LASER, INKJET], parallel=True)
    s.gate = threading.Event()
    s.queue = [job(1, [(10, "bw", "A4")]), job(2, [(20, "color", "A4")])]
    s.cycle()
    deadline = time.time() + 5
    while time.time() < deadline and s.max_active < 2:
        time.sleep(0.01)
    assert s.max_active == 2, "both printers should be printing at once"
    s.gate.set()
    s.wait_idle()
    assert sorted(s.printed) == [(1, 10, "HP Laser"), (2, 20, "Canon Colour")]
    assert s.statuses(1) == ["printing", "ready"] and s.statuses(2) == ["printing", "ready"]


def test_parallel_files_on_one_printer_never_overlap_and_keep_order(shop_factory):
    s = shop_factory([LASER], parallel=True, print_delay=0.03)
    s.queue = [job(i, [(i * 10, "bw", "A4")]) for i in range(1, 4)]
    for _ in range(40):
        s.cycle()
        if len([1 for j in s.queue if ag.already_printed(s.conn, j["id"])]) == 3:
            break
        time.sleep(0.05)
    s.wait_idle()
    assert s.max_active_per_printer == 1
    assert [j for j, _, _ in s.printed] == [1, 2, 3]


def test_acceptance_five_bw_orders_spread_over_two_printers(shop_factory):
    s = shop_factory([LASER, LASER2, INKJET], parallel=True, print_delay=0.02)
    s.queue = [job(i, [(i * 10, "bw", "A4")]) for i in range(1, 6)]
    for _ in range(80):
        s.cycle()
        if all(ag.already_printed(s.conn, j["id"]) for j in s.queue):
            break
        time.sleep(0.03)
    s.wait_idle()
    used = [p for _, _, p in s.printed]
    assert len(used) == 5 and "Canon Colour" not in used
    assert used.count("HP Laser") >= 2 and used.count("Brother Laser") >= 2


def test_in_flight_job_is_never_dispatched_twice(shop_factory):
    s = shop_factory([LASER], parallel=True)
    s.gate = threading.Event()
    s.queue = [job(1, [(10, "bw", "A4")])]
    for _ in range(5):
        s.cycle()                                            # the job is still printing: must not start again
    s.gate.set()
    s.wait_idle()
    s.cycle()
    assert s.printed == [(1, 10, "HP Laser")]
    assert s.statuses(1).count("printing") == 1


def test_parallel_false_is_the_sequential_behaviour(shop_factory):
    s = shop_factory([LASER, INKJET], parallel=False, print_delay=0.05)
    s.queue = [job(1, [(10, "bw", "A4")]), job(2, [(20, "color", "A4")])]
    s.cycle()
    s.cycle()
    assert s.max_active == 1                                 # never two files at once
    assert sorted(s.printed) == [(1, 10, "HP Laser"), (2, 20, "Canon Colour")]


def test_failed_job_is_not_retried_in_a_hot_loop(shop_factory):
    s = shop_factory([LASER])
    s.queue = [job(1, [(10, "bw", "A4")])]
    s.fail_files = {(1, 10)}
    for _ in range(4):
        s.cycle()
    assert s.statuses(1) == ["printing", "failed"]
    assert s.state.waiting == []


def test_partial_failure_still_reports_ready_with_note(shop_factory):
    s = shop_factory([LASER])
    s.queue = [job(1, [(10, "bw", "A4"), (11, "bw", "A4")])]
    s.fail_files = {(1, 11)}
    s.cycle()
    final = [d for p, d in s.patches if d.get("status") in ("ready", "failed")][-1]
    assert final["status"] == "ready" and "1/2" in final["agent_note"]
    assert final["files_printed"] == [{"file_id": 10, "printer": "HP Laser"}]


def test_separator_page_goes_on_each_printer_after_its_last_file(shop_factory, monkeypatch):
    s = shop_factory([LASER, INKJET])
    monkeypatch.setattr(ag, "SEPARATOR_PAGE", True)
    s.queue = [job(1, [(10, "bw", "A4"), (11, "color", "A4")])]
    s.cycle()
    seps = [x[1] for x in s.patches if x[0] == "separator"]
    assert sorted(seps) == ["Canon Colour", "HP Laser"]


# ---------------------------------------------------------------------------------------------------
# crash / restart: never twice, never lost
# ---------------------------------------------------------------------------------------------------

def test_restart_does_not_reprint_finished_files_and_prints_the_rest(shop_factory):
    s = shop_factory([LASER, INKJET])
    j = job(1, [(10, "bw", "A4"), (11, "color", "A4")])
    # what a crashed agent left behind: file 10 finished, file 11 was in the printer
    ag.mark_file(s.conn, 1, 10, 1, "HP Laser", "printed")
    ag.mark_file(s.conn, 1, 11, 1, "Canon Colour", "printing")
    s.queue = [j]                                            # owner pressed Print again (same attempt)
    s.cycle()
    assert s.printed == [(1, 11, "Canon Colour")]            # file 10 was NOT printed again
    final = [d for p, d in s.patches if d.get("status") == "ready"][0]
    assert "already been printed earlier" in final["agent_note"]
    assert {x["file_id"] for x in final["files_printed"]} == {10, 11}


def test_reprint_is_a_new_attempt_and_prints_everything_again(shop_factory):
    s = shop_factory([LASER])
    ag.mark_file(s.conn, 1, 10, 1, "HP Laser", "printed")
    s.queue = [job(1, [(10, "bw", "A4")], attempt=2)]
    s.cycle()
    assert s.printed == [(1, 10, "HP Laser")]


def test_job_whose_files_were_all_printed_is_only_reported(shop_factory):
    s = shop_factory([LASER], health=BAD("HP Laser"))        # printer even faulty: nothing needs printing
    ag.mark_file(s.conn, 1, 10, 1, "HP Laser", "printed")
    s.queue = [job(1, [(10, "bw", "A4")])]
    s.health.clear()
    s.cycle()
    assert s.printed == [] and s.statuses(1)[-1] == "ready"


def test_startup_recovers_a_printing_job_whose_files_are_all_done(shop_factory, monkeypatch):
    s = shop_factory([LASER])
    ag.mark_file(s.conn, 7, 70, 1, "HP Laser", "printed")
    ag.mark_file(s.conn, 7, 71, 1, "HP Laser", "printed")
    j = job(7, [(70, "bw", "A4"), (71, "bw", "A4")])
    resp = type("R", (), {"ok": True, "json": lambda self: [j]})()
    monkeypatch.setattr(ag, "api_get", lambda path, **kw: resp)
    ag.check_interrupted_printing_jobs(s.conn)
    ready = [d for p, d in s.patches if p == "/api/jobs/7/status"]
    assert ready and ready[0]["status"] == "ready"
    assert {x["file_id"] for x in ready[0]["files_printed"]} == {70, 71}
    # a half-printed job is left for the owner (no automatic reprint)
    ag.mark_file(s.conn, 8, 80, 1, "HP Laser", "printed")
    j2 = job(8, [(80, "bw", "A4"), (81, "bw", "A4")])
    resp2 = type("R", (), {"ok": True, "json": lambda self: [j2]})()
    monkeypatch.setattr(ag, "api_get", lambda path, **kw: resp2)
    n = len(s.patches)
    ag.check_interrupted_printing_jobs(s.conn)
    assert len(s.patches) == n


# ---------------------------------------------------------------------------------------------------
# legacy mode: no printers from the server -> config.ini slots, as before
# ---------------------------------------------------------------------------------------------------

def test_legacy_mode_uses_config_slots_and_isolates_faults(shop_factory, monkeypatch):
    s = shop_factory([])                                      # server sent nothing
    monkeypatch.setattr(ag, "PRINTERS", {"bw": "Slot BW", "color": "Slot Colour", "a3": "Slot BW"})
    monkeypatch.setattr(ag, "discover_printer_info", lambda force=False: [
        {"name": n, "color": None, "a3": None, "duplex": None, "virtual": False} for n in ("Slot BW", "Slot Colour")])
    assert ag.routing_printers() == []
    s.health.update(BAD("Slot Colour", "Out of Paper"))
    s.queue = [job(1, [(10, "color", "A4")]), job(2, [(20, "bw", "A4")])]
    s.cycle()
    assert s.printed == [(2, 20, "Slot BW")]                  # old behaviour paused everything; now only the colour job waits
    assert "Slot Colour" in s.state.waiting[0]["reason"]
    s.health.update(BAD("Slot BW"))                           # now both are faulty -> whole queue pauses
    s.queue = [job(3, [(30, "bw", "A4")])]
    s.cycle()
    assert (3, 30, "Slot BW") not in s.printed


# ---------------------------------------------------------------------------------------------------
# heartbeat: sends printers[], applies and stores printers_config
# ---------------------------------------------------------------------------------------------------

def test_heartbeat_sends_printers_and_applies_server_config(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    ag.init_db(conn)
    monkeypatch.setattr(ag, "_server_printers", [])
    monkeypatch.setattr(ag, "_discovery_real", True)
    monkeypatch.setattr(ag, "_last_heartbeat", 0.0)
    info = [
        {"name": "HP Laser", "color": False, "a3": False, "duplex": True, "virtual": False},
        {"name": "Microsoft Print to PDF", "color": None, "a3": None, "duplex": None, "virtual": True},
    ]
    monkeypatch.setattr(ag, "discover_printer_info", lambda force=False: info)
    sent = {}

    class Resp:
        ok = True

        def json(self):
            return {"ok": True, "enable_agent_predownload": True,
                    "printers_config": [{"id": 5, "os_name": "HP Laser", "color": False, "bw": True,
                                         "paper_sizes": ["A4"], "duplex": True, "default": True},
                                        {"id": 9, "os_name": "Not Installed Here"}]}

    def fake_post(path, data):
        sent.update(data)
        return Resp()
    monkeypatch.setattr(ag, "api_post_response", fake_post)
    health = {"HP Laser": {"ok": False, "printer": "HP Laser", "faults": ["Paper Jam"]}}
    ag.maybe_heartbeat(force=True, health_map=health, conn=conn, waiting=[{"job_id": 3, "reason": "x"}])
    by_name = {p["name"]: p for p in sent["printers"]}
    assert by_name["HP Laser"]["ok"] is False and by_name["HP Laser"]["faults"] == ["Paper Jam"]
    assert by_name["HP Laser"]["duplex"] is True and by_name["Microsoft Print to PDF"]["virtual"] is True
    assert sent["waiting"] == [{"job_id": 3, "reason": "x"}]
    ag._last_heartbeat = 0.0
    ag.maybe_heartbeat(force=True, health_map=health, conn=conn, waiting=[])
    assert sent["waiting"] == []                         # an empty list is sent too, so the server can clear old reasons
    ag._last_heartbeat = 0.0
    del sent["waiting"]
    ag.maybe_heartbeat(force=True, health_map=health, conn=conn)
    assert "waiting" not in sent                         # callers that do not know about it send nothing
    assert [p["os_name"] for p in ag.routing_printers()] == ["HP Laser"]       # unknown name dropped
    stored = json.loads(ag.kv_get(conn, "printers_config"))
    assert [p["os_name"] for p in stored] == ["HP Laser"]
    # restart: the stored list is used again before the next heartbeat
    monkeypatch.setattr(ag, "_server_printers", [])
    ag.restore_printer_config(conn)
    assert [p["os_name"] for p in ag.routing_printers()] == ["HP Laser"]


# ---------------------------------------------------------------------------------------------------
# discovery helpers
# ---------------------------------------------------------------------------------------------------

def test_capability_guesses_from_names_and_cups_output():
    assert ag.caps_from_name("Canon Colour imageCLASS")["color"] is True
    assert ag.caps_from_name("Epson A3 Pro")["a3"] is True
    assert ag.caps_from_name("HP LaserJet 1020")["a3"] is None            # 'a3' only as its own word
    assert ag.caps_from_name("Canon MFC-A3000")["a3"] is None
    cups = """PageSize/Media Size: *A4 A3 Letter Legal
ColorModel/Color Model: *Gray RGB CMYK
Duplex/2-Sided Printing: *None DuplexNoTumble DuplexTumble
Resolution/Resolution: *600dpi 1200dpi"""
    assert ag.parse_lpoptions(cups) == {"color": True, "a3": True, "duplex": True}
    mono = "PageSize/Media Size: *A4 Letter\nColorModel/Color Model: *Gray\nDuplex/2-Sided: *None"
    assert ag.parse_lpoptions(mono) == {"color": False, "a3": False, "duplex": False}
    assert ag.parse_lpoptions("") == {"color": None, "a3": None, "duplex": None}
    assert ag.parse_lpoptions("garbage without colon\n::\nfoo:") == {"color": None, "a3": None, "duplex": None}


def test_windows_capabilities_from_the_print_driver(monkeypatch):
    class FakeWin32:
        def OpenPrinter(self, name):
            return 1

        def ClosePrinter(self, h):
            pass

        def GetPrinter(self, h, level):
            return {"pPortName": "USB001"}

        def DeviceCapabilities(self, name, port, cap):
            assert port == "USB001"
            return {32: 1, 2: [9, 8, 1], 7: 1}[cap]       # colour device, papers include 8 (A3), duplex
    monkeypatch.setattr(ag, "IS_WINDOWS", True)
    monkeypatch.setattr(ag, "HAS_WIN32PRINT", True)
    monkeypatch.setattr(ag, "win32print", FakeWin32(), raising=False)
    assert ag._windows_caps("X") == {"color": True, "a3": True, "duplex": True}

    class Broken(FakeWin32):
        def DeviceCapabilities(self, name, port, cap):
            return -1
    monkeypatch.setattr(ag, "win32print", Broken(), raising=False)
    assert ag._windows_caps("X") == {"color": None, "duplex": None}
    monkeypatch.setattr(ag, "win32print", None, raising=False)
    assert ag._windows_caps("X") == {}


def test_discovery_keeps_last_good_list_when_a_rescan_fails(monkeypatch):
    monkeypatch.setattr(ag, "_cached_printer_info", [])
    monkeypatch.setattr(ag, "_discovery_real", False)
    monkeypatch.setattr(ag, "_scan_printer_names", lambda: ["HP Laser", "Microsoft Print to PDF"])
    monkeypatch.setattr(ag, "_windows_caps", lambda n: {})
    monkeypatch.setattr(ag, "_linux_caps", lambda n: {})
    info = ag.discover_printer_info(force=True)
    assert [i["name"] for i in info] == ["HP Laser", "Microsoft Print to PDF"]
    assert [i["virtual"] for i in info] == [False, True] and ag._discovery_real is True
    monkeypatch.setattr(ag, "_scan_printer_names", lambda: [])          # PowerShell hiccup
    assert [i["name"] for i in ag.discover_printer_info(force=True)] == ["HP Laser", "Microsoft Print to PDF"]


# ---------------------------------------------------------------------------------------------------
# Windows fallback must never print on the wrong printer
# ---------------------------------------------------------------------------------------------------

def test_shellexecute_fallback_names_the_printer(monkeypatch):
    calls = []

    class FakeApi:
        def ShellExecute(self, hwnd, verb, path, params, cwd, show):
            calls.append((verb, params))

    class FakeWin32:
        default = "Default One"

        def GetDefaultPrinter(self):
            return self.default
    import sys, types
    fake_mod = types.ModuleType("win32api")
    fake_mod.ShellExecute = FakeApi().ShellExecute
    monkeypatch.setitem(sys.modules, "win32api", fake_mod)
    monkeypatch.setattr(ag, "IS_WINDOWS", True)
    monkeypatch.setattr(ag, "HAS_WIN32PRINT", True)
    monkeypatch.setattr(ag, "win32print", FakeWin32(), raising=False)
    monkeypatch.setattr(ag, "find_sumatra", lambda: None)   # a real SumatraPDF on this PC must not be used
    monkeypatch.setattr(ag, "get_printer_health", lambda n: {"ok": True, "faults": []})
    monkeypatch.setattr(ag, "snapshot_spooler_job_ids", lambda n: set())
    monkeypatch.setattr(ag, "wait_for_spooler_drain", lambda n, ids: (True, "ok"))
    assert ag.print_file(Path("a.pdf"), {"copies": 1}, 1, printer="Canon Colour") is True
    assert ag.print_file(Path("a.pdf"), {"copies": 1}, 1, printer="Default One") is True
    assert calls == [("printto", '"Canon Colour"'), ("print", None)]


# ---------------------------------------------------------------------------------------------------
# Quick Print: printer choice, validated against this PC's printers
# ---------------------------------------------------------------------------------------------------

PDF = b"%PDF-1.4\n%fake\n"


def _qp(monkeypatch, tmp_path, printers):
    monkeypatch.setattr(ag, "CACHE_DIR", tmp_path)
    names = {p["os_name"] for p in printers}
    monkeypatch.setattr(ag, "_server_printers", [])
    monkeypatch.setattr(ag, "_discovery_real", True)
    monkeypatch.setattr(ag, "discover_printer_info", lambda force=False: [
        {"name": n, "color": None, "a3": None, "duplex": None, "virtual": n.startswith("Microsoft")} for n in sorted(names | {"Microsoft Print to PDF"})])
    if printers:
        ag.apply_server_printers(printers, names)
    monkeypatch.setattr(ag, "get_printer_health", lambda n: {"ok": True, "printer": n, "faults": []})
    calls = []
    monkeypatch.setattr(ag, "print_file", lambda pdf, opts, copies, printer=None: calls.append(printer) or True)
    srv = ag.start_quick_print_server(0)
    assert srv is not None
    return srv, calls


def _post(srv, data, token=None, **kw):
    port = srv.server_address[1]
    return requests.post(f"http://127.0.0.1:{port}/print",
                         headers={"Origin": f"http://127.0.0.1:{port}", "X-QP-Token": token or srv.qp_token},
                         files={"file": ("a.pdf", PDF, "application/pdf")}, data=data, timeout=5, **kw)


def test_quick_print_printer_dropdown_and_validation(monkeypatch, tmp_path):
    srv, calls = _qp(monkeypatch, tmp_path, [LASER, INKJET])
    try:
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        page = requests.get(base + "/", timeout=5).text
        assert 'name="printer"' in page and "Auto" in page
        # the list needs the token and a valid Host header
        assert requests.get(base + "/printers", timeout=5).status_code == 403
        assert requests.get(base + "/printers", headers={"X-QP-Token": "wrong"}, timeout=5).status_code == 403
        assert requests.get(base + "/printers", headers={"X-QP-Token": srv.qp_token, "Host": "evil.example"}, timeout=5).status_code == 403
        r = requests.get(base + "/printers", headers={"X-QP-Token": srv.qp_token}, timeout=5)
        assert r.status_code == 200
        assert [p["value"] for p in r.json()["printers"]] == ["HP Laser", "Canon Colour"]   # only the shop's enabled printers
        # Auto routes by what the file needs
        assert _post(srv, {"color_mode": "color", "copies": "1"}).json()["printer"] == "Canon Colour"
        assert _post(srv, {"color_mode": "bw", "copies": "1", "printer": "auto"}).json()["printer"] == "HP Laser"
        # a printer picked by hand must exist on this PC
        r = _post(srv, {"printer": "Canon Colour", "copies": "2"})
        assert r.status_code == 200 and calls[-1] == "Canon Colour"
        n = len(calls)
        for bad in ("Nope", "HP Laser; calc", "../../x", "x" * 1000, "hp laser"):
            r = _post(srv, {"printer": bad})
            assert r.status_code == 400 and "Unknown printer" in r.json()["error"], bad
        assert len(calls) == n                                  # nothing was printed for a rejected printer
        # the old protections still apply
        assert _post(srv, {}, token="wrong").status_code == 403
        assert _post(srv, {"copies": "501"}).status_code == 400
        assert _post(srv, {"copies": "0"}).status_code == 400
        assert len(calls) == n
    finally:
        srv.shutdown()


def test_quick_print_auto_reports_when_no_printer_can_do_the_job(monkeypatch, tmp_path):
    srv, calls = _qp(monkeypatch, tmp_path, [LASER])
    try:
        r = _post(srv, {"color_mode": "color"})
        assert r.status_code == 400 and "No printer set up for A4 colour" in r.json()["error"]
        assert calls == []
    finally:
        srv.shutdown()


def test_quick_print_without_server_printers_lists_real_printers_only(monkeypatch, tmp_path):
    srv, calls = _qp(monkeypatch, tmp_path, [])
    try:
        monkeypatch.setattr(ag, "PRINTERS", {"bw": "Microsoft Print to PDF"})
        port = srv.server_address[1]
        r = requests.get(f"http://127.0.0.1:{port}/printers", headers={"X-QP-Token": srv.qp_token}, timeout=5)
        assert r.status_code == 200 and r.json()["printers"] == []     # only the virtual PDF printer exists here
    finally:
        srv.shutdown()


def test_wizard_no_longer_asks_for_printer_slots():
    import inspect
    src = inspect.getsource(ag.run_setup_wizard)
    assert "B&W Printer" not in src and "Colour Printer" not in src and "A3 Printer" not in src
    assert "Settings > Printers" in src


def test_run_loop_starts_prints_and_stops_cleanly(shop_factory, monkeypatch, tmp_path):
    """The real run(): start-up, a few cycles, printing, clean shutdown."""
    s = shop_factory([LASER, INKJET], parallel=True)
    s.queue = [job(1, [(10, "bw", "A4")]), job(2, [(20, "color", "A4")])]
    monkeypatch.setattr(ag, "API_KEY", "test-key")
    monkeypatch.setattr(ag, "DB_PATH", tmp_path / "state.db")
    monkeypatch.setattr(ag, "start_quick_print_server", lambda port=0: None)
    monkeypatch.setattr(ag, "_set_windows_keep_awake", lambda active: None)
    monkeypatch.setattr(ag, "api_get", lambda path, **kw: None)
    monkeypatch.setattr(ag, "PARALLEL_PRINTERS", True)

    class Stop(Exception):
        pass
    sleeps = []

    def fake_sleep(secs):
        sleeps.append(secs)
        if len(sleeps) > 40 or (len(s.printed) == 2 and len(s.statuses(1)) == 2 and len(s.statuses(2)) == 2):
            raise Stop()
        time.sleep(0.02)
    monkeypatch.setattr(ag.time, "sleep", fake_sleep)
    with pytest.raises(Stop):
        ag.run()
    assert sorted(s.printed) == [(1, 10, "HP Laser"), (2, 20, "Canon Colour")]
    assert s.heartbeats, "the loop must keep sending heartbeats"


def test_find_sumatra_looks_in_the_usual_install_folders(tmp_path, monkeypatch):
    """SumatraPDF's installer does not add itself to PATH; the agent must still find it (a missed
    SumatraPDF silently drops copies / page ranges / colour settings)."""
    monkeypatch.setattr(ag, "SUMATRA_PATH", "definitely-missing-sumatra.exe")
    monkeypatch.setattr(ag, "BASE_DIR", tmp_path / "agent_folder")
    monkeypatch.setattr(ag.shutil, "which", lambda n: None)
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)
    assert ag.find_sumatra() is None

    local = tmp_path / "Local"
    (local / "SumatraPDF").mkdir(parents=True)
    exe = local / "SumatraPDF" / "SumatraPDF.exe"
    exe.write_bytes(b"x")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert ag.find_sumatra() == str(exe)                 # per-user install

    pf = tmp_path / "PF"
    (pf / "SumatraPDF").mkdir(parents=True)
    exe2 = pf / "SumatraPDF" / "SumatraPDF.exe"
    exe2.write_bytes(b"x")
    monkeypatch.setenv("ProgramFiles", str(pf))
    assert ag.find_sumatra() == str(exe2)                # all-users install wins

    monkeypatch.setattr(ag, "SUMATRA_PATH", str(exe))
    assert ag.find_sumatra() == str(exe)                 # an explicit config path wins over both


# ── readable copies of order files: cache/orders/Name_date_time_token.pdf ─────────────────────

def _order(**kw):
    job = {"id": 6, "token_number": "H-006", "customer_name": "Charan", "created_at": "2026-12-11T10:30:00",
           "files": [{"id": 6}]}
    job.update(kw)
    return job


def test_named_copy_uses_customer_name_and_shop_clock(tmp_path, monkeypatch):
    import os, time
    if not hasattr(time, "tzset"):
        pytest.skip("needs time.tzset (Linux/macOS); the logic is the same on Windows")
    monkeypatch.setattr(ag, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(ag, "NAMED_COPIES", True)
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    try:
        src = tmp_path / "job_6_file_6.pdf"
        src.write_bytes(b"%PDF-1.4 test")
        job = _order()
        dest = ag.save_named_copy(job, job["files"][0], src)
        # the server's 10:30 is UTC, the shop clock is UTC+5:30
        assert dest == tmp_path / "orders" / "Charan_2026-12-11_16-00_H-006.pdf"
        assert dest.read_bytes() == b"%PDF-1.4 test"
        assert ag.save_named_copy(job, job["files"][0], src) == dest          # second call changes nothing
        assert sorted(p.name for p in (tmp_path / "orders").iterdir()) == ["Charan_2026-12-11_16-00_H-006.pdf"]
    finally:
        monkeypatch.delenv("TZ", raising=False)
        time.tzset()


def test_named_copy_safe_names_and_multi_file_orders(tmp_path, monkeypatch):
    monkeypatch.setattr(ag, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(ag, "NAMED_COPIES", True)
    assert ag._safe_name('Ravi: "Kumar" / <A|B>?*') == "Ravi_Kumar_A_B"
    assert ag._safe_name("   ") == "Customer" and ag._safe_name(None) == "Customer"
    assert ag._safe_name("రవి కుమార్") == "రవి_కుమార్"          # other languages stay readable
    assert len(ag._safe_name("x" * 200)) <= 40
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    job = _order(customer_name='A/B', files=[{"id": 1}, {"id": 2}, {"id": 3}])
    names = {ag.save_named_copy(job, f, src).name for f in job["files"]}
    assert len(names) == 3 and all(n.startswith("A_B_2026-12-11_") and n.endswith(".pdf") for n in names)
    assert {n.rsplit("_", 1)[1] for n in names} == {"1.pdf", "2.pdf", "3.pdf"}
    # two orders by the same person in the same minute never overwrite each other
    other = _order(id=7, token_number="H-007", customer_name='A/B')
    assert ag.save_named_copy(other, other["files"][0], src).name != ag.save_named_copy(
        _order(customer_name='A/B'), {"id": 6}, src).name


def test_named_copy_never_breaks_printing_and_can_be_switched_off(tmp_path, monkeypatch):
    monkeypatch.setattr(ag, "CACHE_DIR", tmp_path)
    src = tmp_path / "a.pdf"
    src.write_bytes(b"x")
    monkeypatch.setattr(ag, "NAMED_COPIES", False)
    assert ag.save_named_copy(_order(), {"id": 6}, src) is None
    assert not (tmp_path / "orders").exists()
    monkeypatch.setattr(ag, "NAMED_COPIES", True)
    assert ag.save_named_copy(_order(), {"id": 6}, None) is None                         # no file yet
    assert ag.save_named_copy(_order(created_at="garbage"), {"id": 6}, src) is not None  # bad time: still saved
    assert ag.save_named_copy(None, {"id": 6}, src) is None                              # broken input: no exception
    (tmp_path / "blocker").write_text("a file where the folder should be")
    monkeypatch.setattr(ag, "CACHE_DIR", tmp_path / "blocker")
    assert ag.save_named_copy(_order(), {"id": 6}, src) is None                          # unwritable: no exception


def test_named_copies_are_deleted_after_24_hours_with_the_cache(tmp_path):
    import os, time
    (tmp_path / "orders").mkdir()
    old_pdf, old_copy = tmp_path / "job_1_file_1.pdf", tmp_path / "orders" / "Old_2026-12-10_09-00_H-001.pdf"
    new_pdf, new_copy = tmp_path / "job_2_file_2.pdf", tmp_path / "orders" / "New_2026-12-11_09-00_H-002.pdf"
    for p in (old_pdf, old_copy, new_pdf, new_copy):
        p.write_bytes(b"x")
    long_ago = time.time() - 25 * 3600
    for p in (old_pdf, old_copy):
        os.utime(p, (long_ago, long_ago))
    assert ag.cleanup_pdf_cache(tmp_path, 24) == 2
    assert not old_pdf.exists() and not old_copy.exists()
    assert new_pdf.exists() and new_copy.exists()


def test_predownload_saves_the_readable_copy_when_an_order_reaches_the_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(ag, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(ag, "NAMED_COPIES", True)
    monkeypatch.setattr(ag, "ENABLE_PREDOWNLOAD", True)
    monkeypatch.setattr(ag, "_server_predownload_enabled", True)

    def fake_download(job_id, file_id, expected_sha256=""):
        p = tmp_path / f"job_{job_id}_file_{file_id}.pdf"
        p.write_bytes(b"%PDF")
        return p
    monkeypatch.setattr(ag, "download_file", fake_download)
    job = _order()
    job["files"] = [{"id": 6, "upload_status": "ready"}]
    assert ag.predownload_queued_jobs([job]) == 1
    assert [p.name.split("_H-")[0].rsplit("_", 2)[0] for p in (tmp_path / "orders").iterdir()] == ["Charan"]


# ── python agent.py --test-print "Printer name" ───────────────────────────────────────────────

def test_test_page_is_a_valid_one_page_pdf_naming_the_printer():
    pypdf = pytest.importorskip("pypdf")
    import io
    pdf = ag.make_test_pdf('HP LaserJet (M1136) \\ "x"')
    assert pdf.startswith(b"%PDF-1.4") and pdf.rstrip().endswith(b"%%EOF")
    r = pypdf.PdfReader(io.BytesIO(pdf))
    assert len(r.pages) == 1
    text = r.pages[0].extract_text()
    assert "PrintQ test page" in text and "HP LaserJet (M1136)" in text


def _fake_pc(monkeypatch, tmp_path, printers, result=True):
    calls = []
    monkeypatch.setattr(ag, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(ag, "discover_printers", lambda force=False: printers)
    monkeypatch.setattr(ag, "is_virtual_printer", lambda n: "pdf" in n.lower())

    def fake_print(path, opts, copies, printer=None):
        calls.append((path.read_bytes()[:5], opts, copies, printer))
        return result
    monkeypatch.setattr(ag, "print_file", fake_print)
    return calls


def test_test_print_uses_the_real_print_path_and_reports_the_result(tmp_path, monkeypatch, capsys):
    calls = _fake_pc(monkeypatch, tmp_path, ["Microsoft Print to PDF", "HP LaserJet M1136"])
    assert ag.run_test_print() == 0                                  # only one real printer: no name needed
    assert calls[-1][3] == "HP LaserJet M1136" and calls[-1][0] == b"%PDF-" and calls[-1][1]["color_mode"] == "bw"
    assert "OK" in capsys.readouterr().out
    assert ag.run_test_print("hp laserjet m1136", color=True) == 0     # any capitalisation, colour mode on request
    assert calls[-1][1]["color_mode"] == "color" and calls[-1][3] == "HP LaserJet M1136"


def test_test_print_asks_which_printer_and_rejects_unknown_names(tmp_path, monkeypatch, capsys):
    calls = _fake_pc(monkeypatch, tmp_path, ["HP Mono", "Epson Colour", "Microsoft Print to PDF"])
    assert ag.run_test_print() == 2 and not calls                    # two real printers: must choose
    out = capsys.readouterr().out
    assert "HP Mono" in out and "Epson Colour" in out and "virtual" in out
    assert ag.run_test_print("Canon Nothing") == 2 and not calls
    assert 'no printer called "Canon Nothing"' in capsys.readouterr().out


def test_test_print_failure_is_reported_not_raised(tmp_path, monkeypatch, capsys):
    _fake_pc(monkeypatch, tmp_path, ["HP Mono"], result=False)
    assert ag.run_test_print("HP Mono") == 1
    assert "FAILED" in capsys.readouterr().out

    def boom(*a, **k):
        raise RuntimeError("spooler exploded")
    monkeypatch.setattr(ag, "print_file", boom)
    assert ag.run_test_print("HP Mono") == 1
