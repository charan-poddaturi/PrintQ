"""Change your own password (shop owners, staff and the platform admin)."""
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth import (
    ADMIN_COOKIE_NAME,
    create_access_token,
    get_current_user,
    hash_password,
    password_fingerprint,
    set_admin_cookie,
    validate_new_password,
    verify_password,
)
from app.database import get_db
from app.ratelimit import check_login_allowed, clear_login_failures, record_login_failure

router = APIRouter(prefix="/api/account", tags=["account"])


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@router.post("/change-password")
async def change_password(
    body: ChangePasswordRequest,
    request: Request,
    response: Response,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Needs the current password (so a left-open screen cannot be used to lock the owner out).
    Other devices signed in with the old password are signed out; this one gets a fresh token."""
    subject = f"change-password:{user.email}"
    check_login_allowed(request, subject)
    # 400, not 401: the dashboard treats 401 as "session expired" and would sign the owner out.
    if not verify_password(body.current_password, user.hashed_password):
        record_login_failure(request, subject)
        raise HTTPException(status_code=400, detail="The current password is wrong.")
    problem = validate_new_password(body.new_password, body.current_password, user.email)
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    user.hashed_password = hash_password(body.new_password)
    db.commit()
    clear_login_failures(request, subject)

    token = create_access_token({
        "sub": user.email, "role": user.role, "shop_id": user.shop_id,
        "pwv": password_fingerprint(user.hashed_password),
    })
    if request.cookies.get(ADMIN_COOKIE_NAME) and not request.headers.get("authorization"):
        set_admin_cookie(response, request, token)
    return {"ok": True, "access_token": token}
