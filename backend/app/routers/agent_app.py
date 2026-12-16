"""Download of the shop PC app with one shop's settings inside. The link comes from the owner's dashboard or the admin page."""
import os
import re

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from fastapi import Request
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.agent_bundle import AppNotReady, build_shop_zip, server_address
from app.auth import verify_agent_download
from app.database import get_db
from app.models import Shop

router = APIRouter(prefix="/api/agent", tags=["agent-app"])


@router.get("/download/{shop_id}")
def download_shop_pc_app(shop_id: int, exp: int, sig: str, request: Request, db: Session = Depends(get_db)):
    if not verify_agent_download(shop_id, sig, exp):
        raise HTTPException(status_code=403, detail="This download link has expired. Go back and tap Download again.")
    shop = db.query(Shop).filter(Shop.id == shop_id).first()
    if not shop or not shop.is_active or getattr(shop, "signup_status", "active") != "active":
        raise HTTPException(status_code=403, detail="This shop is not active yet.")
    try:
        path = build_shop_zip(shop, server_address(request))
    except AppNotReady:
        raise HTTPException(status_code=503, detail="The shop PC app is not ready yet. Please tell PrintQ support.")
    name = re.sub(r"[^A-Za-z0-9-]", "", shop.slug) or "shop"
    return FileResponse(
        path, media_type="application/zip", filename=f"PrintQ-{name}.zip",
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(os.unlink, path),
    )
