import os
import shutil
import signal
import subprocess
import pathlib
import tempfile
import textwrap
import xml.etree.ElementTree as ET
import zipfile

from PIL import Image, ImageDraw, ImageOps, ImageSequence

try:
    import pypdf
    PDF_LIB = "pypdf"
except ImportError:
    import PyPDF2 as pypdf
    PDF_LIB = "pypdf2"


SUPPORTED_LIBRE = {
    ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls",
    ".odt", ".odp", ".ods", ".rtf", ".csv", ".txt",
}
SUPPORTED_IMAGE = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".tiff", ".webp"}
SUPPORTED_PDF   = {".pdf"}
SUPPORTED_ZIP   = {".zip"}
SUPPORTED_ALL   = SUPPORTED_PDF | SUPPORTED_LIBRE | SUPPORTED_IMAGE | SUPPORTED_ZIP


LO_PROFILE_PREFIX = "lo_profile_"
CONVERT_TIMEOUT_SECONDS = 90


def _kill_tree(proc: subprocess.Popen) -> None:
    """Stop the converter AND everything it started. LibreOffice's launcher starts soffice.bin, which does the work: killing only the
    launcher left the worker running (100% CPU, hundreds of MB) and every later conversion got slower."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)       # the converter runs in a process group of its own (start_new_session)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.communicate(timeout=5)                    # reap it and close its pipes
    except Exception:
        pass


def _run_converter(cmd: list[str], timeout: float, env: dict) -> subprocess.CompletedProcess:
    """subprocess.run for LibreOffice, with a time limit that really stops it (see _kill_tree)."""
    extra = {"start_new_session": True} if os.name == "posix" else {}
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, **extra)
    try:
        out, err = proc.communicate(timeout=timeout)
    except BaseException:
        _kill_tree(proc)
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except OSError:
        return True            # exists, but belongs to somebody else
    return True


def _sweep_stale_lo_profiles(tmp: pathlib.Path) -> None:
    """Every restart of the server used to leave its own lo_profile_<pid> folder (tens of MB) behind for ever. A profile whose
    process is gone is nobody's any more. (Windows: os.kill(pid, 0) would END that process, so nothing is swept there.)"""
    if os.name != "posix":
        return
    try:
        folders = list(tmp.glob(LO_PROFILE_PREFIX + "*"))
    except OSError:
        return
    for d in folders:
        tail = d.name[len(LO_PROFILE_PREFIX):]
        if tail.isdigit() and int(tail) != os.getpid() and not _pid_exists(int(tail)):
            shutil.rmtree(d, ignore_errors=True)


def _find_libreoffice() -> str | None:
    for cmd in ("libreoffice", "soffice"):
        found = shutil.which(cmd)
        if found:
            return found
    for win_path in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ):
        if os.path.exists(win_path):
            return win_path
    return None


def _render_text_pages_to_pdf(lines: list[str], out_pdf: pathlib.Path) -> str:
    """Render plain text lines into an A4-proportioned multi-page PDF using Pillow."""
    page_w, page_h = 1240, 1754
    margin_x, margin_y = 80, 90
    line_h = 28
    max_lines_per_page = (page_h - 2 * margin_y) // line_h

    wrapped: list[str] = []
    for raw in lines:
        if not raw.strip():
            wrapped.append("")
        else:
            wrapped.extend(textwrap.wrap(raw, width=85) or [""])
    if not wrapped:
        wrapped = ["(Empty document)"]

    pages: list[Image.Image] = []
    for i in range(0, len(wrapped), max_lines_per_page):
        chunk = wrapped[i:i + max_lines_per_page]
        img = Image.new("RGB", (page_w, page_h), "white")
        draw = ImageDraw.Draw(img)
        y = margin_y
        for line in chunk:
            draw.text((margin_x, y), line, fill="black")
            y += line_h
        pages.append(img)

    pages[0].save(str(out_pdf), "PDF", resolution=150.0, save_all=True, append_images=pages[1:])
    return str(out_pdf.resolve())


