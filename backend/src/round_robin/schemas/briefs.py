from datetime import date
from typing import Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from .common import Contract, Currency, Id, Money, Percent, Quantity, Rate, ShortText


def deadline_requirement_description(deadline: date | str) -> str:
    """The explicit dated requirement preserved in resolved briefs."""
    return f"Complete by {deadline}; obtain a committed applicable supplier or project schedule."


def _absent(value) -> bool:
    """An optional quote term left unset stays out of saved and sent JSON, so a brief that uses none keeps its bytes."""
    return value is None


def _empty(values) -> bool:
    return not values


# The meaning of a quote line is defined in research/calculator.py (charge_months; calculation-readiness-7).
class CostComponent(Contract):
    """One quote line. The amount is the price of one unit and the quantity counts units; the unit says what one unit is:
    an item, or one month of service. A one-time line is charged once, in its start month. A recurring line is charged
    at the start of every billing period of its frequency (1, 3 or 12 months) from its start month, for its term in
    months or to the end of the horizon. Each charge of a recurring line in months pays for its whole billing period, so
    its quantity is that period's months, or 0; any other quantity is refused as ambiguous."""

    id: Id
    label: ShortText
    kind: Literal["upfront", "installation", "recurring", "maintenance", "tax_delivery", "discount", "other"]
    amount: Money | None
    currency: Currency
    quantity: Quantity = "1"
    frequency: Literal["once", "monthly", "quarterly", "annual"]
    status: Literal["included", "excluded", "not_applicable"] = "included"
    unknown_reason: ShortText | None = None
    source_ref: Id
    unit: Literal["item", "month"] = "item"
    #: The last day the supplier holds this line's price. From the next day an applicable line's amount counts as unknown
    #: (research/calculator.py).
    quote_valid_until: date | None = None
    #: How many months a recurring charge runs from its start month; unset, it runs to the end of the horizon.
    term_months: int | None = Field(default=None, ge=1, le=120, strict=True, exclude_if=_absent)
    #: The month of the horizon in which the line is first charged; unset, month 1, the valuation month.
    start_month: int | None = Field(default=None, ge=1, le=120, strict=True, exclude_if=_absent)
    #: The day the supplier issued or confirmed this line's price. A line without a valid-through date counts as current
    #: for a 30-day freshness window from it or, undated, from the day its run started (reports/readiness.py;
    #: prior-audit-recheck-a-1).
    quote_date: date | None = Field(default=None, exclude_if=_absent)

    @model_validator(mode="after")
    def explicit_unknown(self) -> Self:
        if self.status == "included" and self.amount is None and self.unknown_reason is None:
            raise ValueError("An unknown included component requires an explicit reason")
        if self.amount is not None and self.unknown_reason is not None:
            raise ValueError("A known amount cannot also be unknown")
        # A not-applicable line's dates are never read (reports/readiness.py), so they never block saving it.
        if self.status != "not_applicable" and self.quote_date is not None and self.quote_valid_until is not None and self.quote_date > self.quote_valid_until:
            raise ValueError("A quote cannot be valid only until a day before its own date")
        return self


class TaxRate(Contract):
    """A percentage tax that a quote charges on some of its own lines, as stated on a date in a source. It is charged with
    each line it applies to, on that line's amount in the brief's currency; a discount line among them lowers the taxed
    amount. A rate dated after the valuation date is refused."""

    id: Id
    label: ShortText
    percent: Percent
    applies_to: list[Id] = Field(min_length=1, max_length=30)
    rate_date: date
    source_ref: Id


class ExchangeRate(Contract):
    """What one unit of from_currency costs in to_currency, as stated on a date in a source. A quote line in another
    currency than the brief's counts only through such a rate of its option into the brief's currency. A rate dated after
    the valuation date is refused."""

    id: Id
    label: ShortText
    from_currency: Currency
    to_currency: Currency
    rate: Rate
    rate_date: date
    source_ref: Id

    @model_validator(mode="after")
    def two_currencies(self) -> Self:
        if self.from_currency == self.to_currency:
            raise ValueError("An exchange rate converts between two different currencies")
        return self


