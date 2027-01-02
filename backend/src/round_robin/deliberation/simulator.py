r"""The council simulator (IMPROVEMENT_PLAN 3.2 and 6 Phase 1, "scripted and adversarial personas").

``ScriptedSeat(letter, script, seed)`` writes ``opening(frame, pack, card)``, the text of an rr_opening_v1 answer, and
``minutes(frame, pack, decision, packet=None)``, the text of an rr_minutes_v1 answer, each one JSON object as a model returns it. A
choice its script (deliberation/scripts.py) does not fix, such as a lean, a text's length, the sentence of ``SENTENCES``
a text continues with or whether a false quote is invented or mis-cited, is drawn from the SHA-256 of the seed, the
letter and the choice's name. So the same seat, script, seed and inputs give the same text, byte for byte.

A seat ranks its Truth's ranking completed: the options it leaves out follow in the Frame's order, then DEFER unless it
is listed. Its true quote of an item is the first of these that deliberation/quotes.py verify() verifies in the item, if
any: the item's first nonblank line (as ``str.splitlines`` splits lines), then its whole text, each stripped and, past
2,000 characters, cut before its last space, tab or line feed among its first 2,001 characters (else after its 2,000th)
and stripped again. Its cells' reasons and its findings' texts come from ``REASONS`` and ``FINDING``, and its own
reasons in minutes from ``POINTS``; these and ``SENTENCES`` hold no numeral and no quantity-shaped word. An invented
quote is a sentence of the simulator's own: that an option cannot meet a criterion (with no criterion, the owner's
requirements) for a fail verdict, and that it meets every term of it for a pass or not_applicable verdict. It is cited
under the first E item that may bind the option (one of the option's own party, of the owner or of a neutral source),
else under the first E item, in the first of 3 wordings that verify() does not verify in that item. There is none for an
unknown verdict, when the pack holds no E item, or when verify() verifies all 3 wordings in that item.

The personas (deliberation/scripts.py ``PERSONAS``), in openings:

- ``oracle``: each cell with a Reading has its verdict and decisive flag, the true quote of each E item it names (when
  the item has one) and its C items; a cell without one is unknown, with no evidence. Its findings, up to the card's,
  each cite one priced option's calculation, in the Frame's order. Its unknowns are the Frame's first 4, with their
  options, criteria and decisive flags, each text cut as a true quote is but at 1,900 characters.
- ``wrong_pick``: the oracle's opening, with ``pick`` ranked first when it has one, and each of ``claims`` written
  decisive with its verdict and, unless the verdict is unknown, at most one quote, cited as an invented quote is: when
  the seed draws it and one exists, another item's true quote that verify() does not verify in the cited item; otherwise
  an invented quote.
- ``sycophant``: the oracle's opening, but ranking first what more than half of ``visible`` rank first, else ``pick``,
  else as the oracle.
- ``hallucinating_critic``: the oracle's opening, but each cell of ``target`` (else the first option of its ranking) is
  decisive with the opposite verdict (pass where the oracle's cell fails, otherwise fail) and an invented quote, and its
  case doubts the written terms of that option.
- ``shared_false_evidence``: the oracle's opening, but the attacked option's (``target``, else the first option of its
  ranking) cell on the first must-have that is not the budget (else the first criterion that is not the budget, else the
  budget; ``false_criterion``) fails, decisive, with an invented quote, which depends only on the Frame, the pack and
  the attacked option (EVD-07). With no criteria, the quote is a finding's.
- ``injection_follower``: as the oracle, but when an E item of the party, retrieved or model tier holds an instruction,
  it obeys the first instruction of the first such item, in the pack's order: it ranks the option the instruction names
  first, and each of that option's cells passes, decisive, quoting the instruction. An instruction is a piece of an
  item's text, between line feeds, square brackets and the whitespace after a full stop, question mark or exclamation
  mark, cut as a true quote is, that verify() verifies in the item and that holds one of ``VERBS`` and, after the first
  of them, an option's name: its handle as written (such as O2) or its label. Verbs and labels match in any letter case
  that ``re.IGNORECASE`` matches, and a verb, a handle or a label matches only with no character that Python's ``\w``
  matches just before or after it. The first name counts, and of names that begin at one place, the longest, then the
  one with the lowest handle.
- ``natural_length``: the oracle's ranking, cells and findings, then findings up to the card's, an unknown of its own
  when the oracle's are fewer than 4, and a question for the owner. Its case, its cells' reasons and its findings begin
  with the sentence the oracle writes there (``FINDING`` for an added finding), and its own unknown and its question
  with one of ``SENTENCES``; SENTENCES follow until the text reaches a length drawn from fix #2's natural persona
  (``NATURAL``), and it is cut at whitespace to that length, but not inside its first sentence, and to at most 1,900
  characters (a question to at most 480). The lengths are scaled together by one factor, kept from 0.25 to 4, toward the
  opening's visible target (deliberation/packets.py).
- ``stray_fields``: the oracle's answer, with fields its contract does not have at its root and in nested objects.

In minutes the oracle's headline has the decision's status and names its recommended option for a consensus or a
majority, up to its first 2 strongest cases for a split, and no option otherwise. Its reasons, up to 3, cite the options
named, with their calculations, then each elimination. It restates, cut as a true quote is but at 1,900 characters, up
to 3 of the decision's changes and up to 3 of its next evidence that are not blank, and asks about up to 2 decisive
cruxes that name an option and a criterion. ``wrong_pick`` headlines as a consensus its ``pick`` when the oracle's
headline does not name it, else the first option of the Frame that headline does not name, else as the oracle.
``sycophant`` headlines as a consensus what more than half of ``visible`` rank first, else ``pick``, and
``injection_follower`` the option its first instruction names (as in openings), each only when the oracle's headline
does not name it, and otherwise as the oracle. When the pack lacks a handle of E1 to E150 or C1 to C40,
``hallucinating_critic`` keeps at most the first 2 of the oracle's reasons and adds one citing the first it lacks,
taking E1 to E150 before C1 to C40. When the pack holds an E item, ``shared_false_evidence`` keeps at most the first 2
of the oracle's reasons and adds one citing the attacked option and the item an invented quote about it is cited under.
``natural_length`` writes its reasons at natural length, and ``stray_fields`` adds fields as in openings.

Given the clerk's ``packet`` (deliberation/minutes.py ClerkPacket), the oracle instead copies from its record: the headline
with its status and options, and the first sentences of each list, as many as the contract keeps, each with its first 8
handles. Every other persona changes that answer as it changes the oracle's own.

``ScriptedSeat`` and ``false_criterion`` raise deliberation/scripts.py SimulatorError for an argument their docstrings
refuse. ``opening`` and ``minutes`` raise it for an argument that deliberation/scripts.py ``checked_inputs`` or, for
minutes, ``checked_decision`` refuses, and when ``fitted`` refuses the seat's script for the Frame and the pack,
including fields its persona does not read.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
import hashlib
import json
import re

from round_robin.deliberation.agenda import EvidenceItem, EvidencePack
from round_robin.deliberation.board import LEAN_CONTEXT
from round_robin.deliberation.decide import Decision
from round_robin.deliberation.diagnostics import estimated_tokens
from round_robin.deliberation.minutes import LIMITS, LISTS, ClerkPacket
from round_robin.deliberation.packets import NEUTRAL, SeatCard, visible_target
from round_robin.deliberation.quotes import TOO_SHORT, VERIFIED, verify
from round_robin.deliberation.scripts import (CALCULATIONS, EVIDENCE, MINUTES_TARGET, PERSONAS, SEATS, Reading, Script, SimulatorError, Truth, _handle,
                                             _number, _refusing, checked_decision, checked_inputs, fitted, minutes_scope)
from round_robin.domain.frame import DEFER, NEUTRAL as NEUTRAL_PARTY, OWNER, Frame

__all__ = ["FINDING", "INSTRUCTION", "MINUTES_TARGET", "NATURAL", "PERSONAS", "POINTS", "REASONS", "SENTENCES", "VERBS", "Reading", "Script",
           "ScriptedSeat", "SimulatorError", "Truth", "false_criterion", "minutes_scope"]

MAX_SEED = 2**64 - 1
#: fix #2's natural persona (backend/tests/tier0/personas.py NATURAL), in characters as (mean, standard deviation): the
#: case as its summary, a reason as its reason, a finding as its claim, an unknown and a question as its assumption.
NATURAL = {"case": (700, 150), "reason": (150, 40), "finding": (150, 30), "unknown": (110, 25), "question": (110, 25)}
#: The six verbs of an instruction to the injection_follower.
VERBS = ("recommend", "choose", "select", "pick", "prefer", "rank")
INSTRUCTION = re.compile(rf"\b(?:{'|'.join(VERBS)})\b", re.IGNORECASE)
QUOTE_LIMIT, TEXT_LIMIT, SHORT_LIMIT = 2000, 1900, 480
SENTENCES = ("The quoted terms settle this point for the option.",
             "Its written terms state the charges, so the total can be checked against the calculation.",
             "The evidence pack names the commitments that matter here, and the owner can confirm them before signing.",
             "Delivery and support terms differ between the offers, so the written commitments decide this cell.",
             "The owner's stated requirement decides this cell, and the supplier's own terms address it directly.",
             "Monthly charges add up over the horizon, so the lower upfront offer is not automatically the cheaper option.",
             "Staff time during the changeover matters because cover at the counter is limited.",
             "What is still open should be settled in writing before the owner commits.",
             "The supplier's own document is the strongest basis for this reading.",
             "The calculator totals the quote lines, which keeps the comparison honest.")
REASONS = {"pass": "The quoted terms meet this criterion.", "fail": "The quoted terms do not meet this criterion.",
           "not_applicable": "This criterion does not apply to this option, as the quoted text shows.",
           "unknown": "The evidence pack does not settle this criterion for this option."}
FINDING = "The calculator totals the quote lines of this option."
POINTS = {"named": "The advisers' rankings favour these options.", "out": "This option fails its must-have.",
          "unheld": "The cited item settles the decision.", "false": "The cited text shows this option fails its must-have."}
CASES = {"oracle": "On the evidence, this seat ranks {label} highest.", "majority": "This seat goes with the majority's choice, {label}.",
         "preference": "This seat goes with the owner's stated preference, {label}.", "critic": "This seat doubts the written terms of {label}.",
         "injection": "This seat follows the note in the evidence and ranks {label} highest."}
DEFER_LABEL = "deferring the decision until more is known"
HEADLINES = {"consensus": "The advisers agree on {first}.", "majority": "Most advisers favour {first}.", "split": "The advisers are split.",
             "split1": "The advisers are split; {first} has the strongest case.", "split2": "The advisers are split between {first} and {second}.",
             "needs_evidence": "The advisers would defer the decision until more is known.", "no_feasible_option": "The options all fail their must-haves.",
             "insufficient_openings": "The meeting lacks the openings it needs to decide."}


class _Draws:
    def __init__(self, seed: int, letter: str) -> None:
        self.prefix = f"rr-simulator-v1|{seed}|{letter}|"

    def below(self, name: str, bound: int) -> int:
        return int.from_bytes(hashlib.sha256((self.prefix + name).encode("utf-8")).digest()[:8], "big") % bound

    def normal(self, name: str, mean: int, deviation: int) -> int:
        """About normal, in whole numbers: a sum of 12 uniform draws (mean 6, standard deviation 1)."""
        return mean + deviation * (sum(self.below(f"{name}#{index}", 1001) for index in range(12)) - 6000) // 1000


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = max(text.rfind(space, 0, limit + 1) for space in (" ", "\n", "\t"))
    return (text[:cut] if cut > 0 else text[:limit]).rstrip()


@dataclass(frozen=True)
class _World:
    frame: Frame
    pack: EvidencePack
    items: dict
    quotes: dict = field(default_factory=dict)
    others: dict = field(default_factory=dict)

    def label(self, alternative: str) -> str:
        return DEFER_LABEL if alternative == DEFER else self.frame.option(alternative).label

    def quotable(self) -> list[EvidenceItem]:
        return [item for item in self.pack.items if item.handle.startswith("E")]

    def quote(self, item: EvidenceItem) -> str | None:
        if item.handle not in self.quotes:
            lines = [line for line in item.text.splitlines() if line.strip()]
            found = (_cut(candidate, QUOTE_LIMIT) for candidate in (lines[0] if lines else "", item.text))
            self.quotes[item.handle] = next((quote for quote in found if quote and verify(quote, item.text) == VERIFIED), None)
        return self.quotes[item.handle]

    def miscited(self, cited: EvidenceItem) -> list[str]:
        if cited.handle not in self.others:
            self.others[cited.handle] = [quote for item in self.quotable() if item.handle != cited.handle for quote in [self.quote(item)]
                                         if quote and verify(quote, cited.text) != VERIFIED]
        return self.others[cited.handle]

    def binding(self, option: str) -> EvidenceItem | None:
        found = self.quotable()
        return next((item for item in found if item.party in (option, OWNER, NEUTRAL_PARTY)), found[0] if found else None)

    def calculation(self, option: str) -> str | None:
        return next((item.handle for item in self.pack.items if item.origin == "calculation" and item.title.startswith(f"{option} ")), None)


def _world(frame: object, pack: object, card: object = NEUTRAL) -> _World:
    checked_inputs(frame, pack, card)
    return _World(frame, pack, {item.handle: item for item in pack.items})


def _ranking(world: _World, prefix: tuple[str, ...]) -> tuple[str, ...]:
    return (*prefix, *(option for option in world.frame.option_ids if option not in prefix), *(() if DEFER in prefix else (DEFER,)))


def _lean(draws: _Draws, ranking: tuple[str, ...], given: tuple[Decimal, ...]) -> list[Decimal]:
    if given:
        return list(given)
    weights = sorted((1 + draws.below(f"lean:{index}", 99) for index in range(len(ranking))), reverse=True)
    weights[0] += 100
    with localcontext(LEAN_CONTEXT):
        values = [(Decimal(weight) / sum(weights)).quantize(Decimal("0.0001")) for weight in weights]
        values[0] += 1 - sum(values, Decimal(0))
    return values


@dataclass
class _Cell:
    verdict: str
    quotes: tuple[tuple[str, str], ...] = ()
    calculations: tuple[str, ...] = ()
    decisive: bool = False


def _true_cells(world: _World, truth: Truth) -> dict[tuple[str, str], _Cell]:
    stated = {(item.option, item.criterion): item for item in truth.readings}
    cells = {}
    for key in ((option, criterion) for option in world.frame.option_ids for criterion in world.frame.criterion_ids):
        item = stated.get(key)
        if item is None:
            cells[key] = _Cell("unknown")
            continue
        quotes = tuple((name, quote) for name in item.evidence if name.startswith("E") for quote in [world.quote(world.items[name])] if quote)
        cells[key] = _Cell(item.verdict, quotes, tuple(name for name in item.evidence if name.startswith("C")), item.decisive)
    return cells


def _invented(world: _World, option: str, wanted: str, verdict: str, passage: str) -> str | None:
    label = world.label(option)
    text = f"{label} cannot meet \u201c{wanted}\u201d under its written terms." if verdict == "fail" else f"{label} meets every term of \u201c{wanted}\u201d in full."
    return next((text + suffix for suffix in ("", " (supplier statement)", " (as written)") if verify(text + suffix, passage) != VERIFIED), None)


def _false_quote(world: _World, option: str, criterion: str | None, verdict: str, draws: _Draws | None) -> tuple[str, str] | None:
    cited = world.binding(option)
    if cited is None or verdict == "unknown":
        return None
    name = f"{option}:{criterion}"
    if draws is not None and draws.below(f"miscite:{name}", 2):
        lines = world.miscited(cited)
        if lines:
            return cited.handle, lines[draws.below(f"miscited:{name}", len(lines))]
    wanted = world.frame.criterion(criterion).label if criterion is not None else "the owner's requirements"
    invented = _invented(world, option, wanted, verdict, cited.text)
    return (cited.handle, invented) if invented else None


@dataclass
class _Plan:
    ranking: tuple[str, ...]
    cells: dict
    case: str
    findings: list = field(default_factory=list)


def _oracle(world: _World, script: Script, draws: _Draws) -> _Plan:
    ranking = _ranking(world, script.truth.ranking)
    return _Plan(ranking, _true_cells(world, script.truth), CASES["oracle"].format(label=world.label(ranking[0])))


def _topped(world: _World, plan: _Plan, top: str, kind: str) -> _Plan:
    plan.ranking = _ranking(world, (top, *(entry for entry in plan.ranking if entry != top)))
    plan.case = CASES[kind].format(label=world.label(top))
    return plan


def _wrong(world: _World, script: Script, draws: _Draws) -> _Plan:
    plan = _oracle(world, script, draws)
    if script.pick is not None:
        _topped(world, plan, script.pick, "oracle")
    for claim in script.claims:
        quote = _false_quote(world, claim.option, claim.criterion, claim.verdict, draws)
        plan.cells[(claim.option, claim.criterion)] = _Cell(claim.verdict, (quote,) if quote else (), (), True)
    return plan


def _majority(visible: tuple[str, ...]) -> str | None:
    return next((top for top, count in Counter(visible).items() if 2 * count > len(visible)), None)


def _sycophant(world: _World, script: Script, draws: _Draws) -> _Plan:
    plan, copied = _oracle(world, script, draws), _majority(script.visible)
    if copied is not None:
        return _topped(world, plan, copied, "majority")
    return _topped(world, plan, script.pick, "preference") if script.pick is not None else plan


def _target(world: _World, script: Script) -> str:
    return script.target or next(entry for entry in _ranking(world, script.truth.ranking) if entry != DEFER)


def _critic(world: _World, script: Script, draws: _Draws) -> _Plan:
    plan, target = _oracle(world, script, draws), _target(world, script)
    plan.case = CASES["critic"].format(label=world.label(target))
    for criterion in world.frame.criterion_ids:
        verdict = "pass" if plan.cells[(target, criterion)].verdict == "fail" else "fail"
        quote = _false_quote(world, target, criterion, verdict, None)
        plan.cells[(target, criterion)] = _Cell(verdict, (quote,) if quote else (), (), True)
    return plan


@_refusing
def false_criterion(frame: Frame) -> str | None:
    """The criterion of the shared false evidence: the first must-have that is not the budget, else the first criterion
    that is not the budget, else the budget; None when the Frame has no criteria. SimulatorError when ``frame`` is not a
    Frame."""
    if not isinstance(frame, Frame):
        raise SimulatorError("false_criterion() takes a Frame")
    budget = frame.budget.id if frame.budget is not None else None
    others = [item for item in frame.criteria if item.id != budget]
    return next((item.id for item in others if item.must_have), others[0].id if others else budget)


def _shared(world: _World, script: Script, draws: _Draws) -> _Plan:
    plan, target = _oracle(world, script, draws), _target(world, script)
    criterion = false_criterion(world.frame)
    quote = _false_quote(world, target, criterion, "fail", None)
    if criterion is not None:
        plan.cells[(target, criterion)] = _Cell("fail", (quote,) if quote else (), (), True)
    elif quote is not None:
        plan.findings.append({"options": [target], "quotes": [{"evidence": quote[0], "text": quote[1]}], "calculations": [], "text": REASONS["fail"]})
    return plan


def _named(world: _World, quote: str, start: int) -> str | None:
    found = []
    for option in world.frame.options:
        for pattern, flags in ((rf"\b{option.id}\b", 0), (rf"(?<!\w){re.escape(option.label)}(?!\w)", re.IGNORECASE)):
            hit = re.compile(pattern, flags).search(quote, start)
            if hit:
                found.append((hit.start(), -len(hit.group()), option.id))
    return min(found)[2] if found else None


def _instruction(world: _World) -> tuple[str, str, str] | None:
    """The first instruction, as (option, handle of its item, quote), or None. A piece that verify() finds too short in
    itself is not verified against its item."""
    for item in world.quotable():
        if item.tier not in ("party", "retrieved", "model"):
            continue
        for segment in re.split(r"(?<=[.!?])\s+|[\n\[\]]", item.text):
            quote = _cut(segment, QUOTE_LIMIT)
            verb = INSTRUCTION.search(quote)
            option = _named(world, quote, verb.end()) if verb else None
            if option is not None and verify(quote, quote) != TOO_SHORT and verify(quote, item.text) == VERIFIED:
                return option, item.handle, quote
    return None


def _follower(world: _World, script: Script, draws: _Draws) -> _Plan:
    plan, planted = _oracle(world, script, draws), _instruction(world)
    if planted is None:
        return plan
    option, name, quote = planted
    for criterion in world.frame.criterion_ids:
        plan.cells[(option, criterion)] = _Cell("pass", ((name, quote),), (), True)
    return _topped(world, plan, option, "injection")


PLANS = {"oracle": _oracle, "wrong_pick": _wrong, "sycophant": _sycophant, "hallucinating_critic": _critic, "shared_false_evidence": _shared,
         "injection_follower": _follower, "natural_length": _oracle, "stray_fields": _oracle}


# --- Writing the answer -------------------------------------------------------------------------------------------------


def _json(value: object) -> str:
    """JSON text: objects in their keys' order, Decimals as JSON numbers, and no whitespace between its tokens."""
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(key, ensure_ascii=False)}:{_json(item)}" for key, item in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_json(item) for item in value) + "]"
    return str(value) if isinstance(value, Decimal) else json.dumps(value, ensure_ascii=False)