def _extract_office_xml_fallback(input_path: pathlib.Path, out_pdf: pathlib.Path) -> str:
    """
    Dev fallback when LibreOffice is not installed locally (e.g. Windows without LibreOffice):
    extracts text from .docx/.pptx/.txt/.csv and renders a readable multi-page PDF.
    """
    suffix = input_path.suffix.lower()
    if suffix in (".txt", ".csv", ".rtf"):
        text = input_path.read_text(encoding="utf-8", errors="replace")
        return _render_text_pages_to_pdf(text.splitlines(), out_pdf)

    if suffix == ".docx":
        lines: list[str] = []
        with zipfile.ZipFile(input_path, "r") as zf:
            if "word/document.xml" in zf.namelist():
                root = ET.fromstring(zf.read("word/document.xml"))
                for p in root.iter():
                    if p.tag.endswith("}p"):
                        texts = [t.text for t in p.iter() if t.tag.endswith("}t") and t.text]
                        lines.append("".join(texts))
        return _render_text_pages_to_pdf(lines or [input_path.name], out_pdf)

    if suffix == ".pptx":
        lines = []
        with zipfile.ZipFile(input_path, "r") as zf:
            slides = sorted(
                n for n in zf.namelist()
                if n.startswith("ppt/slides/slide") and n.endswith(".xml")
            )
            for idx, slide_name in enumerate(slides, 1):
                lines.append(f"--- Slide {idx} ---")
                root = ET.fromstring(zf.read(slide_name))
                texts = [t.text for t in root.iter() if t.tag.endswith("}t") and t.text]
                lines.extend(texts)
                lines.append("")
        return _render_text_pages_to_pdf(lines or [input_path.name], out_pdf)

    raise RuntimeError(
        "LibreOffice is required on the server to convert legacy Office files (.doc/.ppt/.xls)."
    )


def save_upload(file_data: bytes, filename: str, shop_id: int, job_id: int, upload_dir: str) -> str:
    """
    Save bytes to upload_dir/shop_{shop_id}/job_{job_id}/filename.
    Returns the relative path (relative to upload_dir).
    """
    relative_dir = os.path.join(f"shop_{shop_id}", f"job_{job_id}")
    absolute_dir = os.path.join(upload_dir, relative_dir)
    os.makedirs(absolute_dir, exist_ok=True)

    safe_filename = pathlib.Path(filename).name
    absolute_path = os.path.join(absolute_dir, safe_filename)

    with open(absolute_path, "wb") as f:
        f.write(file_data)

    return os.path.join(relative_dir, safe_filename)


