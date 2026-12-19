"""The deterministic quote calculator, re-exported unchanged from research/calculator.py, with the quote-line types it
reads (schemas/briefs.py) and the calculation it returns (schemas/evidence.py).

These are the same objects, so the corrected rules hold here exactly: a quote line counts by its unit, its charge
schedule and its option's tax and exchange rate lines (calculation-readiness-7, docs/adr/0016), and cost_bounds gives an
incomplete quote's lowest possible total while nothing still open can lower it (calculation-readiness-4, docs/adr/0015),
which board-decision-v2's rule 1a compares with a budget (deliberation/eliminate.py).
"""

from round_robin.research.calculator import (LINE_AMOUNT_LIMIT, MAX_INTERMEDIATE, PERIOD_MONTHS, PRESENT_VALUE_MIN_HORIZON,
                                             STANDARD_COST_KINDS, AmbiguousQuoteTerms, CalculationError, CostBounds,
                                             CurrencyConversionRequired, OpenCost, Operand, Operation, break_even, charge_months,
                                             charged_units, cost_bounds, cost_direction, cost_interval, cost_schedule, evaluate,
                                             lifecycle_total, open_costs, present_value)
from round_robin.schemas.briefs import CostComponent, ExchangeRate, Option, TaxRate
from round_robin.schemas.evidence import Calculation, CalculationInput, PresentValue

__all__ = ["LINE_AMOUNT_LIMIT", "MAX_INTERMEDIATE", "PERIOD_MONTHS", "PRESENT_VALUE_MIN_HORIZON", "STANDARD_COST_KINDS",
           "AmbiguousQuoteTerms", "Calculation", "CalculationError", "CalculationInput", "CostBounds", "CostComponent",
           "CurrencyConversionRequired", "ExchangeRate", "OpenCost", "Operand", "Operation", "Option", "PresentValue", "TaxRate",
           "break_even", "charge_months", "charged_units", "cost_bounds", "cost_direction", "cost_interval", "cost_schedule",
           "evaluate", "lifecycle_total", "open_costs", "present_value"]
