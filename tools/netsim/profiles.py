"""Network condition profiles matching field conditions for PrintQ testing."""

from dataclasses import dataclass


@dataclass(frozen=True)
class NetProfile:
    name: str
    rate_mbps: float
    rtt_ms: int
    loss_pct: float
    drop_sec: float = 0.0
    outage_min_s: float = 0.0
    outage_max_s: float = 0.0


CUSTOMER_PROFILE = NetProfile(
    name="customer",
    rate_mbps=10.0,
    rtt_ms=100,
    loss_pct=2.0,
    drop_sec=10.0,
)

SHOP_PROFILE = NetProfile(
    name="shop",
    rate_mbps=1.0,
    rtt_ms=300,
    loss_pct=2.0,
    outage_min_s=10.0,
    outage_max_s=30.0,
)

PROFILES: dict[str, NetProfile] = {
    "customer": CUSTOMER_PROFILE,
    "shop": SHOP_PROFILE,
}