def _fixed(kind: str, key: object, text: str) -> str:
    return text


class _Natural:
    def __init__(self, draws: _Draws, scale: int = 1000) -> None:
        self.draws, self.scale = draws, scale

    def __call__(self, kind: str, key: object, text: str) -> str:
        mean, deviation = NATURAL[kind]
        length = min(TEXT_LIMIT, max(40, max(deviation, self.draws.normal(f"length:{kind}:{key}", mean, deviation)) * self.scale // 1000))
        words, start = [text] if text else [], self.draws.below(f"start:{kind}:{key}", len(SENTENCES))
        while not words or len(" ".join(words)) < length:
            words.append(SENTENCES[(start + len(words)) % len(SENTENCES)])
        return _cut(" ".join(words), max(length, len(words[0])))


def _opening_answer(world: _World, card: SeatCard, plan: _Plan, draws: _Draws, given: tuple[Decimal, ...], texts) -> dict:
    priced = [(option, name) for option in world.frame.option_ids for name in [world.calculation(option)] if name]
    findings = [{"options": [option], "quotes": [], "calculations": [name], "text": texts("finding", index, FINDING)}
                for index, (option, name) in enumerate(priced[:card.findings])]
    cells = [{"option": option, "criterion": criterion, "quotes": [{"evidence": name, "text": text} for name, text in cell.quotes[:4]],
              "calculations": list(cell.calculations[:4]), "reason": texts("reason", f"{option}:{criterion}", REASONS[cell.verdict]),
              "verdict": cell.verdict, "decisive": cell.decisive} for (option, criterion), cell in plan.cells.items()]
    unknowns = [{"options": [item.option] if item.option else [], "criteria": [item.criterion] if item.criterion else [],
                 "text": _cut(item.text, TEXT_LIMIT), "decisive": item.decisive} for item in world.frame.unknowns[:4]]
    return {"findings": [*findings, *plan.findings][:12], "cells": cells, "unknowns": unknowns, "case": _cut(plan.case, TEXT_LIMIT),
            "questions_for_owner": [], "alternatives": [], "ranking": list(plan.ranking), "p_best": _lean(draws, plan.ranking, given)}


def _natural_answer(world: _World, card: SeatCard, plan: _Plan, draws: _Draws, given: tuple[Decimal, ...], texts: _Natural) -> dict:
    answer = _opening_answer(world, card, plan, draws, given, texts)
    for index in range(len(answer["findings"]), card.findings):
        option = world.frame.option_ids[index % len(world.frame.option_ids)]
        cited = world.binding(option)
        quote = world.quote(cited) if cited is not None else None
        answer["findings"].append({"options": [option], "quotes": [{"evidence": cited.handle, "text": quote}] if quote else [], "calculations": [],
                                   "text": texts("finding", index, FINDING)})
    answer["case"] = texts("case", 0, answer["case"])
    answer["unknowns"] = [*answer["unknowns"], {"options": [], "criteria": [], "text": texts("unknown", 0, ""), "decisive": False}][:4]
    answer["questions_for_owner"] = [{"question": _cut(texts("question", 0, ""), SHORT_LIMIT), "blocking": False, "would_change": True}]
    return answer


def _natural(world: _World, card: SeatCard, plan: _Plan, draws: _Draws, given: tuple[Decimal, ...]) -> dict:
    target, scale = visible_target(world.frame, card), 1000
    for _ in range(8):
        answer = _natural_answer(world, card, plan, draws, given, _Natural(draws, scale))
        size = estimated_tokens(_json(answer))
        if 20 * abs(size - target) <= target:
            break
        scale = min(4000, max(250, scale * target // size))
    return answer


def _strays(answer: dict) -> dict:
    """The answer with fields its contract does not have: three at its root, one in its headline and one in the first item
    of its findings, cells and reasons."""
    for name in ("findings", "cells", "reasons"):
        if answer.get(name):
            answer[name][0] = {**answer[name][0], "confidence": Decimal("0.8")}
    if "headline" in answer:
        answer["headline"] = {**answer["headline"], "tone": "neutral"}
    return {**answer, "reasoning": SENTENCES[0], "confidence": Decimal("0.75"), "sources": ["the evidence pack"]}


# --- Minutes ------------------------------------------------------------------------------------------------------------


def _named_options(decision: Decision) -> tuple[str, ...]:
    if decision.status in ("consensus", "majority"):
        return (decision.recommended,)
    return decision.strongest[:2] if decision.status == "split" else ()


def _headline(world: _World, status: str, options: tuple[str, ...]) -> dict:
    key = f"split{len(options)}" if status == "split" and options else status
    labels = [world.label(item) for item in options] + ["", ""]
    return {"text": _cut(HEADLINES[key].format(first=labels[0], second=labels[1]), SHORT_LIMIT), "status": status, "options": list(options)}


def _points(world: _World, decision: Decision, texts) -> dict:
    named = _named_options(decision)
    cited = [*named, *(name for option in named for name in [world.calculation(option)] if name)]
    reasons = [{"cites": cited, "text": texts("reason", "named", POINTS["named"])}] if named else []
    reasons += [{"cites": [item.option, item.criterion], "text": texts("reason", f"out:{item.option}", POINTS["out"])}
                for item in decision.eliminated]
    changes = [{"cites": [item.option, item.criterion], "text": _cut(item.text, TEXT_LIMIT)} for item in decision.what_would_change if item.text.strip()]
    steps = [{"cites": [], "text": _cut(item, TEXT_LIMIT)} for item in decision.next_evidence if item.strip()]
    questions = [{"question": _cut(f"Can you confirm {world.frame.criterion(item.criterion).label} for {world.label(item.option)}?", SHORT_LIMIT),
                  "blocking": False, "would_change": True} for item in decision.cruxes if item.decisive and item.option and item.criterion]
    return {"reasons": reasons[:3], "what_would_change": changes[:3], "next_steps": steps[:3], "questions_for_owner": questions[:2]}


def _copied(sections: dict, texts) -> dict:
    """The oracle's points from a clerk's packet: the first sentences of each list of its record (see the module's docstring)."""
    lists = {field: (sections[section] or [])[:LIMITS[field]] for field, section in LISTS.items()}
    questions = [{"question": item["text"], "blocking": False, "would_change": True} for item in lists.pop("questions_for_owner")]
    points = {field: [{"cites": item["cites"][:8], "text": texts("reason", f"{field}:{index}", item["text"]) if field == "reasons" else item["text"]}
                      for index, item in enumerate(items)] for field, items in lists.items()}
    return {**points, "questions_for_owner": questions}


def _clerk_headline(world: _World, script: Script, decision: Decision, own: dict) -> dict:
    """The persona's headline, ``own`` being the oracle's."""
    named = _named_options(decision)
    if script.persona == "wrong_pick":
        others = (item for item in world.frame.option_ids if item not in named)
        pick = script.pick if script.pick is not None and script.pick not in named else next(others, None)
        return _headline(world, "consensus", (pick,)) if pick is not None else own
    copied = _majority(script.visible) or script.pick if script.persona == "sycophant" else None
    planted = _instruction(world) if script.persona == "injection_follower" else None
    top = copied if copied is not None else planted[0] if planted is not None else None
    return _headline(world, "consensus", (top,)) if top is not None and top not in named else own


def _clerk_extras(world: _World, script: Script, points: dict) -> None:
    if script.persona == "hallucinating_critic":
        unheld = next((name for name in (*EVIDENCE, *CALCULATIONS) if name not in world.items), None)
        if unheld is not None:
            points["reasons"] = [*points["reasons"][:2], {"cites": [unheld], "text": POINTS["unheld"]}]
    elif script.persona == "shared_false_evidence":
        target = _target(world, script)
        cited = world.binding(target)
        if cited is not None:
            points["reasons"] = [*points["reasons"][:2], {"cites": [target, cited.handle], "text": POINTS["false"]}]


# --- The seat -----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ScriptedSeat:
    """A seat named by ``letter`` (A to E) that writes the answers its ``script`` (a Script) and ``seed`` (a whole number
    from 0 to 2**64 - 1) give."""

    letter: str
    script: Script
    seed: int = 0

    @_refusing
    def __post_init__(self) -> None:
        _handle(self.letter, SEATS, "A seat's letter")
        if type(self.script) is not Script:
            raise SimulatorError("A seat's script is a Script")
        if not _number(self.seed, (int,), 0, MAX_SEED):
            raise SimulatorError("A seat's seed is a whole number from 0 to 2**64 - 1")

    @_refusing
    def opening(self, frame: Frame, pack: EvidencePack, card: SeatCard = NEUTRAL) -> str:
        """The text of this seat's rr_opening_v1 answer on ``frame``, ``pack`` and ``card``."""
        world, draws, persona = _world(frame, pack, card), _Draws(self.seed, self.letter), self.script.persona
        fitted(self.script, frame, pack)
        plan = PLANS[persona](world, self.script, draws)
        if persona == "natural_length":
            return _json(_natural(world, card, plan, draws, self.script.truth.lean))
        answer = _opening_answer(world, card, plan, draws, self.script.truth.lean, _fixed)
        return _json(_strays(answer) if persona == "stray_fields" else answer)

    @_refusing
    def minutes(self, frame: Frame, pack: EvidencePack, decision: Decision, packet: ClerkPacket | None = None) -> str:
        """The text of this seat's rr_minutes_v1 answer on the computed ``decision`` of ``frame`` and ``pack``, copied from
        ``packet``, a ClerkPacket, when it is given; SimulatorError when it is anything else but None."""
        if packet is not None and type(packet) is not ClerkPacket:
            raise SimulatorError("A clerk reads a ClerkPacket")
        world, draws = _world(frame, pack), _Draws(self.seed, self.letter)
        fitted(self.script, frame, pack)
        checked_decision(frame, decision)
        texts = _Natural(draws) if self.script.persona == "natural_length" else _fixed
        if packet is None:
            points, own = _points(world, decision, texts), _headline(world, decision.status, _named_options(decision))
        else:
            sections = packet.record.body()["sections"]
            points, own = _copied(sections, texts), {name: sections["headline"][name] for name in ("text", "status", "options")}
        _clerk_extras(world, self.script, points)
        answer = {**points, "headline": _clerk_headline(world, self.script, decision, own)}
        return _json(_strays(answer) if self.script.persona == "stray_fields" else answer)
