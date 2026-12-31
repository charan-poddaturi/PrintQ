from datetime import datetime
import sqlalchemy as sa
from sqlalchemy import (
    Column, Integer, BigInteger, String, Float, Boolean, DateTime, Text, ForeignKey, Index, UniqueConstraint
)
from app.database import Base


class Shop(Base):
    __tablename__ = "shops"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    slug = Column(String, unique=True, index=True, nullable=False)
    logo_url = Column(String, nullable=True)
    is_active = Column(Boolean, default=True)
    # Shop PC key and payment-SMS webhook secret: only hashes are stored (see app/agentkeys.py). A shop whose PC has not
    # paired yet, or whose key was reset, has no key hash and no PC can log in as it.
    api_key_hash = Column(String, unique=True, index=True, nullable=True)
    api_key_prefix = Column(String(8), nullable=True)
    api_key_set_at = Column(DateTime, nullable=True)
    webhook_secret_hash = Column(String, nullable=True)
    webhook_secret_set_at = Column(DateTime, nullable=True)
    owner_email = Column(String, nullable=False)
    commission_pct = Column(Float, default=5.0)
    min_order = Column(Float, default=0.0)
    plan = Column(String, default="trial")
    plan_expiry = Column(DateTime, nullable=True)
    open = Column(Boolean, default=True)
    accepted_file_types = Column(
        String,
        default="pdf,doc,docx,ppt,pptx,xls,xlsx,odt,odp,ods,txt,csv,rtf,jpg,jpeg,png,webp,bmp,gif,tiff,zip",
    )
    # Per-shop limits. Defaults are modest on purpose; the server-wide ceiling is settings.MAX_FILE_SIZE_MB.
    max_file_size_mb = Column(Integer, default=100)
    max_job_size_mb = Column(Integer, default=300)
    max_files_per_job = Column(Integer, default=20)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Razorpay Route linked account for split payments
    razorpay_account_id = Column(String, nullable=True)
    upi_id = Column(String, nullable=True)
    auto_print = Column(Boolean, default=True)
    pairing_code_hash = Column(String, nullable=True)
    pairing_code_expires_at = Column(DateTime, nullable=True)
    pairing_failed_attempts = Column(Integer, default=0, nullable=False)
    pairing_locked_until = Column(DateTime, nullable=True)

    # Owner self-signup: "pending" until the platform admin has seen the onboarding fee; shops made by the admin are "active".
    signup_status = Column(String, nullable=False, default="active", server_default="active")
    signup_note = Column(String, nullable=True)       # why a signup was rejected (shown to the owner)
    owner_name = Column(String, nullable=True)
    owner_phone = Column(String, nullable=True)
    onboarding_fee = Column(Float, nullable=True)
    onboarding_utr = Column(String, nullable=True, index=True)
    # Terms the admin agrees with each owner: where the shop is, and when the setup fee was received (empty = not paid yet).
    address = Column(String, nullable=True)
    onboarding_paid_at = Column(DateTime, nullable=True)
    # When the owner ticked "I agree" to the Terms and Conditions (empty = not yet).
    terms_accepted_at = Column(DateTime, nullable=True)
    # Delivery: the platform admin approves a shop for delivery (delivery_allowed); the owner then switches it on and off (delivery_on).
    delivery_allowed = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    delivery_on = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    # Set when the platform admin deletes (archives) the shop: it is hidden everywhere and can never be switched back on.
    archived_at = Column(DateTime, nullable=True)


    @property
    def api_key(self):
        raise AttributeError("A shop key is stored as a hash and cannot be read back; see app/agentkeys.py.")

    @api_key.setter
    def api_key(self, value):
        """Shop(api_key=...) and shop.api_key = ... store the hash, so the key itself never reaches the database."""
        from app import agentkeys
        agentkeys.set_key(self, value)

    @property
    def webhook_secret(self):
        raise AttributeError("A webhook secret is stored as a hash and cannot be read back; see app/agentkeys.py.")

    @webhook_secret.setter
    def webhook_secret(self, value):
        from app import agentkeys
        agentkeys.set_webhook_secret(self, value)


