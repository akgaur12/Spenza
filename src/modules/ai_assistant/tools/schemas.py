"""LangChain `args_schema` models for every tool.

Every field here is a business parameter (category, date range, period,
search term, ...) an LLM may fill in. None of these models ever declares a
`user`/`user_id` field — `ToolContext` supplies the trusted user via
closure (see `context.py`), never as a model-fillable argument. Tests in
`tests/ai_assistant/tools/` assert this directly against every tool's
`args_schema`.
"""

import re
from datetime import date
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from src.modules.analytics.schemas import TrendInterval
from src.modules.recurring_expenses.enums import Frequency, RecurringExpenseStatus

_DATE_DESC = "ISO date (YYYY-MM-DD)."

_LOOSE_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")


def _normalize_date_string(value: object) -> object:
    """Smaller/local models often emit dates without zero-padding (e.g.
    "2026-7-1" instead of "2026-07-01"), which pydantic's strict ISO-8601
    date parser rejects outright as "too short". Reformat the string
    before validation so a tool call doesn't fail purely over formatting
    — pydantic's normal date parsing still runs on the result.
    """
    if isinstance(value, str):
        match = _LOOSE_DATE_RE.match(value.strip())
        if match:
            year, month, day = match.groups()
            return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
    return value


LenientDate = Annotated[date, BeforeValidator(_normalize_date_string)]


class NoArgs(BaseModel):
    """For tools that take no parameters at all."""

    model_config = ConfigDict(json_schema_extra={"example": {}})


class DateRangeArgs(BaseModel):
    start_date: LenientDate | None = Field(
        default=None, description=f"Start of the date range (inclusive). {_DATE_DESC}"
    )
    end_date: LenientDate | None = Field(
        default=None, description=f"End of the date range (inclusive). {_DATE_DESC}"
    )


class GetExpensesArgs(DateRangeArgs):
    category: str | None = Field(default=None, description="Category name to filter by.")
    min_amount: float | None = Field(default=None, gt=0)
    max_amount: float | None = Field(default=None, gt=0)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)


class SearchExpensesArgs(DateRangeArgs):
    search_term: str = Field(
        ..., min_length=1, max_length=255, description="Text to search for in expense descriptions."
    )
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)


class GetExpenseArgs(BaseModel):
    expense_id: str = Field(
        ..., description="The exact expense id, e.g. from a prior get_expenses/search result."
    )


class GetTotalSpendingArgs(DateRangeArgs):
    pass


class GetSpendingTrendsArgs(DateRangeArgs):
    interval: TrendInterval = Field(
        ..., description="Bucket size: daily, weekly, monthly, or yearly."
    )


class GetCategorySpendingArgs(DateRangeArgs):
    pass


class GetTopCategoriesArgs(DateRangeArgs):
    limit: int = Field(default=5, ge=1, le=20)


class GetLargestExpensesArgs(DateRangeArgs):
    limit: int = Field(default=5, ge=1, le=20)


class ComparePeriodsArgs(BaseModel):
    start_date: LenientDate = Field(
        ..., description=f"Start of the period to analyze. {_DATE_DESC}"
    )
    end_date: LenientDate = Field(..., description=f"End of the period to analyze. {_DATE_DESC}")


class GetCategoriesArgs(BaseModel):
    search: str | None = Field(default=None, max_length=255)


class CompareCategoriesArgs(BaseModel):
    start_date: LenientDate = Field(
        ..., description=f"Start of the period to analyze. {_DATE_DESC}"
    )
    end_date: LenientDate = Field(..., description=f"End of the period to analyze. {_DATE_DESC}")


class GetRecurringExpensesArgs(BaseModel):
    status: RecurringExpenseStatus | None = None
    frequency: Frequency | None = None
    search: str | None = Field(default=None, max_length=255)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)


class GetUpcomingRecurringExpensesArgs(BaseModel):
    days_ahead: int = Field(default=30, ge=1, le=365)


class GetReportSummaryArgs(DateRangeArgs):
    pass


_SPENT_AT_DESC = (
    "When the money was spent: ISO date (YYYY-MM-DD) or datetime, read in the user's "
    "timezone. Omit for 'now'. Resolve words like 'yesterday' to a concrete date first."
)


