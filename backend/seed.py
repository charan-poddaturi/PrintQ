import sys
import os

sys.path.insert(0, os.path.dirname(__file__))

from app.database import SessionLocal
from app.models import Shop, User, PaperOption, BindingOption, PricingRule
from app.auth import hash_password
import secrets


def _ensure_schema():
    from alembic.config import Config as AlembicConfig
    from alembic import command as alembic_command

    ini_path = os.path.join(os.path.dirname(__file__), "alembic.ini")
    cfg = AlembicConfig(ini_path)
    cfg.set_main_option("script_location", os.path.join(os.path.dirname(__file__), "alembic"))
    alembic_command.upgrade(cfg, "head")


def _env_truthy(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def bootstrap_production_admin(db) -> bool:
    """Create initial production admin from ADMIN_EMAIL + ADMIN_PASSWORD if no admin exists."""
    email = (os.getenv("ADMIN_EMAIL") or "").strip()
    password = (os.getenv("ADMIN_PASSWORD") or "").strip()
    if not email or not password:
        return False
    existing_admin = db.query(User).filter(User.role == "admin").first()
    if existing_admin:
        return False
    db.add(User(
        email=email,
        hashed_password=hash_password(password),
        role="admin",
        shop_id=None,
        is_active=True,
    ))
    db.commit()
    print(f"[seed] Bootstrapped production admin user: {email}")
    return True


def seed():
    # Never auto-seed demo accounts or default credentials unless explicitly opted in.
    enable_seed = _env_truthy("ENABLE_SEED", default=False)

    _ensure_schema()
    db = SessionLocal()

    try:
        bootstrap_production_admin(db)

        if not enable_seed:
            print("[seed] Demo seeding disabled (ENABLE_SEED=false). Skipping test-shop & default passwords.")
            return

        # Check if test shop already exists
        existing = db.query(Shop).filter(Shop.slug == "test-shop").first()
        if existing:
            print("Test shop already exists. Skipping seed.")
            return

        # 4. Create Shop
        api_key = secrets.token_hex(32)
        shop = Shop(
            name="Test Print Shop",
            slug="test-shop",
            owner_email="admin@printq.local",
            api_key=api_key,
            commission_pct=5.0,
            plan="trial",
            is_active=True,
        )
        db.add(shop)
        db.flush()

        # 5. Create global admin user
        admin_user = User(
            email="admin@printq.local",
            hashed_password=hash_password("admin123"),
            role="admin",
            shop_id=None,
            is_active=True,
        )
        db.add(admin_user)

        # 5b. Create shop staff user linked to the test shop
        staff_user = User(
            email="staff@test-shop.local",
            hashed_password=hash_password("staff123"),
            role="staff",
            shop_id=shop.id,
            is_active=True,
        )
        db.add(staff_user)
        db.flush()

        # 6. PaperOptions
        paper_options = [
            PaperOption(shop_id=shop.id, name="Normal 70gsm", gsm=70, is_glossy=False, sort_order=0),
            PaperOption(shop_id=shop.id, name="Normal 80gsm", gsm=80, is_glossy=False, sort_order=1),
            PaperOption(shop_id=shop.id, name="Glossy 130gsm", gsm=130, is_glossy=True, sort_order=2),
        ]
        for po in paper_options:
            db.add(po)

        # 7. BindingOptions
        binding_options = [
            BindingOption(shop_id=shop.id, name="Spiral", price=50.0, sort_order=0),
            BindingOption(shop_id=shop.id, name="Stapling", price=10.0, sort_order=1),
            BindingOption(shop_id=shop.id, name="Comb", price=40.0, sort_order=2),
            BindingOption(shop_id=shop.id, name="Wiro", price=60.0, sort_order=3),
        ]
        for bo in binding_options:
            db.add(bo)

        # 8. PricingRules
        pricing_rules = [
            PricingRule(shop_id=shop.id, color_mode="bw",    sides="single", paper_size="A4",    price_per_page=1.50),
            PricingRule(shop_id=shop.id, color_mode="bw",    sides="double", paper_size="A4",    price_per_page=2.50),
            PricingRule(shop_id=shop.id, color_mode="color", sides="single", paper_size="A4",    price_per_page=8.00),
            PricingRule(shop_id=shop.id, color_mode="color", sides="double", paper_size="A4",    price_per_page=15.00),
            PricingRule(shop_id=shop.id, color_mode="bw",    sides="single", paper_size="A3",    price_per_page=3.00),
            PricingRule(shop_id=shop.id, color_mode="color", sides="single", paper_size="A3",    price_per_page=15.00),
            PricingRule(shop_id=shop.id, color_mode="bw",    sides="single", paper_size="A5",    price_per_page=1.00),
            PricingRule(shop_id=shop.id, color_mode="color", sides="single", paper_size="A5",    price_per_page=5.00),
            PricingRule(shop_id=shop.id, color_mode="bw",    sides="double", paper_size="A5",    price_per_page=1.80),
            PricingRule(shop_id=shop.id, color_mode="color", sides="double", paper_size="A5",    price_per_page=9.00),
        ]
        for pr in pricing_rules:
            db.add(pr)

        # 9. Commit everything
        db.commit()

        # 10. Print summary
        print("=== Test Shop Created ===")
        print(f"Shop API Key: {api_key}")
        print("Admin login:  admin@printq.local / admin123")
        print("Staff login:  staff@test-shop.local / staff123")
        print("Customer URL: http://localhost:8000/s/test-shop")
        print("Dashboard URL: http://localhost:8000/dashboard")

    except Exception as e:
        db.rollback()
        print(f"Seed failed: {e}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    seed()
