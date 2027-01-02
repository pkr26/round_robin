"""Scripted council advisers behind the worker's adapter registry (IMPROVEMENT_PLAN 3.2; deliberation/simulator.py).

``ScriptedCouncilProvider(provider, seats=None, clerk=None, faults=None)`` has the members worker/tasks.py execute_step
requires of an adapter in its registry, ``model``, ``conservative_bound(request)`` and ``generate(request)``, and a
``provider`` name. It answers a ``CouncilRequest``, an opening for a seat's letter or minutes for the clerk, with the
scripted seat it holds for that slot, and refuses any other request with ProviderFailure ``unsupported_request``, proven
not sent. Its answer is a ProviderResult marked simulated, costing nothing and reporting no tokens, whose ``raw_text`` is
the seat's text and whose ``output`` is None: it neither validates nor salvages that text, and ``request.scope`` holds
the handles salvage checks the answer against. ``LABEL`` is the label the plan gives these advisers' outputs: simulated
advisers.

A ``faults`` entry makes each ``generate`` for its slot raise ProviderFailure with that code (``FAULTS``: whether it is
retryable and whether the request may have been sent). A slot with no seat fails with ``unscripted_seat``, as does a
seat that deliberation/simulator.py refuses for the request (SimulatorError), such as one whose script names a handle the
request's Frame or pack does not have. Any other ``Exception`` the seat raises fails with ``simulator_failure``, as does
any other ``Exception`` raised while the adapter answers a CouncilRequest, such as one from a request made with
``object.__new__``; a BaseException that is not an Exception, such as KeyboardInterrupt or SystemExit, propagates. The
failures ``unscripted_seat`` and ``simulator_failure`` are not retryable, proven not sent and cost Decimal 0.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType

from round_robin.deliberation.agenda import EvidencePack
from round_robin.deliberation.decide import Decision
from round_robin.deliberation.minutes import ClerkPacket
from round_robin.deliberation.packets import NEUTRAL, SeatCard, opening_packet
from round_robin.deliberation.salvage import Scope
from round_robin.deliberation.schemas import MINUTES, OPENING
from round_robin.deliberation.scripts import SEATS, SimulatorError, _number, _refusing, minutes_scope
from round_robin.deliberation.simulator import ScriptedSeat
from round_robin.domain.frame import Frame, storable

from .base import MAX_OUTPUT_TOKENS_CEILING, MAX_STAGE_TIMEOUT_SECONDS, PROVIDERS, REASONING_EFFORTS, ProviderFailure, ProviderResult

__all__ = ["CLERK", "FAULTS", "LABEL", "STAGES", "CouncilRequest", "ScriptedCouncilProvider"]

#: The council stages a request may be for, with the contract each answers.
STAGES = {"opening": OPENING, "minutes": MINUTES}
#: The role slot of the minutes.
CLERK = "clerk"
LABEL = "simulated advisers"
#: Each fault code, with whether it is retryable and whether its request may have been sent.
FAULTS = MappingProxyType({"timeout": (True, True), "rate_limit": (True, True), "transient": (True, True), "refusal": (False, True),
                           "provider_unavailable": (False, True), "before_send": (False, False)})


def _refused(code: str) -> ProviderFailure:
    return ProviderFailure(code, retryable=False, may_have_sent=False, cost_usd=Decimal("0"))


def _identity(value: object) -> bool:
    return type(value) is str and len(value) <= 200 and storable(value) and bool(value.strip())


# The pairs of a mapping as a dict, built only after each key is checked to be exactly a str, so that a key of another
# type is not hashed (CPython 3.12 overflows its C stack when it hashes a tuple nested 100,000 deep). A key that the
# pairs repeat is refused.
def _pairs(value: object) -> dict:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise SimulatorError("A scripted council adapter's seats and faults are mappings")
    pairs = list(value.items())
    if not all(type(key) is str for key, _ in pairs):
        raise SimulatorError("A scripted council adapter's seats and faults map text")
    found = dict(pairs)
    if len(found) != len(pairs):
        raise SimulatorError("A scripted council adapter's seats and faults name each slot once")
    return found


@dataclass(frozen=True)
class CouncilRequest:
    """One council call: an ``opening``, with no decision, for the seat ``role_slot`` (A to E), or the ``minutes`` of
    ``decision`` (a Decision with a storable rule version) for CLERK, on ``frame``, ``pack`` and ``card`` (a SeatCard,
    which only an opening reads), with its output cap (1 to MAX_OUTPUT_TOKENS_CEILING tokens), its timeout (an int or a
    float, more than 0 and at most MAX_STAGE_TIMEOUT_SECONDS) and its reasoning effort (None or one of
    REASONING_EFFORTS). Minutes may hold ``clerk_packet`` (deliberation/minutes.py ClerkPacket), what the clerk reads; the
    worker always gives it, and only tests send minutes without it. Its IDs are nonblank storable text (domain/frame.py
    storable) of at most 200 characters. A value that breaks these rules raises ProviderFailure ``invalid_request``;
    otherwise a request whose scope cannot be built, such as one whose pack does not fit its Frame or whose decision does
    not fit them, raises ``invalid_packet``; each is proven not sent."""

    run_id: str
    step_id: str
    stage: str
    role_slot: str
    frame: Frame
    pack: EvidencePack
    max_output_tokens: int
    timeout_seconds: float
    card: SeatCard = NEUTRAL
    decision: Decision | None = None
    reasoning_effort: str | None = None
    clerk_packet: ClerkPacket | None = None

    def __post_init__(self) -> None:
        try:
            valid = self._valid()
        except Exception:  # noqa: BLE001 - fail closed: a value whose check raises breaks the rule it is checked against
            valid = False
        if not valid:
            raise _refused("invalid_request")
        self.scope  # noqa: B018 - checks that the pack and the decision fit the Frame

    def _valid(self) -> bool:
        if not (_identity(self.run_id) and _identity(self.step_id) and type(self.stage) is str and self.stage in STAGES and type(self.role_slot) is str):
            return False
        slot = self.role_slot in SEATS if self.stage == "opening" else self.role_slot == CLERK
        decided = self.decision is None if self.stage == "opening" else type(self.decision) is Decision and storable(self.decision.rule_version)
        read = self.clerk_packet is None or self.stage == "minutes" and type(self.clerk_packet) is ClerkPacket
        return (slot and decided and read and isinstance(self.frame, Frame) and isinstance(self.pack, EvidencePack) and isinstance(self.card, SeatCard)
                and _number(self.max_output_tokens, (int,), 1, MAX_OUTPUT_TOKENS_CEILING)
                and _number(self.timeout_seconds, (int, float), 0, MAX_STAGE_TIMEOUT_SECONDS, above=True)
                and (self.reasoning_effort is None or type(self.reasoning_effort) is str and self.reasoning_effort in REASONING_EFFORTS))

    @property
    def contract(self) -> str:
        try:
            return STAGES[self.stage]
        except Exception:  # noqa: BLE001 - fail closed, for a request changed after its checks ran or made without them
            raise _refused("invalid_request") from None

    @property
    def scope(self) -> Scope:
        """The handles the answer may cite: the opening packet's scope (deliberation/packets.py), the clerk packet's, or, for
        minutes without one, deliberation/scripts.py minutes_scope."""
        try:
            if self.stage == "opening":
                return opening_packet(self.frame, self.pack, self.card).scope
            fitted = minutes_scope(self.frame, self.pack, self.decision)
            return fitted if self.clerk_packet is None else self.clerk_packet.scope
        except Exception:  # noqa: BLE001 - fail closed: a pack or a decision that does not fit, or a value whose check raises
            raise _refused("invalid_packet") from None

    def packet(self) -> dict:
        """What the request sends, as its attempt saves it: an opening's packet view (deliberation/packets.py
        Packet.view()) or the clerk packet's; for minutes without one, the stage, the contract and the decision's rule
        version, status and recommended option."""
        try:
            if self.stage == "opening":
                return opening_packet(self.frame, self.pack, self.card).view()
            if self.clerk_packet is not None:
                return self.clerk_packet.view()
            decision = self.decision
            return {"stage": self.stage, "contract": self.contract, "rule_version": decision.rule_version, "status": decision.status,
                    "recommended": decision.recommended}
        except Exception:  # noqa: BLE001 - fail closed, for a request changed after its checks ran or made without them
            raise _refused("invalid_packet") from None


class ScriptedCouncilProvider:
    """The scripted council adapter for ``provider`` (one of PROVIDERS): ``seats`` maps a letter to the ScriptedSeat with
    that letter, ``clerk`` is the ScriptedSeat that writes the minutes, and ``faults`` maps a slot (a letter or CLERK) to
    one of FAULTS. SimulatorError for an argument that breaks these rules."""

    @_refusing
    def __init__(self, provider: str, seats=None, clerk: ScriptedSeat | None = None, faults=None) -> None:
        seats, faults = _pairs(seats), _pairs(faults)
        if type(provider) is not str or provider not in PROVIDERS:
            raise SimulatorError(f"A scripted council adapter is for one of {', '.join(PROVIDERS)}")
        if not all(type(letter) is str and type(seat) is ScriptedSeat and seat.letter == letter for letter, seat in seats.items()):
            raise SimulatorError("A scripted council adapter maps each letter to the ScriptedSeat with that letter")
        if clerk is not None and type(clerk) is not ScriptedSeat:
            raise SimulatorError("A scripted council adapter's clerk is a ScriptedSeat")
        if not all(type(slot) is str and (slot in SEATS or slot == CLERK) and type(code) is str and code in FAULTS for slot, code in faults.items()):
            raise SimulatorError("A scripted council adapter's faults map a letter or the clerk to one of FAULTS")
        self.provider, self.model, self.label = provider, f"scripted-council-{provider}-v1", LABEL
        self.seats, self.clerk, self.faults = MappingProxyType(seats), clerk, MappingProxyType(faults)
        self.calls = 0

    @staticmethod
    def _request(request: object) -> CouncilRequest:
        if type(request) is not CouncilRequest:
            raise _refused("unsupported_request")
        return request

    def conservative_bound(self, request: CouncilRequest) -> Decimal:
        """Nothing is spent: Decimal 0."""
        self._request(request)
        return Decimal("0")

    def generate(self, request: CouncilRequest) -> ProviderResult:
        """The scripted seat's answer for the request's slot (see the module's docstring)."""
        request = self._request(request)
        try:
            self.calls += 1
            return self._answer(request)
        except ProviderFailure:
            raise
        except Exception:  # noqa: BLE001 - the adapter sends nothing, so any other failure while it answers is proven not sent
            raise _refused("simulator_failure") from None

    def _answer(self, request: CouncilRequest) -> ProviderResult:
        fault = self.faults.get(request.role_slot)
        if fault is not None:
            retryable, sent = FAULTS[fault]
            raise ProviderFailure(fault, retryable=retryable, may_have_sent=sent, cost_usd=Decimal("0"))
        seat = self.clerk if request.stage == "minutes" else self.seats.get(request.role_slot)
        if seat is None:
            raise _refused("unscripted_seat")
        try:
            text = (seat.opening(request.frame, request.pack, request.card) if request.stage == "opening"
                    else seat.minutes(request.frame, request.pack, request.decision, request.clerk_packet))
        except SimulatorError:
            raise _refused("unscripted_seat") from None
        except Exception:  # noqa: BLE001 - any other failure of its seat, a ProviderFailure among them, is proven not sent
            raise _refused("simulator_failure") from None
        return ProviderResult(None, Decimal("0"), {"input_tokens": 0, "output_tokens": 0}, True, self.provider, self.model, None, text)