def convert_to_pdf(input_path: str, upload_dir: str) -> str:
    """
    Convert a file to PDF. Returns the absolute PDF path.
    - PDF: return as-is.
    - Office/text types: LibreOffice headless (with isolated profile), or Python fallback in dev.
    - Image types: Pillow -> PDF.
    - ZIP: safe unpack + recursive convert + merge.
    """
    p = pathlib.Path(input_path)
    suffix = p.suffix.lower()

    if suffix in SUPPORTED_PDF:
        try:
            reader = pypdf.PdfReader(str(p), strict=False)
            if reader.is_encrypted:
                raise ValueError("Password-protected PDFs are not supported. Remove the password and re-upload.")
            num_pages = len(reader.pages)
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"Corrupt or unreadable PDF file: {e}") from e
        if num_pages <= 0:
            raise ValueError("PDF file contains 0 pages")
        return str(p.resolve())

    if suffix in SUPPORTED_LIBRE:
        out_dir = str(p.parent.resolve())
        pdf_path = p.parent / (p.stem + ".pdf")
        lo_bin = _find_libreoffice()
        if lo_bin:
            tmp = pathlib.Path(tempfile.gettempdir())
            _sweep_stale_lo_profiles(tmp)
            lo_profile = tmp / f"{LO_PROFILE_PREFIX}{os.getpid()}"     # one per process, reused: a fresh profile makes every start slower
            env = dict(os.environ)
            env.setdefault("HOME", tempfile.gettempdir())
            try:
                result = _run_converter(
                    [
                        lo_bin,
                        "--headless",
                        "--norestore",
                        "--nofirststartwizard",
                        f"-env:UserInstallation={lo_profile.as_uri()}",
                        "--convert-to", "pdf",
                        "--outdir", out_dir,
                        str(p.resolve()),
                    ],
                    timeout=CONVERT_TIMEOUT_SECONDS,
                    env=env,
                )
                if result.returncode != 0:
                    raise RuntimeError(f"LibreOffice conversion failed: {result.stderr}")
                if not pdf_path.exists():
                    raise FileNotFoundError(f"Expected converted PDF not found: {pdf_path}")
            except BaseException:
                # A converter that hung, crashed or made nothing may have left a half-written profile and a lock file in it:
                # throw it away so the next customer's conversion starts clean.
                shutil.rmtree(lo_profile, ignore_errors=True)
                raise
            return str(pdf_path.resolve())

        return _extract_office_xml_fallback(p, pdf_path)

    if suffix in SUPPORTED_IMAGE:
        pdf_path = p.parent / (p.stem + ".pdf")
        frames: list[Image.Image] = []
        with Image.open(input_path) as raw_img:
            for raw_frame in ImageSequence.Iterator(raw_img):
                frame = ImageOps.exif_transpose(raw_frame.copy())
                has_alpha = frame.mode in ("RGBA", "LA") or (
                    frame.mode == "P" and "transparency" in frame.info
                )
                if has_alpha:
                    rgba = frame.convert("RGBA")
                    white_bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    white_bg.paste(rgba, mask=rgba.split()[-1])
                    frame = white_bg
                elif frame.mode != "RGB":
                    frame = frame.convert("RGB")
                frames.append(frame)
        if not frames:
            raise ValueError("Image file contained 0 readable frames")
        frames[0].save(
            str(pdf_path),
            "PDF",
            resolution=150.0,
            save_all=True,
            append_images=frames[1:],
        )
        return str(pdf_path.resolve())

    if suffix in SUPPORTED_ZIP:
        return _convert_zip_to_pdf(p, upload_dir)

    raise ValueError(f"Unsupported file type for conversion: {suffix}")


def _convert_zip_to_pdf(zip_path: pathlib.Path, upload_dir: str) -> str:
    """Safely extract supported files from a ZIP archive and merge into one PDF."""
    max_files = 100
    max_total_bytes = 1024 * 1024 * 1024  # 1 GB
    extract_dir = pathlib.Path(tempfile.mkdtemp(prefix="printq_zip_", dir=str(zip_path.parent)))
    pdf_parts: list[str] = []

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = [zi for zi in zf.infolist() if not zi.is_dir()]
            if len(infos) > max_files:
                raise ValueError(f"ZIP contains too many files (max {max_files})")

            total_uncompressed = 0
            for idx, info in enumerate(sorted(infos, key=lambda x: x.filename)):
                norm = info.filename.replace("\\", "/")
                if norm.startswith("__MACOSX/") or pathlib.Path(norm).name.startswith("."):
                    continue

                rel = pathlib.PurePosixPath(norm)
                if rel.is_absolute() or ".." in rel.parts:
                    raise ValueError(f"Unsafe path in ZIP archive: {info.filename}")

                total_uncompressed += info.file_size
                if total_uncompressed > max_total_bytes:
                    raise ValueError("ZIP extracted size exceeds limit")

                inner_ext = pathlib.Path(rel.name).suffix.lower()
                if inner_ext not in (SUPPORTED_PDF | SUPPORTED_LIBRE | SUPPORTED_IMAGE):
                    continue

                out_file = extract_dir / f"{idx:04d}_{pathlib.Path(rel.name).name}"
                with zf.open(info, "r") as src, open(out_file, "wb") as dst:
                    shutil.copyfileobj(src, dst)

                pdf_parts.append(convert_to_pdf(str(out_file), upload_dir))

        if not pdf_parts:
            raise ValueError("ZIP archive contained no supported printable files")

        merged_pdf = zip_path.parent / (zip_path.stem + ".pdf")
        writer = pypdf.PdfWriter()
        for part_pdf in pdf_parts:
            reader = pypdf.PdfReader(part_pdf)
            for page in reader.pages:
                writer.add_page(page)
        with open(merged_pdf, "wb") as f:
            writer.write(f)
        return str(merged_pdf.resolve())
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)