class Option(Contract):
    id: Id
    label: ShortText
    role: Literal["candidate", "status_quo"] = "candidate"
    provenance: Literal["user_supplied", "assumed", "fictional"]
    cost_components: list[CostComponent] = Field(default_factory=list, max_length=30)
    consequences: list[ShortText] = Field(default_factory=list, max_length=10)
    tax_rates: list[TaxRate] = Field(default_factory=list, max_length=10, exclude_if=_empty)
    exchange_rates: list[ExchangeRate] = Field(default_factory=list, max_length=10, exclude_if=_empty)

    @model_validator(mode="after")
    def rate_lines(self) -> Self:
        rates = [*self.tax_rates, *self.exchange_rates]
        if len({item.id for item in rates}) != len(rates):
            raise ValueError("Rate line IDs must be unique within an option")
        lines = {component.id for component in self.cost_components}
        for tax in self.tax_rates:
            if len(set(tax.applies_to)) != len(tax.applies_to) or not set(tax.applies_to) <= lines:
                raise ValueError("A tax rate applies to distinct cost lines of its own option")
        pairs = [(rate.from_currency, rate.to_currency) for rate in self.exchange_rates]
        if len(set(pairs)) != len(pairs):
            raise ValueError("An option has at most one exchange rate for each pair of currencies")
        return self


class Constraint(Contract):
    id: Id
    description: ShortText
    origin: Literal["user_supplied", "assumed", "fictional"]
    metric: Literal["total_cost", "lead_time_days", "manual"]
    operator: Literal["lte", "gte", "eq", "manual"]
    threshold: Money | None = None

    @model_validator(mode="after")
    def typed_threshold(self) -> Self:
        if self.metric != "manual" and (self.threshold is None or self.operator == "manual"):
            raise ValueError("A deterministic constraint needs a threshold and operator")
        return self


class Preference(Contract):
    id: Id
    description: ShortText
    rank: int = Field(ge=1, le=10, strict=True)
    origin: Literal["user_supplied", "assumed", "fictional"]


class PublicTerm(Contract):
    id: Id
    text: str = Field(min_length=1, max_length=120)

    @field_validator("text")
    @classmethod
    def approved_search_text(cls, value: str) -> str:
        if not value.strip() or any(ord(character) < 32 for character in value):
            raise ValueError("Public terms must be nonblank text without control characters")
        return value


def quote_facts(option: dict):
    """The entries of an option, in its saved JSON form, that cite a quote source, as (kind, entry) pairs: its cost lines,
    then its tax and exchange rate lines (calculation-readiness-7)."""
    for kind, key in (("component", "cost_components"), ("tax_rate", "tax_rates"), ("exchange_rate", "exchange_rates")):
        for entry in option.get(key, []):
            yield kind, entry


class DraftBrief(Contract):
    schema_version: Literal["1.0"] = "1.0"
    revision: int = Field(ge=1, strict=True)
    title: str = Field(min_length=1, max_length=200)
    question: str = Field(max_length=4000)
    background: str = Field(default="", max_length=12000)
    goal: str = Field(max_length=4000)
    currency: Currency
    budget: Money | None = None
    deadline: date | None = None
    timezone: str = Field(default="America/Phoenix", max_length=64)
    location: str = Field(default="", max_length=500)
    horizon_months: int | None = Field(default=None, ge=1, le=120, strict=True)
    options: list[Option] = Field(default_factory=list, max_length=5)
    hard_requirements: list[Constraint] = Field(default_factory=list, max_length=20)
    preferences: list[Preference] = Field(default_factory=list, max_length=10)
    user_facts: list[ShortText] = Field(default_factory=list, max_length=30)
    selected_attachment_ids: list[Id] = Field(default_factory=list, max_length=5)
    public_research_terms: list[PublicTerm] = Field(default_factory=list, max_length=8)
    #: The owner's discount rate in percent a year for the present-value sensitivity of a horizon over 24 months
    #: (research/calculator.py present_value). It is reported beside each complete nominal total and never replaces one.
    present_value_rate: Percent | None = Field(default=None, exclude_if=_absent)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Use an IANA timezone") from exc
        return value

    @model_validator(mode="after")
    def uniqueness_and_scope(self) -> Self:
        if len(set(self.selected_attachment_ids)) != len(self.selected_attachment_ids):
            raise ValueError("Selected attachment IDs must be unique")
        for items in (self.options, self.hard_requirements, self.preferences, self.public_research_terms):
            if len({item.id for item in items}) != len(items):
                raise ValueError("IDs within a collection must be unique")
        if sum(option.role == "candidate" for option in self.options) > 4:
            raise ValueError("At most four candidate options are supported")
        if sum(option.role == "status_quo" for option in self.options) > 1:
            raise ValueError("At most one additional status-quo baseline is supported")
        if len({item.rank for item in self.preferences}) != len(self.preferences):
            raise ValueError("Preference ranks must be unique")
        for option in self.options:
            if len({component.id for component in option.cost_components}) != len(option.cost_components):
                raise ValueError("Cost component IDs must be unique")
        return self
