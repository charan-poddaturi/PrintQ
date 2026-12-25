"""
T3: what happens when the document converter misbehaves.

Word, Excel, PowerPoint and text files are converted to PDF by LibreOffice, a big program that can hang, crash, or finish without
producing anything. Whatever it does, the customer's file must end up either 'ready' or 'error' (never stuck on 'processing', never
'ready' without a PDF), the converter must not be left running, and the NEXT customer's file must still convert.

LibreOffice is replaced by a tiny stand-in program, so the real command line, the real timeout and the real clean-up run.
"""
import os
import stat
import subprocess
import sys
import textwrap
import time

import pytest
from pypdf import PdfWriter
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_URL", "sqlite:///./test_printq_live.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("UPLOAD_DIR", "./test_uploads")

from app import file_handler, tasks
from app.config import settings
from app.models import JobFile, Shop
from tests.dbfixture import make_engine

FAKE = '''#!{python}
import os, shutil, sys, time
args = sys.argv[1:]
with open({log!r}, "a") as f:
    f.write(" ".join(args) + "\\n")
with open({pidfile!r}, "w") as f:
    f.write(str(os.getpid()))
mode = {mode!r}
outdir = args[args.index("--outdir") + 1]
source = args[-1]
for a in args:
    if a.startswith("-env:UserInstallation=file://"):
        profile = a[len("-env:UserInstallation=file://"):]
        from urllib.parse import unquote
        os.makedirs(unquote(profile), exist_ok=True)
        with open(os.path.join(unquote(profile), "registrymodifications.xcu"), "w") as f:
            f.write("profile data")
if mode == "ok":
    shutil.copy({good_pdf!r}, os.path.join(outdir, os.path.splitext(os.path.basename(source))[0] + ".pdf"))
elif mode == "hang":
    time.sleep(120)
elif mode == "hang_with_child":
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    with open({pidfile!r} + ".child", "w") as f:
        f.write(str(child.pid))
    time.sleep(120)
elif mode == "slow":
    started = time.time()
    time.sleep(0.6)
    shutil.copy({good_pdf!r}, os.path.join(outdir, os.path.splitext(os.path.basename(source))[0] + ".pdf"))
    with open({log!r} + ".times", "a") as f:
        f.write("%f %f\\n" % (started, time.time()))
elif mode == "crash":
    sys.stderr.write("Fatal error: could not load the document")
    sys.exit(1)
elif mode == "silent":
    pass
'''


def _pdf(path, pages=1):
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=595, height=842)
    with open(path, "wb") as f:
        w.write(f)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    engine, cleanup = make_engine("sqlite", tmp_path)
    Session = sessionmaker(bind=engine)
    up = tmp_path / "uploads"
    up.mkdir()
    monkeypatch.setattr(tasks, "SessionLocal", Session)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(up))
    good = tmp_path / "good.pdf"
    _pdf(good)
    s = Session()
    shop = Shop(name="C", slug="c-shop", owner_email="c@x.local", api_key="k" * 64, is_active=True)
    s.add(shop)
    s.commit()

    class Env:
        pass

    e = Env()
    e.Session, e.shop_id, e.up, e.tmp, e.good = Session, shop.id, up, tmp_path, str(good)
    e.log, e.pidfile = tmp_path / "libreoffice.log", tmp_path / "libreoffice.pid"

    def use_converter(mode):
        script = tmp_path / "fake-libreoffice"
        script.write_text(FAKE.format(python=sys.executable, log=str(e.log), pidfile=str(e.pidfile), mode=mode, good_pdf=e.good))
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        monkeypatch.setattr(file_handler, "_find_libreoffice", lambda: str(script))

    def hurry(seconds):
        """The real limit is 90 s; the same code path with a shorter one."""
        real_run = file_handler._run_converter
        monkeypatch.setattr(file_handler, "_run_converter", lambda cmd, timeout, env: real_run(cmd, seconds, env))

    def add_file(name, content=b"document", pages=None):
        path = up / name
        if pages:
            _pdf(path, pages)
        else:
            path.write_bytes(content)
        d = Session()
        jf = JobFile(shop_id=shop.id, original_filename=name, stored_path=name, upload_status="pending")
        d.add(jf)
        d.commit()
        fid = jf.id
        d.close()
        return fid

    def row(fid):
        d = Session()
        try:
            r = d.query(JobFile).filter(JobFile.id == fid).one()
            d.expunge(r)
            return r
        finally:
            d.close()

    e.use_converter, e.hurry, e.add_file, e.row = use_converter, hurry, add_file, row
    yield e
    s.close()
    cleanup()


