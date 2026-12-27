import re
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Any, Optional, List, Union
from datetime import datetime


class ShopPublicOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    logo_url: Optional[str] = None
    accepted_file_types: str
    max_file_size_mb: int
    max_job_size_mb: int
    max_files_per_job: int
    min_order: float = 0.0
    upi_id: Optional[str] = None
    open: bool


class PaperOptionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    gsm: Optional[int] = None
    is_glossy: bool


class BindingOptionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: Optional[int] = None
    name: str
    price: float


class ShopConfigOut(ShopPublicOut):
    model_config = ConfigDict(from_attributes=True)

    shop_slug: str
    paper_sizes: List[str]
    paper_options: List[PaperOptionOut]
    binding_options: List[BindingOptionOut]
    enable_chunked_upload: bool = True
    enable_offline_queue: bool = True
    delivery: dict = Field(default_factory=lambda: {"available": False, "places": []})


_PAGE_RANGE_PART_RE = re.compile(r"^(\d+)(?:-(\d+))?$")
# en dash, em dash, minus sign, etc. -> plain hyphen (phone keyboards autocorrect "-")
_DASHES = {ord(c): "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"}


class FileOptionsIn(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job_file_id: Optional[Union[int, str]] = None
    upload_secret: Optional[str] = None
    color_mode: str = "bw"
    sides: str = "single"
    paper_size: str = "A4"
    paper_option_id: Optional[int] = None
    pages_per_sheet: int = 1
    page_range: Optional[str] = None
    copies: int = Field(1, ge=1, le=500)
    orientation: str = "auto"
    binding_option_id: Optional[int] = None
    cover: bool = False
    notes: Optional[str] = None
    page_count: int = Field(0, ge=0)

    @field_validator("color_mode")
    @classmethod
    def validate_color_mode(cls, v: str) -> str:
        val = str(v or "").strip().lower()
        if val not in ("bw", "color"):
            raise ValueError("color_mode must be 'bw' or 'color'")
        return val

    @field_validator("sides")
    @classmethod
    def validate_sides(cls, v: str) -> str:
        val = str(v or "").strip().lower()
        if val not in ("single", "double"):
            raise ValueError("sides must be 'single' or 'double'")
        return val

    @field_validator("pages_per_sheet")
    @classmethod
    def validate_pps(cls, v: int) -> int:
        if v not in (1, 2, 4, 6, 9):
            raise ValueError("pages_per_sheet must be one of 1, 2, 4, 6, 9")
        return v

    @field_validator("page_range")
    @classmethod
    def validate_page_range(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        text = str(v).strip().translate(_DASHES)
        if text.lower() in ("all", "*", "full", "everything"):
            return None
        cleaned = ",".join("".join(p.split()) for p in text.split(",") if p.strip())
        if not cleaned:
            return None
        for part in cleaned.split(","):
            m = _PAGE_RANGE_PART_RE.match(part)
            if not m:
                raise ValueError(f"Invalid page range syntax: '{part}'")
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else start
            if start < 1 or end < start:
                raise ValueError(f"Invalid page range bounds: '{part}'")
        return cleaned


class DeliveryIn(BaseModel):
    """Where to bring the print. Both values are checked by the order route (not here), so a mistake
    gets one plain sentence the customer's page can show, not a technical validation list."""
    model_config = ConfigDict(from_attributes=True)

    place_id: Any = None
    room: Any = None


class JobCreate(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    customer_name: str
    customer_phone: str
    payment_method: str = "counter"
    notes: Optional[str] = None
    files: List[FileOptionsIn]
    delivery: Optional[DeliveryIn] = None


class PriceLineItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    filename: str
    pages_selected: int
    pages_per_sheet: int
    effective_pages: int
    copies: int
    price_per_page: float
    binding_price: float
    subtotal: float


class PriceCalcRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    files: List[FileOptionsIn]


class PriceCalcResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    total_price: float
    breakdown: List[PriceLineItem]


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    token: str
    status: str
    total_pages: int
    total_price: float
    commission_amount: float
    payment_method: Optional[str] = None
    payment_status: str
    customer_name: str
    customer_phone: str
    priority: int = 0
    created_at: datetime


class JobStatusOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    token: str
    status: str
    priority: int = 0
    payment_status: str = "unpaid"
    payment_method: Optional[str] = None
    total_price: float = 0.0
    queue_position: int
    estimated_minutes: int
    total_pages: int = 0
    files_count: int = 0
    created_at: datetime
    is_delivery: bool = False
    delivery_place: Optional[str] = None
    delivery_fee: float = 0.0
    amount_due: float = 0.0


class HeartbeatIn(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version: Optional[str] = None
    printer_names: List[str] = []
    paused: bool = False
    paused_reason: Optional[str] = None
    printer_health: Optional[dict] = None
    # Detailed printer list from newer agents: [{name, ok, faults, color, a3, duplex, virtual}].
    # Deliberately loose: bad entries are skipped in app/printers.py instead of failing the heartbeat.
    printers: Optional[Any] = None
    waiting: Optional[Any] = None


class LoginRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    email: str
    password: str


class TokenResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    access_token: str
    token_type: str = "bearer"
    shop_id: Optional[int] = None
    shop_name: Optional[str] = None
    shop_slug: Optional[str] = None
    role: str