class PlatformSetting(Base):
    """Settings the platform admin changes from the admin page (UPI ID for the onboarding fee, fee amount ...)."""
    __tablename__ = "platform_settings"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=True)


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=True)
    email = Column(String, unique=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    role = Column(String, default="staff")
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class DeliveryPlace(Base):
    """A place a shop delivers to (a hostel, a gate, a street) and what that costs the customer."""
    __tablename__ = "delivery_places"

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    fee = Column(Float, nullable=False, default=0.0, server_default="0")
    is_active = Column(Boolean, nullable=False, default=True, server_default=sa.true())
    sort_order = Column(Integer, nullable=False, default=0, server_default="0")


class PaperOption(Base):
    __tablename__ = "paper_options"

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    gsm = Column(Integer, nullable=True)
    is_glossy = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)
    sort_order = Column(Integer, default=0)


class BindingOption(Base):
    __tablename__ = "binding_options"

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    price = Column(Float, default=0.0)
    is_active = Column(Boolean, default=True)
    sort_order = Column(Integer, default=0)


class PricingRule(Base):
    __tablename__ = "pricing_rules"

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False, index=True)
    color_mode = Column(String, nullable=False)
    sides = Column(String, nullable=False)
    paper_size = Column(String, nullable=False)
    paper_option_id = Column(Integer, ForeignKey("paper_options.id"), nullable=True)
    price_per_page = Column(Float, nullable=False)
    is_active = Column(Boolean, default=True)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_shop_status_created", "shop_id", "status", "created_at"),
        Index("ix_jobs_shop_status_prio_created", "shop_id", "status", "priority", "created_at"),
        Index("ix_jobs_shop_token_created", "shop_id", "token", "created_at", "id"),
        UniqueConstraint("shop_id", "token_date", "token", name="uq_jobs_shop_token_date"),
    )

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False, index=True)
    token = Column(String, index=True, nullable=False)
    token_date = Column(String, nullable=True, index=True)
    customer_name = Column(String, nullable=False)
    customer_phone = Column(String, nullable=False)
    status = Column(String, default="uploaded")
    total_pages = Column(Integer, default=0)
    total_price = Column(Float, default=0.0)
    commission_amount = Column(Float, default=0.0)
    payment_method = Column(String, nullable=True)
    payment_status = Column(String, default="unpaid")
    razorpay_order_id = Column(String, nullable=True)
    razorpay_payment_id = Column(String, nullable=True)
    upi_utr = Column(String, nullable=True, index=True)
    notes = Column(String, nullable=True)
    priority = Column(Integer, default=0)  # 0=Normal, 1=Medium, 2=Urgent
    print_attempt = Column(Integer, default=1)
    manual_print_approved = Column(Boolean, default=False)
    push_subscription = Column(Text, nullable=True)   # where to buzz the customer when ready
    paid_at = Column(DateTime, nullable=True)         # when the money was received (set automatically)
    # Delivery (stage 1b): the customer asked for the print to be brought to them and pays by UPI before it prints.
    is_delivery = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    delivery_place = Column(String, nullable=True)    # the place's name as the customer saw it when ordering
    delivery_room = Column(String, nullable=True)     # room, block or landmark the customer typed
    delivery_fee = Column(Float, nullable=False, default=0.0, server_default="0")   # the fee the customer agreed to, in rupees
    delivery_code = Column(String, nullable=True)     # 4-digit handover code: only the customer sees it, the owner types what the customer says
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow)


@sa.event.listens_for(Job.payment_status, "set")
def _stamp_paid_at(job, value, old_value, _initiator):
    """Every way of marking an order paid (dashboard, UPI alert) records when the money arrived."""
    if value != "paid":
        job.paid_at = None
    elif old_value != "paid":
        job.paid_at = datetime.utcnow()


