"""Settings, all from the environment (compose passes the repo's .env plus safet.env)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# SAFE-T "return never marked delivered to you": 50..75 days from the refund debit.
WINDOW_OPENS_DAY = 50
WINDOW_CLOSES_DAY = 75
# fin-engine claims_review/return_lag.md ruling: file on day 70 (5-day buffer). A day-73 filing
# was denied, so the last retry is day 73 and anything later is LAPSED.
FILE_ON_DAY = 70
LAST_TRY_DAY = 73
REFUND_SHARE_MIN = 0.5  # recon outcome rule: refund principal >= 50% of the order principal
SELF_SHIP_MAX_INR = 25_000  # SAFE-T excludes self-ship orders above Rs 25,000
SAFET_CHANNELS = ("FLEX", "EASYSHIP", "MFN")
FLEX_FC = "XEHF"


def _bool(v: str | None, default: bool = False) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("SAFET_DATA", "./safet-data")))
    # Amazon = Airbyte tables (schema amazon_selling_partner); Unicommerce = Fivetran tables
    # (schema unicommerce). Today both are the dockerhost `fivetran` database,
    # which vm144 reaches over tailscale (100.112.109.66:5431).
    amazon_dsn: str = field(default_factory=lambda: os.environ.get(
        "AMAZON_DSN", os.environ.get("WAREHOUSE_DSN", "postgresql://metabase_ro@postgres:5432/fivetran")))
    uc_dsn: str = field(default_factory=lambda: os.environ.get(
        "UC_DSN", os.environ.get("WAREHOUSE_DSN", "postgresql://metabase_ro@postgres:5432/fivetran")))
    lookback_days: int = field(default_factory=lambda: int(os.environ.get("LOOKBACK_DAYS", "120")))
    max_source_age_h: float = field(default_factory=lambda: float(os.environ.get("MAX_SOURCE_AGE_H", "36")))
    # approval is always manual (Rid, 2026-12-07): every claim waits for a person before submit
    approval_mode: str = "manual"
    # filer: off | dry_run (walks the form, never submits) | live
    filer_mode: str = field(default_factory=lambda: os.environ.get("FILER_MODE", "dry_run"))
    max_files_per_run: int = field(default_factory=lambda: int(os.environ.get("MAX_FILES_PER_RUN", "10")))
    pace_s: tuple = (20, 40)
    ratio_cap: float = field(default_factory=lambda: float(os.environ.get("RATIO_CAP", "0.06")))
    verify_with_spapi: bool = field(default_factory=lambda: _bool(os.environ.get("VERIFY_WITH_SPAPI"), True))
    headless: bool = field(default_factory=lambda: _bool(os.environ.get("HEADLESS"), True))
    seller_central: str = field(default_factory=lambda: os.environ.get(
        "SELLER_CENTRAL_URL", "https://sellercentral.amazon.in"))
    # every Seller Central request (sign-in browser and HTTP filing) goes through this proxy
    # (dockerhost tinyproxy) for one steady egress IP; "direct" opts out explicitly
    sc_proxy: str = field(default_factory=lambda: os.environ.get("SC_PROXY", ""))
    webhook_url: str = field(default_factory=lambda: os.environ.get("NOTIFY_WEBHOOK_URL", ""))
    approval_token: str = field(default_factory=lambda: os.environ.get("APPROVAL_TOKEN", ""))
    public_url: str = field(default_factory=lambda: os.environ.get("SAFET_PUBLIC_URL", "http://localhost:3110"))
    cycle_hours: float = field(default_factory=lambda: float(os.environ.get("CYCLE_HOURS", "6")))
    business_hours: tuple = (9, 19)  # IST hours the filer may run

    @property
    def db_path(self) -> Path:
        return self.data_dir / "safet.sqlite3"

    @property
    def audit_dir(self) -> Path:
        return self.data_dir / "audit"

    @property
    def session_path(self) -> Path:
        return self.data_dir / "seller-central-session.json"

    @property
    def flow_path(self) -> Path:
        p = os.environ.get("SAFET_FLOW")
        return Path(p) if p else Path(__file__).with_name("http_flow.json")
