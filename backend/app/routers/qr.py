"""
QR Code generation router.
GET /api/shop/{shop_slug}/qr.png  — returns a printable QR poster PNG.
"""

import io
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Shop
from app.network import get_effective_base_url

router = APIRouter(prefix="/api/shop", tags=["qr"])
_QR_CACHE: dict[tuple[str, str], bytes] = {}


@router.get("/{shop_slug}/qr.png")
async def shop_qr_png(shop_slug: str, request: Request, db: Session = Depends(get_db)):
    shop = db.query(Shop).filter(Shop.slug == shop_slug, Shop.is_active == True).first()
    if not shop:
        raise HTTPException(status_code=404, detail="Shop not found")

    try:
        import qrcode  # type: ignore
        from PIL import Image, ImageDraw
    except ImportError:
        raise HTTPException(
            status_code=503,
            detail="qrcode / Pillow not installed. Run: pip install qrcode pillow"
        )

    base = get_effective_base_url(request)
    customer_url = f"{base.rstrip('/')}/s/{shop_slug}"
    shop_name = shop.name or "Print Shop"
    cache_key = (shop_name, customer_url)

    cached = _QR_CACHE.get(cache_key)
    if cached is not None:
        return Response(
            content=cached,
            media_type="image/png",
            headers={
                "Content-Disposition": f'inline; filename="{shop_slug}-qr.png"',
                "Cache-Control": "public, max-age=300",
            },
        )

    # Generate QR
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=10,
        border=4,
    )
    qr.add_data(customer_url)
    qr.make(fit=True)

    qr_img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    qr_w, qr_h = qr_img.size

    # Build poster: white canvas with QR + text
    poster_w = qr_w + 60
    poster_h = qr_h + 160
    poster = Image.new("RGB", (poster_w, poster_h), "white")

    # Paste QR centered
    qr_x = (poster_w - qr_w) // 2
    poster.paste(qr_img, (qr_x, 80))

    draw = ImageDraw.Draw(poster)

    # Title text — use default font (no external font needed)
    shop_name = shop.name or "Print Shop"
    draw.text((poster_w // 2, 30), shop_name, fill="black", anchor="mm")
    draw.text((poster_w // 2, 55), "Scan to place your print order", fill="#555555", anchor="mm")
    draw.text((poster_w // 2, qr_h + 100), customer_url, fill="#1a56db", anchor="mm")
    draw.text((poster_w // 2, qr_h + 130), "No app needed • Works on any phone", fill="#888888", anchor="mm")

    buf = io.BytesIO()
    poster.save(buf, format="PNG")
    png_bytes = buf.getvalue()
    if len(_QR_CACHE) > 200:
        _QR_CACHE.clear()
    _QR_CACHE[cache_key] = png_bytes

    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={
            "Content-Disposition": f'inline; filename="{shop_slug}-qr.png"',
            "Cache-Control": "public, max-age=300",
        },
    )