class JobFile(Base):
    __tablename__ = "job_files"

    id = Column(Integer, primary_key=True, index=True)
    job_id = Column(Integer, ForeignKey("jobs.id"), nullable=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=True, index=True)
    public_id = Column(String, unique=True, index=True, nullable=True)
    upload_secret = Column(String, nullable=True)
    attached_at = Column(DateTime, nullable=True)
    original_filename = Column(String, nullable=False)
    stored_path = Column(String, nullable=False)
    pdf_path = Column(String, nullable=True)
    page_count = Column(Integer, default=0)
    color_mode = Column(String, default="bw")
    sides = Column(String, default="single")
    paper_size = Column(String, default="A4")
    paper_option_id = Column(Integer, ForeignKey("paper_options.id"), nullable=True)
    pages_per_sheet = Column(Integer, default=1)
    page_range = Column(String, nullable=True)
    copies = Column(Integer, default=1)
    orientation = Column(String, default="auto")
    binding_option_id = Column(Integer, ForeignKey("binding_options.id"), nullable=True)
    cover = Column(Boolean, default=False)
    notes = Column(String, nullable=True)
    price = Column(Float, default=0.0)
    upload_status = Column(String, default="pending", index=True)
    processing_attempts = Column(Integer, default=0)
    processing_started_at = Column(DateTime, nullable=True)
    error_message = Column(String, nullable=True)
    thumbnail_path = Column(String, nullable=True)
    # Owner override: print this file on this specific printer (NULL = automatic routing)
    printer_id = Column(Integer, ForeignKey("shop_printers.id"), nullable=True)
    # Name of the printer that actually printed this file (audit / dashboard)
    printed_on = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class ShopTokenCounter(Base):
    __tablename__ = "shop_token_counters"
    __table_args__ = (
        UniqueConstraint("shop_id", "token_date", name="uq_token_counter_shop_date"),
    )

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False, index=True)
    token_date = Column(String, nullable=False, index=True)
    seq = Column(Integer, nullable=False, default=0)


class AgentHeartbeat(Base):
    __tablename__ = "agent_heartbeats"

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), unique=True, nullable=False)
    last_seen = Column(DateTime, nullable=False)
    version = Column(String, nullable=True)
    printer_names = Column(String, nullable=True)
    paused = Column(Boolean, default=False)
    paused_reason = Column(String, nullable=True)
    printer_health = Column(Text, nullable=True)
    waiting_jobs = Column(Text, nullable=True)      # JSON [{job_id, reason}]: orders the agent cannot start yet


class ShopPrinter(Base):
    """A printer attached to a shop's PC. Created automatically from agent heartbeats; the owner
    edits name / enabled / capabilities in the dashboard (heartbeats never overwrite those edits)."""
    __tablename__ = "shop_printers"
    __table_args__ = (
        UniqueConstraint("shop_id", "os_name", name="uq_shop_printer_shop_os_name"),
    )

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False, index=True)
    os_name = Column(String, nullable=False)              # exact printer name on the shop PC
    display_name = Column(String, nullable=True)          # friendly name chosen by the owner (<= 60 chars)
    is_enabled = Column(Boolean, nullable=False, default=True, server_default=sa.true())
    supports_color = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    supports_bw = Column(Boolean, nullable=False, default=True, server_default=sa.true())
    paper_sizes = Column(String, nullable=False, default="A4", server_default="A4")  # comma list, e.g. "A4,A3"
    supports_duplex = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    is_default = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    is_virtual = Column(Boolean, nullable=False, default=False, server_default=sa.false())
    online = Column(Boolean, nullable=False, default=True, server_default=sa.true())
    faults = Column(Text, nullable=True)                  # JSON list of short fault strings
    last_seen_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    job_id = Column(Integer, ForeignKey("jobs.id"), nullable=True)
    action = Column(String, nullable=False)
    detail = Column(Text, nullable=True)
    ip = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class CommissionLedger(Base):
    __tablename__ = "commission_ledger"
    __table_args__ = (
        Index("ix_commission_shop_status", "shop_id", "status"),
        UniqueConstraint("job_id", name="uq_commission_ledger_job_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False, index=True)
    job_id = Column(Integer, ForeignKey("jobs.id"), nullable=False, index=True)
    gross_amount = Column(Float, nullable=False)
    commission_pct = Column(Float, nullable=False)
    commission_amount = Column(Float, nullable=False)
    payment_method = Column(String, nullable=False)
    status = Column(String, default="pending")
    created_at = Column(DateTime, default=datetime.utcnow)


class Settlement(Base):
    __tablename__ = "settlements"

    id = Column(Integer, primary_key=True, index=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=False)
    period_start = Column(DateTime, nullable=False)
    period_end = Column(DateTime, nullable=False)
    total_commission = Column(Float, nullable=False)
    status = Column(String, default="pending")
    paid_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("scope", "key", name="uq_idempotency_scope_key"),
    )

    id = Column(Integer, primary_key=True, index=True)
    scope = Column(String, nullable=False)
    key = Column(String, nullable=False)
    request_hash = Column(String, nullable=False)
    status_code = Column(Integer, nullable=False, default=200)
    response_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class PairingLockout(Base):
    __tablename__ = "pairing_lockouts"

    ip = Column(String, primary_key=True)
    failed_attempts = Column(Integer, default=0, nullable=False)
    locked_until = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow)


