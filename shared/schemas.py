"""Row schemas (pydantic) and BigQuery table definitions.

NOTE: demand and stock carry an extra `source_file` column (not in the original CLAUDE.md schema) so a re-load can
delete-then-insert by (run_id, source_file) without touching other files of the same run.
"""
from datetime import date
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class DemandRow(BaseModel):
    state: str
    drug: str = Field(min_length=1)
    quarter_start: date
    units: float = Field(ge=0)
    prescriptions: Optional[int] = Field(default=None, ge=0)
    dollars: Optional[float] = Field(default=None, ge=0)

    @field_validator("quarter_start")
    @classmethod
    def _quarter_start(cls, v: date):
        if v.day != 1 or v.month not in (1, 4, 7, 10):
            raise ValueError("quarter_start must be the first day of a quarter")
        return v


class StockRow(BaseModel):
    state: str
    drug: str = Field(min_length=1)
    on_hand: float = Field(ge=0)
    lead_time_days: int = Field(ge=0)
    current_min: Optional[float] = Field(default=None, ge=0)
    current_max: Optional[float] = Field(default=None, ge=0)
    unit_price: Optional[float] = Field(default=None, ge=0)

    @field_validator("current_max")
    @classmethod
    def _max_ge_min(cls, v, info):
        mn = info.data.get("current_min")
        if v is not None and mn is not None and v < mn:
            raise ValueError("current_max is below current_min")
        return v


MODELS = {"demand": DemandRow, "stock": StockRow}
REQUIRED = {
    "demand": ["state", "drug", "quarter_start", "units"],
    "stock": ["state", "drug", "on_hand", "lead_time_days"],
}
FIELD_HELP = {
    "demand": {
        "state": "US state code or name",
        "drug": "drug / product name",
        "quarter_start": "the quarter, as a date or text like '2024 Q3'",
        "units": "units dispensed or reimbursed",
        "prescriptions": "number of prescriptions (optional)",
        "dollars": "total dollars reimbursed (optional)",
    },
    "stock": {
        "state": "US state code or name",
        "drug": "drug / product name",
        "on_hand": "stock on hand (quantity)",
        "lead_time_days": "supplier lead time in days",
        "current_min": "current minimum stock level (optional)",
        "current_max": "current maximum stock level (optional)",
        "unit_price": "price per unit in USD (optional)",
    },
}

# BigQuery columns: (name, type, mode)
BQ_SCHEMAS = {
    "demand": [
        ("run_id", "STRING", "REQUIRED"), ("source_file", "STRING", "REQUIRED"), ("state", "STRING", "REQUIRED"),
        ("drug", "STRING", "REQUIRED"), ("quarter_start", "DATE", "REQUIRED"), ("units", "FLOAT64", "REQUIRED"),
        ("prescriptions", "INT64", "NULLABLE"), ("dollars", "FLOAT64", "NULLABLE"),
    ],
    "stock": [
        ("run_id", "STRING", "REQUIRED"), ("source_file", "STRING", "REQUIRED"), ("state", "STRING", "REQUIRED"),
        ("drug", "STRING", "REQUIRED"), ("on_hand", "FLOAT64", "REQUIRED"), ("lead_time_days", "INT64", "REQUIRED"),
        ("current_min", "FLOAT64", "NULLABLE"), ("current_max", "FLOAT64", "NULLABLE"),
        ("unit_price", "FLOAT64", "NULLABLE"),
    ],
    "forecast": [
        ("run_id", "STRING", "REQUIRED"), ("state", "STRING", "REQUIRED"), ("drug", "STRING", "REQUIRED"),
        ("quarter_start", "DATE", "REQUIRED"), ("p10", "FLOAT64", "REQUIRED"), ("p50", "FLOAT64", "REQUIRED"),
        ("p90", "FLOAT64", "REQUIRED"), ("backtest_wape", "FLOAT64", "NULLABLE"),
        # extra: TRUE if AI.FORECAST returned crossing quantiles and p10/p90 were clamped around p50
        ("quantile_adjusted", "BOOL", "NULLABLE"),
    ],
    "plan": [
        ("run_id", "STRING", "REQUIRED"), ("state", "STRING", "REQUIRED"), ("drug", "STRING", "REQUIRED"),
        ("avg_monthly_use", "FLOAT64", "REQUIRED"), ("safety_stock", "FLOAT64", "REQUIRED"),
        ("reorder_point", "FLOAT64", "REQUIRED"), ("order_now", "BOOL", "REQUIRED"), ("order_qty", "FLOAT64", "REQUIRED"),
        ("stockout_date", "DATE", "NULLABLE"),
    ],
    "transport_benchmarks": [
        ("mode", "STRING", "REQUIRED"), ("cost_per_ton_mile_usd", "FLOAT64", "REQUIRED"),
        ("median_distance_mi", "FLOAT64", "REQUIRED"), ("value_per_kg_usd", "FLOAT64", "REQUIRED"),
        ("source", "STRING", "REQUIRED"),
    ],
    "transport_options": [
        ("run_id", "STRING", "REQUIRED"), ("state", "STRING", "REQUIRED"), ("drug", "STRING", "REQUIRED"),
        ("std_days", "INT64", "REQUIRED"), ("std_cost_usd", "FLOAT64", "REQUIRED"),
        ("exp_days", "INT64", "REQUIRED"), ("exp_cost_usd", "FLOAT64", "REQUIRED"),
        ("recommended", "STRING", "REQUIRED"), ("extra_cost_usd", "FLOAT64", "REQUIRED"),
        # extras (not in the original spec): explain the recommendation
        ("tons", "FLOAT64", "NULLABLE"), ("days_until_stockout", "INT64", "NULLABLE"),
        ("express_still_late", "BOOL", "NULLABLE"),
    ],
    "layouts": [
        ("fingerprint", "STRING", "REQUIRED"), ("mapping", "JSON", "REQUIRED"), ("created_at", "TIMESTAMP", "REQUIRED"),
    ],
    "runs": [
        ("run_id", "STRING", "REQUIRED"), ("created_at", "TIMESTAMP", "REQUIRED"), ("status", "STRING", "NULLABLE"),
        ("files", "STRING", "REPEATED"), ("output_uri", "STRING", "NULLABLE"),
        ("detail", "STRING", "NULLABLE"),   # extra: JSON with per-step status and timings
    ],
}
