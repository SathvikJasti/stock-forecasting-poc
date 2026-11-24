"""Planning date shared by stock-planner and transport so stockout dates and days-until-stockout agree."""
from datetime import date


def resolve_as_of(configured, first_forecast_quarter: date) -> date:
    """settings planner.as_of if set, else the first day of the first forecast quarter (day after the last actuals)."""
    if configured:
        return configured if isinstance(configured, date) else date.fromisoformat(str(configured))
    return first_forecast_quarter