class ProposeCreateExpenseArgs(BaseModel):
    description: str = Field(..., description="What the expense was for, e.g. 'Lunch'.")
    amount: float = Field(
        ..., allow_inf_nan=False, description="Amount in INR, e.g. 250 or 99.5. Must be > 0."
    )
    category: str = Field(..., description="Name of one of the user's categories.")
    spent_at: str | None = Field(default=None, description=_SPENT_AT_DESC)

    model_config = ConfigDict(
        json_schema_extra={"example": {"description": "Lunch", "amount": 250, "category": "Food"}}
    )


class ProposeUpdateExpenseArgs(BaseModel):
    expense_id: str = Field(
        ..., description="Exact id of the expense to change, from get_expenses/get_expense."
    )
    description: str | None = Field(default=None, description="New description, if changing.")
    amount: float | None = Field(
        default=None, allow_inf_nan=False, description="New amount in INR, if changing."
    )
    category: str | None = Field(default=None, description="New category name, if changing.")
    spent_at: str | None = Field(default=None, description=_SPENT_AT_DESC)

    model_config = ConfigDict(
        json_schema_extra={
            "example": {"expense_id": "5e2f3f3a-8b8a-4b1a-9a1a-6f6a1e2c9d10", "amount": 300}
        }
    )


_FREQUENCY_DESC = "One of: daily, weekly, monthly, quarterly, yearly."
_MODE_DESC = (
    "'auto' (default) creates the expense automatically each time it is due; "
    "'reminder' only reminds the user."
)


class ProposeCreateRecurringExpenseArgs(BaseModel):
    description: str = Field(..., description="What it is, e.g. 'Netflix Subscription'.")
    amount: float = Field(
        ..., allow_inf_nan=False, description="Amount in INR per occurrence. Must be > 0."
    )
    category: str = Field(..., description="Name of one of the user's categories.")
    frequency: str = Field(..., description=_FREQUENCY_DESC)
    start_date: str | None = Field(
        default=None,
        description="First occurrence, ISO date YYYY-MM-DD in the user's timezone. Omit for today.",
    )
    end_date: str | None = Field(
        default=None, description="Last date, ISO YYYY-MM-DD. Omit if it never ends."
    )
    generation_mode: str | None = Field(default=None, description=_MODE_DESC)

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "description": "Netflix Subscription",
                "amount": 649,
                "category": "Entertainment",
                "frequency": "monthly",
            }
        }
    )


class ProposeUpdateRecurringExpenseArgs(BaseModel):
    recurring_expense_id: str = Field(
        ..., description="Exact id of the recurring expense, from get_recurring_expenses."
    )
    description: str | None = Field(default=None, description="New description, if changing.")
    amount: float | None = Field(
        default=None, allow_inf_nan=False, description="New amount in INR, if changing."
    )
    category: str | None = Field(default=None, description="New category name, if changing.")
    frequency: str | None = Field(default=None, description=_FREQUENCY_DESC)
    generation_mode: str | None = Field(default=None, description=_MODE_DESC)
    end_date: str | None = Field(
        default=None, description="New last date, ISO YYYY-MM-DD, if changing."
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "recurring_expense_id": "5e2f3f3a-8b8a-4b1a-9a1a-6f6a1e2c9d10",
                "amount": 699,
            }
        }
    )


class ProposeCreateCategoryArgs(BaseModel):
    name: str = Field(..., description="Name of the new category, e.g. 'Gym'.")
    icon: str | None = Field(
        default=None, description="Optional single emoji for the category, e.g. '🏋️'."
    )

    model_config = ConfigDict(json_schema_extra={"example": {"name": "Gym", "icon": "🏋️"}})


class ProposeUpdateCategoryArgs(BaseModel):
    category_name: str = Field(
        ..., description="Exact current name of one of the user's OWN categories to edit."
    )
    new_name: str | None = Field(default=None, description="New name, if renaming.")
    icon: str | None = Field(default=None, description="New emoji icon, if changing it.")

    model_config = ConfigDict(
        json_schema_extra={"example": {"category_name": "Gym", "new_name": "Fitness"}}
    )
