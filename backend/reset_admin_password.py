"""Reset the platform admin's password from the server's command line (forgot-password for you).

    docker compose exec api python reset_admin_password.py              # first admin, random new password
    docker compose exec api python reset_admin_password.py you@mail.in  # a specific admin

Prints the new password once. Everyone signed in as that admin is signed out.
"""
import os
import secrets
import string
import sys

sys.path.insert(0, os.path.dirname(__file__))

from app.auth import hash_password  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import User  # noqa: E402


def reset(email: str | None = None) -> tuple[str, str]:
    db = SessionLocal()
    try:
        q = db.query(User).filter(User.role == "admin")
        if email:
            q = q.filter(User.email == email.strip())
        user = q.order_by(User.id).first()
        if not user:
            raise SystemExit("No such admin account." if email else "There is no admin account yet.")
        alphabet = string.ascii_letters + string.digits
        new_password = "".join(secrets.choice(alphabet) for _ in range(16))
        user.hashed_password = hash_password(new_password)
        db.commit()
        return user.email, new_password
    finally:
        db.close()


if __name__ == "__main__":
    who, pw = reset(sys.argv[1] if len(sys.argv) > 1 else None)
    print(f"Admin: {who}\nNew password: {pw}\nSign in at /admin, then change it under 'Change my password'.")