def count_pages(pdf_path: str) -> int:
    """Count the number of pages in a PDF. Returns 0 on any error."""
    try:
        reader = pypdf.PdfReader(pdf_path)
        return len(reader.pages)
    except Exception:
        return 0


def generate_thumbnail(pdf_path: str, out_path: str) -> str:
    """
    Generate a thumbnail PNG from the first page of a PDF.
    Tries pdf2image first; falls back to a grey placeholder on failure.
    Returns out_path.
    """
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)

    try:
        from pdf2image import convert_from_path

        pages = convert_from_path(pdf_path, first_page=1, last_page=1, dpi=72)
        if pages:
            img = pages[0]
            w, h = img.size
            new_h = int(h * 300 / w) if w > 0 else 400
            img = img.resize((300, new_h), Image.LANCZOS)
            img.save(out_path, "PNG")
            return out_path
    except (ImportError, Exception):
        pass

    placeholder = Image.new("RGB", (300, 400), color=(180, 180, 180))
    placeholder.save(out_path, "PNG")
    return out_path


def impose_nup_pdf(
    src_pdf_path: str,
    pages_per_sheet: int,
    out_pdf_path: str,
    page_range: str | None = None,
) -> str:
    """
    Create a print-ready N-up PDF (2-up, 4-up, or 6-up onto A4 sheets) using pypdf.
    Filters `page_range` (1-based) BEFORE imposition so the physical printout matches pricing.
    """
    from app.pricing import parse_page_range

    reader = pypdf.PdfReader(src_pdf_path)
    total = len(reader.pages)
    indices = [p - 1 for p in parse_page_range(page_range, total) if 1 <= p <= total]
    selected = [reader.pages[i] for i in indices] if indices else list(reader.pages)

    pps = int(pages_per_sheet or 1)
    if pps <= 1:
        writer = pypdf.PdfWriter()
        for pg in selected:
            writer.add_page(pg)
        with open(out_pdf_path, "wb") as f:
            writer.write(f)
        return out_pdf_path

    # Grid layout: 2-up = 2x1 landscape A4, 4-up = 2x2 portrait A4, 6-up = 3x2 landscape A4
    if pps == 2:
        cols, rows, sheet_w, sheet_h = 2, 1, 842.0, 595.0
    elif pps <= 4:
        cols, rows, sheet_w, sheet_h = 2, 2, 595.0, 842.0
    else:
        cols, rows, sheet_w, sheet_h = 3, 2, 842.0, 595.0

    per_sheet = cols * rows
    cell_w = sheet_w / cols
    cell_h = sheet_h / rows
    margin = 6.0

    writer = pypdf.PdfWriter()
    for start in range(0, len(selected), per_sheet):
        batch = selected[start:start + per_sheet]
        sheet = writer.add_blank_page(width=sheet_w, height=sheet_h)
        for idx, page in enumerate(batch):
            col = idx % cols
            row_from_top = idx // cols
            row_from_bottom = (rows - 1) - row_from_top

            pw = float(page.mediabox.width) or 595.0
            ph = float(page.mediabox.height) or 842.0
            scale = min((cell_w - 2 * margin) / pw, (cell_h - 2 * margin) / ph)
            tx = col * cell_w + (cell_w - pw * scale) / 2.0
            ty = row_from_bottom * cell_h + (cell_h - ph * scale) / 2.0

            op = pypdf.Transformation().scale(scale, scale).translate(tx, ty)
            sheet.merge_transformed_page(page, op)

    with open(out_pdf_path, "wb") as f:
        writer.write(f)
    return out_pdf_path


