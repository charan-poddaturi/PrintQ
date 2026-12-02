from pydantic import BaseModel, ConfigDict, field_validator
from typing import Optional, List, Union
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
    copies: int = 1
    orientation: str = "auto"
    binding_option_id: Optional[int] = None
    cover: bool = False
    notes: Optional[str] = None
    page_count: int = 0


class JobCreate(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    customer_name: str
    customer_phone: str
    payment_method: str = "counter"
    notes: Optional[str] = None
    files: List[FileOptionsIn]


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
    created_at: datetime


class HeartbeatIn(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    version: Optional[str] = None
    printer_names: List[str] = []
    paused: bool = False
    paused_reason: Optional[str] = None
    printer_health: Optional[dict] = None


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