class UploadUsage(Base):
    """Bytes received per day, per shop and per client network: the daily upload quotas (see app/uploadguard.py)."""
    __tablename__ = "upload_usage"

    day = Column(String(10), primary_key=True)      # UTC day, YYYY-MM-DD
    scope = Column(String(8), primary_key=True)     # "shop" or "ip"
    key = Column(String, primary_key=True)          # the shop id, or the client network
    bytes_used = Column(BigInteger, nullable=False, default=0)


class Rider(Base):
    """A freelance delivery rider. Not a shop user: own table, own sign-in (phone + password), own token."""
    __tablename__ = "riders"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    phone = Column(String, unique=True, index=True, nullable=False)       # 10 digits
    upi_id = Column(String, nullable=False)                               # where withdrawals are paid
    hashed_password = Column(String, nullable=False)
    status = Column(String, nullable=False, default="pending", server_default="pending")   # pending | active | suspended | rejected
    created_at = Column(DateTime, default=datetime.utcnow)
    approved_at = Column(DateTime, nullable=True)
    last_login_at = Column(DateTime, nullable=True)


class RiderWithdrawal(Base):
    """A rider asking for the whole wallet to be paid out by UPI. The admin pays it outside Varna and records the reference."""
    __tablename__ = "rider_withdrawals"
    __table_args__ = (
        # At most one open request per rider, enforced by the database itself so two taps at once cannot both succeed.
        Index("uq_rider_one_open_withdrawal", "rider_id", unique=True,
              sqlite_where=sa.text("status = 'requested'"), postgresql_where=sa.text("status = 'requested'")),
    )

    id = Column(Integer, primary_key=True, index=True)
    rider_id = Column(Integer, ForeignKey("riders.id"), nullable=False, index=True)
    amount = Column(Float, nullable=False)
    upi_id = Column(String, nullable=False)                               # the UPI ID at the moment of the request
    status = Column(String, nullable=False, default="requested", server_default="requested")   # requested | paid | rejected
    requested_at = Column(DateTime, default=datetime.utcnow)
    paid_at = Column(DateTime, nullable=True)
    reference = Column(String, nullable=True)                             # the UPI reference of the payment
    note = Column(String, nullable=True)                                  # why a request was rejected


class RiderWalletEntry(Base):
    """One line of a rider's wallet. The balance is the sum of the amounts: earnings and corrections add, withdrawals take away."""
    __tablename__ = "rider_wallet_entries"
    __table_args__ = (
        Index("ix_rider_wallet_rider_created", "rider_id", "created_at"),
        UniqueConstraint("job_id", "kind", name="uq_rider_wallet_job_kind"),   # one earning per delivered order
    )

    id = Column(Integer, primary_key=True, index=True)
    rider_id = Column(Integer, ForeignKey("riders.id"), nullable=False, index=True)
    kind = Column(String, nullable=False)                                 # earning | withdrawal | withdrawal_reversed | adjustment
    amount = Column(Float, nullable=False)                                # rupees, + or -
    job_id = Column(Integer, ForeignKey("jobs.id"), nullable=True)
    shop_id = Column(Integer, ForeignKey("shops.id"), nullable=True, index=True)   # the shop whose delivery fee paid an earning
    withdrawal_id = Column(Integer, ForeignKey("rider_withdrawals.id"), nullable=True)
    note = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
