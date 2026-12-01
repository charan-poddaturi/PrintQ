import os
import shutil
import subprocess
import pathlib
import io
import tempfile
import zipfile

from PIL import Image

try:
    import pypdf
    PDF_LIB = "pypdf"
except ImportError:
    import PyPDF2 as pypdf
    PDF_LIB = "pypdf2"


SUPPORTED_LIBRE = {".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls", ".odt", ".odp", ".ods"}
SUPPORTED_IMAGE = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".tiff", ".webp"}
SUPPORTED_PDF   = {".pdf"}
SUPPORTED_ZIP   = {".zip"}
SUPPORTED_ALL   = SUPPORTED_PDF | SUPPORTED_LIBRE | SUPPORTED_IMAGE | SUPPORTED_ZIP


def save_upload(file_data: bytes, filename: str, shop_id: int, job_id: int, upload_dir: str) -> str:
    """
    Save bytes to upload_dir/shop_{shop_id}/job_{job_id}/filename.
    Returns the relative path (relative to upload_dir).
    """
    relative_dir = os.path.join(f"shop_{shop_id}", f"job_{job_id}")
    absolute_dir = os.path.join(upload_dir, relative_dir)
    os.makedirs(absolute_dir, exist_ok=True)

    # Sanitize filename
    safe_filename = pathlib.Path(filename).name
    absolute_path = os.path.join(absolute_dir, safe_filename)

    with open(absolute_path, "wb") as f:
        f.write(file_data)

    return os.path.join(relative_dir, safe_filename)


def convert_to_pdf(input_path: str, upload_dir: str) -> str:
    """
    Convert a file to PDF. Returns the absolute PDF path.
    - PDF: return as-is.
    - LibreOffice types: convert via libreoffice --headless.
    - Image types: use Pillow to save as PDF.
    - Other: raise ValueError.
    """
    p = pathlib.Path(input_path)
    suffix = p.suffix.lower()

    if suffix in SUPPORTED_PDF:
        return str(p.resolve())

    if suffix in SUPPORTED_LIBRE:
        out_dir = str(p.parent.resolve())
        result = subprocess.run(
            [
                "libreoffice",
                "--headless",
                "--convert-to", "pdf",
                "--outdir", out_dir,
                str(p.resolve()),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"LibreOffice conversion failed: {result.stderr}"
            )
        pdf_path = p.parent / (p.stem + ".pdf")
        if not pdf_path.exists():
            raise FileNotFoundError(
                f"Expected converted PDF not found: {pdf_path}"
            )
        return str(pdf_path.resolve())

    if suffix in SUPPORTED_IMAGE:
        img = Image.open(input_path)
        if img.mode != "RGB":
            img = img.convert("RGB")
        pdf_path = p.parent / (p.stem + ".pdf")
        img.save(str(pdf_path), "PDF", resolution=100.0)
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
                # Skip macOS resource forks / hidden metadata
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

                # Extract safely with unique prefix to prevent name collisions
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
            # Resize to 300px wide maintaining aspect ratio
            w, h = img.size
            new_h = int(h * 300 / w) if w > 0 else 400
            img = img.resize((300, new_h), Image.LANCZOS)
            img.save(out_path, "PNG")
            return out_path
    except (ImportError, Exception):
        pass

    # Fallback: grey placeholder
    placeholder = Image.new("RGB", (300, 400), color=(180, 180, 180))
    placeholder.save(out_path, "PNG")
    return out_path


def get_file_url(stored_path: str, base_url: str) -> str:
    return base_url.rstrip("/") + "/uploads/" + stored_path.lstrip("/")
