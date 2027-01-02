"""What a call of one configured model can take (IMPROVEMENT_PLAN 4.2 and 6 A1.3; docs/adr/0032).

``CapacityModel.unfit(size, cap, effort)`` says whether a call of ``size`` bytes of text, with the output cap ``cap`` and the
reasoning effort ``effort``, fits the model. It fits when the model takes the effort and

    ceil(5/4 x ceil(size / bytes_per_token)) + min(cap, max_output_tokens) <= floor(9/10 x context_window)

in exact fractions: the estimated input with a margin of a quarter, and the cap as the adapter sends it, in nine tenths of the
window. ``bytes_per_token`` is a prior until rd-20 measures it. The vendors' own pages, read 2027-01-02, give about 3.5 English
characters a token on Claude models before 4.7 and about 30 percent more tokens from 4.7 on, so about 2.7 (Anthropic's glossary),
and about 4 (OpenAI's help article 4936856 and Gemini's token guide). With the margin the rule still holds at 2 bytes a token.

``configured(configuration, vendor)`` is the model that a run's configuration names for a vendor. Council preflight, the worker's
request builder and the vendor's adapter each read it there and ask deliberation/packets.py ``unfit``, so that they agree. The
money that a call reserves is another bound (providers/http.py ``conservative_bound``) and does not read it.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from math import ceil, floor

__all__ = ["EFFORTS", "SIMULATED", "CapacityError", "CapacityModel", "Unfit", "configured"]

#: The reasoning efforts an operator file may say that a model takes, lowest first (providers/base.py REASONING_EFFORTS).
EFFORTS = ("low", "medium", "high")
#: The margin on the estimated input, and the part of the window that a call may use.
MARGIN, USABLE = Fraction(5, 4), Fraction(9, 10)


class CapacityError(ValueError):
    """A capacity, or the part of a live configuration that states it, that is missing or of another form than it takes."""


@dataclass(frozen=True)
class Unfit:
    """The first limit that a call breaks: ``effort`` or ``context``, a model's, or ``characters`` or ``passages``, the evidence's
    (deliberation/agenda.py). ``found`` is what the call needs of it and ``most`` the most it may use; both are 0 for an effort."""

    limit: str
    found: int = 0
    most: int = 0


def _whole(value: object) -> bool:
    return type(value) is int and value > 0


@dataclass(frozen=True)
class CapacityModel:
    """A model's context window and the most output tokens it is billed for, in tokens, and the efforts it takes: None for each
    of EFFORTS, and () for none, when its requests carry none."""

    context_window: int
    max_output_tokens: int
    efforts: tuple[str, ...] | None = None
    bytes_per_token: Fraction = Fraction(5, 2)

    def __post_init__(self) -> None:
        if not _whole(self.context_window) or not _whole(self.max_output_tokens):
            raise CapacityError("A model's context window and output bound are whole numbers of tokens above 0")
        if self.efforts is not None and (type(self.efforts) is not tuple or not all(type(item) is str and item in EFFORTS for item in self.efforts)
                                         or len(set(self.efforts)) != len(self.efforts)):
            raise CapacityError(f"A model's efforts are a tuple of distinct words of {', '.join(EFFORTS)}, or None")
        if type(self.bytes_per_token) is not Fraction or self.bytes_per_token <= 0:
            raise CapacityError("A model's bytes per token are a Fraction above 0")

    def unfit(self, size: int, cap: int, effort: str | None) -> Unfit | None:
        """The first limit that the call breaks (see the module's docstring), or None when it fits. ``effort`` None asks for none."""
        if effort is not None and self.efforts and effort not in self.efforts:
            return Unfit("effort")
        found = ceil(MARGIN * ceil(size / self.bytes_per_token)) + min(cap, self.max_output_tokens)
        most = floor(USABLE * self.context_window)
        return Unfit("context", found, most) if found > most else None


#: The model of a run that is sent to no vendor: the largest that an operator file may state (schemas/provider_configuration.py).
SIMULATED = CapacityModel(2_000_000, 200_000)


def _entry(table: object, vendor: str) -> dict:
    found = table.get(vendor) if type(table) is dict else None
    return found if type(found) is dict else {}


def configured(configuration: dict, vendor: str) -> CapacityModel:
    """The model that ``configuration``, a run's, names for ``vendor``: the verified window and efforts of its capabilities and the
    billable output bound of its pricing. CapacityError when a funded live configuration lacks one or gives it in another form.
    Any other configuration is sent to no vendor (providers/http.py ``HTTPProvider._gate``) and gives SIMULATED."""
    if configuration.get("mode") != "live" or configuration.get("funded") is not True:
        return SIMULATED
    capability, pricing = (_entry(configuration.get(name), vendor) for name in ("capabilities", "pricing"))
    efforts = capability.get("reasoning_efforts")
    return CapacityModel(capability.get("context_window_tokens"), pricing.get("billable_output_bound_tokens"), tuple(efforts) if type(efforts) is list else efforts)