def file_sha256(file_path: str) -> str:
    """Compute SHA-256 hex digest of a file in streaming chunks."""
    import hashlib

    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            blk = f.read(65536)
            if not blk:
                break
            h.update(blk)
    return h.hexdigest()


def prepare_compact_pdf(
    src_pdf_path: str,
    out_pdf_path: str,
    pages_per_sheet: int = 1,
    page_range: str | None = None,
    color_mode: str = "bw",
) -> str:
    """
    Produce one compact, print-ready PDF per ordered file:
      1. Drop unselected pages (per page_range)
      2. Downscale raster images to <= A4 at 200 dpi (1654x2339) and grayscale when B&W
      3. Apply N-up imposition server-side when pages_per_sheet > 1
      4. Compress page content streams & deduplicate objects
    """
    from app.pricing import parse_page_range

    reader = pypdf.PdfReader(src_pdf_path)
    total = len(reader.pages)
    indices = [p - 1 for p in parse_page_range(page_range, total) if 1 <= p <= total]
    selected_indices = indices if indices else list(range(total))

    work_writer = pypdf.PdfWriter()
    for idx in selected_indices:
        work_writer.add_page(reader.pages[idx])

    max_w, max_h = 1654, 2339
    is_bw = (color_mode or "bw").strip().lower() == "bw"
    for page in work_writer.pages:
        try:
            for imf in list(page.images):
                try:
                    pil = imf.image
                    pw, ph = pil.size
                    needs_resize = pw > max_w or ph > max_h
                    needs_gray = is_bw and pil.mode not in ("1", "L")
                    big_stream = len(imf.data) > 120_000 and pil.mode not in ("1",)
                    if not (needs_resize or needs_gray or big_stream):
                        continue
                    im2 = pil
                    if is_bw:
                        im2 = im2.convert("L")
                    elif im2.mode not in ("RGB", "L"):
                        im2 = im2.convert("RGB")
                    if needs_resize:
                        im2.thumbnail((max_w, max_h), Image.LANCZOS)
                    imf.replace(im2, quality=80)
                except Exception:
                    continue
        except Exception:
            pass

    pps = int(pages_per_sheet or 1)
    tmp_path = f"{out_pdf_path}.tmp"
    os.makedirs(os.path.dirname(os.path.abspath(out_pdf_path)), exist_ok=True)

    if pps > 1:
        inter_path = f"{out_pdf_path}.inter.pdf"
        try:
            with open(inter_path, "wb") as f:
                work_writer.write(f)
            impose_nup_pdf(inter_path, pps, tmp_path, page_range=None)
            final_reader = pypdf.PdfReader(tmp_path)
            final_writer = pypdf.PdfWriter()
            for pg in final_reader.pages:
                final_writer.add_page(pg)
        finally:
            try:
                if os.path.exists(inter_path):
                    os.remove(inter_path)
            except OSError:
                pass
    else:
        final_writer = work_writer

    for pg in final_writer.pages:
        try:
            pg.compress_content_streams()
        except Exception:
            pass
    try:
        final_writer.compress_identical_objects(remove_identicals=True, remove_orphans=True)
    except Exception:
        pass

    with open(tmp_path, "wb") as f:
        final_writer.write(f)
    os.replace(tmp_path, out_pdf_path)
    return out_pdf_path


def content_disposition_inline(filename: str) -> str:
    """Build RFC 5987 Content-Disposition safe for non-ASCII HTTP headers."""
    import urllib.parse

    clean = pathlib.Path(filename or "document").name
    dl_name = clean if clean.lower().endswith(".pdf") else f"{clean}.pdf"
    ascii_fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in dl_name)
    if not ascii_fallback.strip("_."):
        ascii_fallback = "document.pdf"
    encoded = urllib.parse.quote(dl_name, safe="")
    return f'inline; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def get_file_url(stored_path: str, base_url: str) -> str:
    return base_url.rstrip("/") + "/uploads/" + stored_path.lstrip("/")