def _wait_until_gone(pid, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


def test_a_word_document_is_converted_with_a_headless_libreoffice_of_its_own(env):
    env.use_converter("ok")
    fid = env.add_file("essay.docx")
    tasks.process_job_file(fid)
    r = env.row(fid)
    assert r.upload_status == "ready" and r.pdf_path == "essay.pdf" and r.page_count == 1 and r.thumbnail_path
    assert os.path.exists(env.up / r.pdf_path)
    args = env.log.read_text().split()
    assert "--headless" in args and "--norestore" in args and args[args.index("--convert-to") + 1] == "pdf"
    assert any(a.startswith("-env:UserInstallation=file://") for a in args), "each conversion needs a profile folder of its own"


def test_a_converter_that_hangs_is_stopped_and_the_file_is_failed_not_left_processing(env):
    env.use_converter("hang")
    env.hurry(1)
    fid = env.add_file("huge.xlsx")
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        tasks.process_job_file(fid)
    assert time.monotonic() - started < 30, "the limit did not stop the converter"
    r = env.row(fid)
    assert r.upload_status == "error" and r.error_message and r.pdf_path is None and r.page_count in (0, None)
    pid = int(env.pidfile.read_text())
    assert _wait_until_gone(pid), "the converter was left running after the time limit"


def test_every_conversion_runs_with_a_time_limit_of_a_couple_of_minutes_at_most(env, monkeypatch):
    """The tests above shorten the limit to run fast, so this one looks at what the real code asks for: without a limit at all
    (or an absurd one) a single hanging document would hold the only conversion slot, and every other customer would wait."""
    env.use_converter("ok")
    limits = []
    real_run = file_handler._run_converter

    def spy(cmd, timeout, env):
        limits.append(timeout)
        return real_run(cmd, timeout, env)

    monkeypatch.setattr(file_handler, "_run_converter", spy)
    tasks.process_job_file(env.add_file("essay.docx"))
    assert limits and all(t is not None and 0 < t <= 120 for t in limits), f"time limit given to the converter: {limits}"


def test_only_one_document_is_converted_at_a_time_so_a_small_server_is_not_overwhelmed(env):
    """Three customers upload at once; LibreOffice needs a few hundred MB each, so the three conversions must queue, not overlap."""
    import threading

    env.use_converter("slow")
    ids = [env.add_file(f"doc{i}.docx") for i in range(3)]
    threads = [threading.Thread(target=tasks.process_job_file, args=(i,)) for i in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert all(env.row(i).upload_status == "ready" for i in ids), "every file must still be converted, one after the other"
    spans = sorted(tuple(map(float, line.split())) for line in (env.tmp / "libreoffice.log.times").read_text().splitlines())
    assert len(spans) == 3
    for (_, ended), (next_started, _) in zip(spans, spans[1:]):
        assert next_started >= ended - 0.05, "two documents were being converted at the same time"


@pytest.mark.parametrize("mode,words", [("crash", "LibreOffice conversion failed"), ("silent", "Expected converted PDF not found")])
def test_a_converter_that_fails_or_makes_nothing_gives_an_error_not_a_ready_file(env, mode, words):
    env.use_converter(mode)
    fid = env.add_file("notes.docx")
    with pytest.raises(Exception, match=words):          # the technical reason is raised, so it reaches the server log
        tasks.process_job_file(fid)
    r = env.row(fid)
    assert r.upload_status == "error" and r.error_message and r.pdf_path is None


def test_one_bad_document_does_not_block_the_next_customers_file(env):
    """The conversion slot is released even when a conversion blows up, so the queue keeps moving."""
    env.use_converter("hang")
    env.hurry(1)
    bad = env.add_file("bad.docx")
    good = env.add_file("fine.pdf", pages=2)
    with pytest.raises(subprocess.TimeoutExpired):
        tasks.process_job_file(bad)
    tasks.process_job_file(good)
    assert env.row(bad).upload_status == "error"
    r = env.row(good)
    assert r.upload_status == "ready" and r.page_count == 2


@pytest.mark.parametrize("name,pages,content,words", [
    ("scan.pdf", None, b"this is not a pdf at all", "Corrupt or unreadable PDF"),
    ("thesis.pdf", 5, None, "exceeding max allowed"),
])
def test_a_document_that_cannot_be_used_ends_as_an_error_the_customer_can_act_on(env, monkeypatch, name, pages, content, words):
    monkeypatch.setattr(settings, "MAX_PAGES_PER_FILE", 3)
    fid = env.add_file(name, content=content or b"", pages=pages)
    with pytest.raises(ValueError):
        tasks.process_job_file(fid)
    r = env.row(fid)
    assert r.upload_status == "error" and words in r.error_message and r.pdf_path is None


def test_an_error_leaves_the_customers_original_file_in_place_for_a_retry(env):
    """Nothing is deleted just because the conversion failed: the owner (or the 24-hour sweep) decides."""
    env.use_converter("crash")
    fid = env.add_file("notes.docx", content=b"precious")
    with pytest.raises(Exception):
        tasks.process_job_file(fid)
    assert (env.up / "notes.docx").read_bytes() == b"precious"


# --- what the customer reads when the conversion fails -------------------------------------------------------------------------

LEAKS = ("/", "\\", "libreoffice", "soffice", "Command", "Traceback", "--headless", "UserInstallation", "returncode", "Fatal error", "stderr")


@pytest.mark.parametrize("mode", ["hang", "crash", "silent"])
def test_the_customer_never_reads_server_paths_or_technical_text_when_a_conversion_fails(env, mode):
    """The message is shown on the customer's phone. It used to be the raw exception: the whole LibreOffice command line with the
    server's folders in it, or the converter's own error text."""
    env.use_converter(mode)
    if mode == "hang":
        env.hurry(1)
    fid = env.add_file("notes.docx")
    with pytest.raises(Exception):
        tasks.process_job_file(fid)
    message = env.row(fid).error_message
    assert message, "the customer must be told something"
    for leak in LEAKS + (str(env.up), str(env.tmp)):
        assert leak not in message, f"the customer message shows {leak!r}: {message!r}"
    assert "PDF" in message and "again" in message.lower(), f"it must say what to do: {message!r}"


def test_a_timeout_says_the_file_took_too_long(env):
    env.use_converter("hang")
    env.hurry(1)
    fid = env.add_file("huge.xlsx")
    with pytest.raises(subprocess.TimeoutExpired):
        tasks.process_job_file(fid)
    assert "too long" in env.row(fid).error_message


def test_a_customer_message_for_a_problem_with_the_document_itself_still_says_what_is_wrong(env):
    """Password-protected, damaged or too many pages: those messages are written for the customer and stay, minus any file path."""
    fid = env.add_file("scan.pdf", content=b"this is not a pdf at all")
    with pytest.raises(ValueError):
        tasks.process_job_file(fid)
    message = env.row(fid).error_message
    assert "Corrupt or unreadable PDF" in message
    assert str(env.up) not in message and "/" not in message


@pytest.mark.parametrize("raw,clean", [
    ("Cannot open /srv/uploads/shop_1/job_2/a.pdf: bad header", "Cannot open"),
    ("Failed at C:\\Users\\shop\\x.pdf here", "Failed at"),
    ("Password-protected PDFs are not supported. Remove the password and re-upload.", "Password-protected PDFs are not supported. Remove the password and re-upload."),
])
def test_file_paths_are_removed_from_a_message_meant_for_the_customer(raw, clean):
    out = tasks.customer_message(ValueError(raw))
    assert clean in out and "/srv" not in out and "Users" not in out and "shop_1" not in out


def test_an_unexpected_error_gives_a_plain_sentence_not_the_error_text():
    out = tasks.customer_message(PermissionError(13, "Permission denied", "/srv/uploads/x/y.docx"))
    assert "/srv" not in out and "Permission" not in out and "PDF" in out


# --- what a failed or hung LibreOffice leaves behind on the server -------------------------------------------------------------


def _profiles(tmp):
    return sorted(p.name for p in tmp.glob("lo_profile_*"))


@pytest.fixture()
def tmpdir_of_its_own(tmp_path, monkeypatch):
    import tempfile
    d = tmp_path / "systmp"
    d.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(d))
    return d


def test_the_orphans_of_a_converter_that_hangs_are_stopped_too(env):
    """LibreOffice starts a second program (soffice.bin) that does the work. Killing only the first one left the real worker
    running at 100% CPU with hundreds of MB, and the next conversions got slower and slower."""
    env.use_converter("hang_with_child")
    env.hurry(1)
    fid = env.add_file("huge.docx")
    with pytest.raises(subprocess.TimeoutExpired):
        tasks.process_job_file(fid)
    child = int((env.tmp / "libreoffice.pid.child").read_text())
    assert _wait_until_gone(child), "the program LibreOffice started was left running after the time limit"


def test_a_failed_conversion_leaves_no_profile_folder_behind(env, tmpdir_of_its_own):
    """A profile folder that a killed or crashed LibreOffice used (it holds a lock file) is thrown away, not reused."""
    for mode in ("crash", "silent"):
        env.use_converter(mode)
        with pytest.raises(Exception):
            tasks.process_job_file(env.add_file(f"{mode}.docx"))
        assert _profiles(tmpdir_of_its_own) == [], f"after {mode}: {_profiles(tmpdir_of_its_own)}"
    env.use_converter("hang")
    env.hurry(1)
    with pytest.raises(subprocess.TimeoutExpired):
        tasks.process_job_file(env.add_file("hang.docx"))
    assert _profiles(tmpdir_of_its_own) == []


def test_many_good_conversions_share_one_profile_folder_for_speed_and_never_pile_up(env, tmpdir_of_its_own):
    env.use_converter("ok")
    for i in range(4):
        tasks.process_job_file(env.add_file(f"doc{i}.docx"))
    assert _profiles(tmpdir_of_its_own) == [f"lo_profile_{os.getpid()}"]


def test_profile_folders_of_programs_that_no_longer_exist_are_swept_away(env, tmpdir_of_its_own):
    """Every restart of the server used to leave its own lo_profile_<number> behind, for ever."""
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    for name in (f"lo_profile_{dead.pid}", "lo_profile_424242424"):
        (tmpdir_of_its_own / name).mkdir()
        (tmpdir_of_its_own / name / "registrymodifications.xcu").write_text("old")
    alive_other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        for name in (f"lo_profile_{alive_other.pid}", "lo_profile_notanumber", "something_else"):
            (tmpdir_of_its_own / name).mkdir()
        env.use_converter("ok")
        tasks.process_job_file(env.add_file("doc.docx"))
        left = sorted(p.name for p in tmpdir_of_its_own.iterdir())
        assert f"lo_profile_{dead.pid}" not in left and "lo_profile_424242424" not in left
        assert {f"lo_profile_{alive_other.pid}", "lo_profile_notanumber", "something_else", f"lo_profile_{os.getpid()}"} <= set(left)
    finally:
        alive_other.kill()
        alive_other.wait()
