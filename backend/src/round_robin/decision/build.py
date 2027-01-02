"""The sections of a decision record (decision/record.py; IMPROVEMENT_PLAN 2.11 and 2.12; docs/adr/0030).

``build_record`` takes the Frame and plain JSON, because this package never imports the deliberation layer: the Decision and
the Board with each field as JSON, the meeting's quotes, each with whether its item may support a reading on its option
(``binds``), and the evidence pack's items. It builds each section with one small function. A section whose function raises
is null and its name goes into ``degraded``; the decision itself is never built here, so it cannot degrade. Lists follow the
decision's order, the Frame's or the seats' letters, never a row's ID, so the same Board gives the same sections.

- ``headline``: the computed headline, its status, the options it names (the pick; for a split the two strongest cases;
  otherwise none), the readiness and the first condition, if any;
- ``positions``: each seat's letter, lens and ranking, its first choice and beside it the alternative its vote counted for,
  whether it voted, and its statement, whole;
- ``lean``: the lowest and highest lean the voting seats gave each alternative;
- ``minority``, ``eliminated``, ``conditions`` and ``cruxes``: the decision's, each dissenter's statement whole and each crux
  with what would settle it;
- ``set_aside``: each reading that does not count: who claimed what, in which words and with which quotes, and why it does not
  count;
- ``attestations``: each verdict of the owner that stands, in the Frame's order, with its statement and valid-through date; the
  readings it went ``against``, each told as in ``set_aside``; and the unknowns it ``answers``, one that names no option together
  with the verdicts on the other options, which the next actions no longer ask (decision/readiness.py ``answered``);
- ``reasons``, ``what_would_change``, ``next_actions`` and ``questions``: the sentences a clerk may choose from, each with the
  handles it rests on;
- ``sources``: the title, origin and party of each item those sentences cite.

Two rules hold for each sentence. Code writes it: words that are neither the code's nor the owner's stand in quotation marks
after the handle or the seat they come from, where each double quotation mark of their own is written as a single one, so
that they cannot close them. And it speaks of votes, not of first places: when a seat's first choice is eliminated, its vote
counts for another option (deliberation/vote.py). In a crux "met" covers both a pass and a criterion that does not apply; the
sentence on a criterion that the seats' agreement settled names both where both were read.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import cached_property
import json

from round_robin.decision.readiness import _excerpt, answered
from round_robin.decision.record import RECORD_SCHEMA, DecisionRecord, InvalidRecord
from round_robin.domain.frame import DEFER, Frame

__all__ = ["MAX_QUESTION", "MAX_SENTENCE", "SECTIONS", "STATUS_WORDS", "build_record"]

STATUS_WORDS = {"consensus": "Consensus", "majority": "Majority", "split": "Split", "needs_evidence": "Needs evidence",
                "no_feasible_option": "No option meets the must-haves", "insufficient_openings": "Too few advisers' openings"}
#: The longest sentence, and the longest question and headline: the limits of the minutes' contract
#: (deliberation/schemas.py), past which salvage would trim a copy, so that it would no longer be one.
MAX_SENTENCE, MAX_QUESTION = 2000, 500
#: The longest passage a sentence shows, and the longest title of a source.
MAX_PASSAGE = 200
#: Each double quotation mark among deliberation/quotes.py QUOTATION_MARKS, with the single one a quoted text writes for it.
SINGLE_MARKS = str.maketrans(dict.fromkeys('"\u00ab\u00bb\u201c\u201d\u201e\u201f\u2e42\u300c\u300d\u300e\u300f\u301d\u301e\u301f\ufe41\ufe42\ufe43'
                                           "\ufe44\uff02\uff62\uff63", "'"))
#: The kinds of a crux on one option and criterion that is still open (deliberation/decide.py CELL_KINDS).
OPEN_KINDS = ("contested", "single", "unknown")
#: How a settled cell's value reads after the criterion, before the option.
READ_AS = {"pass": "met by", "fail": "failed by", "not_applicable": "not applying to"}


def _line(text: str) -> str:
    return " ".join(text.split())


def _say(text: str, cites: list, limit: int = MAX_SENTENCE) -> dict:
    """A sentence on one line, cut at ``limit``, with the handles it rests on, each once."""
    return {"text": _excerpt(_line(text), limit), "cites": list(dict.fromkeys(handle for handle in cites if handle is not None))}


def _quoted(text: str, limit: int) -> str:
    """Another's words in quotation marks, cut at ``limit`` characters (see the module's docstring)."""
    return f"“{_excerpt(_line(text.translate(SINGLE_MARKS)), limit)}”"


def _and(names: list[str]) -> str:
    return f"{', '.join(names[:-1])} and {names[-1]}" if len(names) > 1 else names[0]


def _seats(letters: list[str]) -> str:
    return f"seat{'s' if len(letters) > 1 else ''} {_and(sorted(letters))}"


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


@dataclass(frozen=True)
class _Case:
    """A decided meeting: its Frame, its decision, Board, quotes and evidence items as JSON, and the sections built so far."""

    frame: Frame
    decision: Mapping
    board: Mapping
    quotes: list
    items: list
    sections: dict

    @cached_property
    def matrix(self) -> dict:
        return {(cell["option"], cell["criterion"]): cell for cell in self.decision["matrix"]}

    @cached_property
    def readings(self) -> dict:
        return {(cell["seat"], cell["option"], cell["criterion"]): cell for cell in self.board["cells"]}

    @cached_property
    def named(self) -> list[str]:
        """The alternatives the headline names."""
        chosen = self.decision["recommended"]
        return [chosen] if chosen is not None else list(self.decision["strongest"])

    @cached_property
    def given(self) -> dict:
        """Each standing verdict of the owner, by the cell it decides."""
        return {(item["option"], item["criterion"]): item for item in self.board["attestations"]}

    def name(self, option: str) -> str:
        return _excerpt(self.frame.option(option).label)

    def criterion(self, criterion: str) -> str:
        return f"“{_excerpt(self.frame.criterion(criterion).label)}”"

    def quoted(self, seat: str, option: str, criterion: str) -> list[dict]:
        """The quotes one seat gave for one cell, in the order it gave them."""
        return [quote for quote in self.quotes if (quote["seat"], quote["option"], quote["criterion"]) == (seat, option, criterion)]

    def calculation(self, option: str) -> str | None:
        """The handle of a priced option's calculation: the pack holds one for each, in the Frame's order
        (deliberation/agenda.py build_pack)."""
        priced = [item.id for item in self.frame.options if item.priced]
        handles = [item["handle"] for item in self.items if item["origin"] == "calculation"]
        return dict(zip(priced, handles)).get(option)

    def shown(self, cell: Mapping) -> tuple[str | None, str]:
        """What settled a cell by the seats' readings, as its item's handle and a sentence that quotes it: for the first seat
        of the side that settled it, by letter, that gave one, its first verified quote from an item that may support a reading
        on the option, which is the rule by which the reading counted (orchestration/council.py), or the calculation its
        reading rests on. (None, "") when no such seat gave one."""
        option, criterion = cell["option"], cell["criterion"]
        for seat in sorted(cell["failed_by"] if cell["value"] == "fail" else cell["met_by"]):
            reading = self.readings[(seat, option, criterion)]
            found = [(quote["handle"], quote["text"]) for quote in self.quoted(seat, option, criterion) if quote["outcome"] == "verified" and quote["binds"]]
            if reading["evidence"] == "calculation":
                own = self.calculation(option)
                found = sorted(((item["handle"], item["text"]) for item in self.items if item["handle"] in reading["handles"]), key=lambda pair: pair[0] != own)
            if found:
                return found[0][0], f" {found[0][0]} states: {_quoted(found[0][1], MAX_PASSAGE)}"
        return None, ""


# --- what the decision and the Board hold ----------------------------------------------------------------------------------


def _headline(case: _Case) -> dict:
    decision = case.decision
    words, chosen = STATUS_WORDS[decision["status"]], decision["recommended"]
    text = words if chosen is None else f"{words} {decision['agreement']} for {chosen}: {case.frame.option(chosen).label}"
    return {"text": _excerpt(_line(text), MAX_QUESTION), "status": decision["status"], "options": case.named, "readiness": decision["readiness"],
            "because": next(iter(decision["conditions"]), None)}


def _positions(case: _Case) -> list[dict]:
    votes, found = dict(case.decision["tops"]), []
    for seat in sorted(case.board["seats"], key=lambda seat: seat["letter"]):
        letter, position = seat["letter"], seat["position"] or {"ranking": [], "statement": None}
        found.append({"seat": letter, "lens": seat["lens"], "ranking": position["ranking"], "first_choice": next(iter(position["ranking"]), None),
                      "vote": votes.get(letter), "voted": letter in votes, "statement": position["statement"]})
    return found


def _lean(case: _Case) -> list[dict]:
    return [{"alternative": alternative, "label": "Defer until more is known" if alternative == DEFER else case.name(alternative), "lowest": lowest,
             "highest": highest} for alternative, lowest, highest in case.decision["lean"]]


def _claim(case: _Case, seat: str, option: str, criterion: str) -> dict:
    """One seat's reading of one cell: what it claimed, in which words and with which quotes."""
    reading = case.readings[(seat, option, criterion)]
    quotes = [{"handle": quote["handle"], "text": quote["text"], "outcome": quote["outcome"]} for quote in case.quoted(seat, option, criterion)]
    return {"seat": seat, "option": option, "criterion": criterion, "claim": reading["verdict"], "words": reading["reason"], "quotes": quotes}


def _set_aside(case: _Case) -> list[dict]:
    return [{**_claim(case, seat, option, criterion), "why": why} for seat, option, criterion, why in case.decision["set_aside"]]


def _attestations(case: _Case) -> list[dict]:
    """Each verdict of the owner (see the module's docstring). A counted reading is against it when one of the two is a fail and
    the other is not; an unknown's seat is None for one that the owner listed."""
    unknowns = [*((None, item.text, item.option, item.criterion) for item in case.frame.unknowns),
                *((item["raised_by"], item["text"], item["option"], item["criterion"]) for item in case.board["unknowns"])]
    found, closed = [], [item for item in unknowns if answered(case.given, case.frame, *item[2:])]
    for cell in (key for key in case.matrix if key in case.given):
        item, readings = case.given[cell], case.matrix[cell]
        seats = readings["met_by"] if item["verdict"] == "fail" else readings["failed_by"]
        found.append({"option": cell[0], "criterion": cell[1], "verdict": item["verdict"], "statement": item["statement"], "valid_until": item["valid_until"],
                      "against": [_claim(case, seat, *cell) for seat in seats],
                      "answers": [{"seat": seat, "text": text} for seat, text, *about in closed if tuple(about) in (cell, (None, cell[1]))]})
    return found


# --- the sentences a clerk may choose from ------------------------------------------------------------------------------------


def _vote(case: _Case) -> dict:
    """The vote: how many votes each alternative has and whose, most first. When too few seats voted or no option is left,
    the decision's own sentence on why there is no choice."""
    decision = case.decision
    if decision["status"] in ("insufficient_openings", "no_feasible_option"):
        shown = [handle for letter, top in decision["tops"] for handle in (top, letter)]
        return _say(decision["reasons"][0], shown if decision["status"] == "insufficient_openings" else [*case.frame.option_ids])
    parts, cites = [], []
    for alternative, count in sorted(decision["tally"], key=lambda item: -item[1]):
        voters = [letter for letter, top in decision["tops"] if top == alternative]
        parts.append(f"{count} {'to defer until more is known' if alternative == DEFER else f'for {case.name(alternative)}'} ({_seats(voters)})")
        cites += [alternative, *voters]
    text = f"{len(decision['tops'])} votes were counted: {', '.join(parts)}."
    if decision["not_voting"]:
        text += f" {_capital(_seats(decision['not_voting']))} did not vote."
    if decision["status"] == "split":
        strongest = ["deferring" if alternative == DEFER else case.name(alternative) for alternative in decision["strongest"]]
        text += f" The two strongest cases by Borda count are {_and(strongest)}."
    return _say(text, [*cites, *decision["not_voting"], *decision["strongest"]])


def _eliminations(case: _Case) -> list[dict]:
    """Each elimination with its own reason and, for rule 1c, what the seats' readings rest on."""
    found = []
    for item in case.decision["eliminated"]:
        option, criterion, rule = item["option"], item["criterion"], item["rule"]
        handle, passage = case.shown(case.matrix[(option, criterion)]) if rule == "1c" else (case.calculation(option) if rule == "1a" else None, "")
        found.append(_say(f"{case.name(option)} is eliminated. {item['reason']}{passage}", [option, criterion, handle]))
    return found


def _cost(case: _Case, check: Mapping) -> str | None:
    """What the calculator proves of an option's cost where no budget settles it: its total, or the limits of it that are
    known (a lowest possible total of zero says nothing); None when it proves none."""
    cost = f"{case.name(check['option'])}'s {case.frame.horizon_months}-month cost is"
    if check["total"] is not None:
        return f"{cost} {case.frame.currency} {check['total']}, calculated from its quote lines."
    limits = [f"{words} {case.frame.currency} {check[key]}" for key, words in (("lower", "at least"), ("upper", "at most"))
              if check[key] is not None and (key == "upper" or Decimal(check[key]) > 0)]
    return f"{cost} {_and(limits)}, calculated from its quote lines, which are not complete." if limits else None


def _costs(case: _Case) -> list[dict]:
    """Each priced option's cost, the headline's options first: the calculator's sentence on a budget it settles, unless that
    eliminated the option, and otherwise what it proves of the cost."""
    eliminated = {item["option"] for item in case.decision["eliminated"] if item["rule"] == "1a"}
    budget, found = case.frame.budget, []
    for check in sorted(case.decision["costs"], key=lambda check: check["option"] not in case.named):
        settled = check["status"] in ("pass", "fail")
        text = (None if check["option"] in eliminated else check["reason"]) if settled else _cost(case, check)
        if text is not None:
            found.append(_say(text, [check["option"], budget.id if settled else None, case.calculation(check["option"])]))
    return found


def _settled(case: _Case, cell: Mapping) -> dict | None:
    """What settled one cell: the seats' agreement, an uninvolved verification or the owner's attestation; None for a cell
    that is open or that the calculator settled."""
    option, criterion, value = cell["option"], cell["criterion"], cell["value"]
    name, label = case.name(option), case.criterion(criterion)
    if cell["basis"] == "owner":
        attested = {"pass": f"{name} meets {label}", "fail": f"{name} fails {label}", "not_applicable": f"{label} does not apply to {name}"}[value]
        return _say(f"The owner attests that {attested}.", [option, criterion])
    if cell["basis"] not in ("agreement", "verification"):
        return None
    handle, passage = case.shown(cell)
    if cell["basis"] == "verification":
        return _say(f"An uninvolved verification upheld the reading of {label} as {READ_AS[value]} {name}.{passage}", [option, criterion, handle])
    seats = cell["failed_by"] if value == "fail" else cell["met_by"]
    mixed = value == "pass" and any(case.readings[(seat, option, criterion)]["verdict"] == "not_applicable" for seat in seats)
    read = f"{READ_AS[value]} {name}{' or as not applying to it' if mixed else ''}"
    return _say(f"{_capital(_seats(seats))} each read {label} as {read}, on evidence that counts.{passage}", [option, criterion, *seats, handle])


def _reasons(case: _Case) -> list[dict]:
    """The vote; each elimination; each priced option's cost; and, by the owner's rank, each criterion of the headline's
    options that the seats' agreement, a verification or the owner settled."""
    ranked = sorted(case.frame.criteria, key=lambda item: item.rank)
    settled = [_settled(case, case.matrix[(option, item.id)]) for item in ranked for option in case.named if option != DEFER]
    return [_vote(case), *_eliminations(case), *_costs(case), *(sentence for sentence in settled if sentence is not None)]


def _what_would_change(case: _Case) -> list[dict]:
    return [_say(item["text"], [item["option"], item["criterion"], item["recommended"], case.calculation(item["option"]) if item["thresholds"] else None])
            for item in case.decision["what_would_change"]]


def _unknowns(case: _Case) -> list[dict]:
    """What is not known, once for each text, with the handles of each seat and cell it concerns: the owner's listed unknowns
    as the owner wrote them, and the seats' others in quotation marks after their letters. One that the owner has answered is
    left out: ``_attestations`` lists it."""
    listed = [(_line(item.text), None, item.option, item.criterion) for item in case.frame.unknowns]
    raised = [(_line(item["text"]), item["raised_by"], item["option"], item["criterion"]) for item in case.board["unknowns"]]
    owner, about, found = {text for text, *_ in listed}, {}, []
    for text, *handles in (*listed, *raised):
        if not answered(case.given, case.frame, *handles[1:]):
            about.setdefault(text, []).append(handles)
    for text, items in about.items():
        if text in owner:
            sentence = f"Find out: {text}"
        else:
            prefix = f"Find out what {_seats(list({seat for seat, _, _ in items}))} could not: "
            sentence = prefix + _quoted(text, MAX_SENTENCE - len(prefix) - 2)
        found.append(_say(sentence, [handle for handles in items for handle in handles]))
    return found


def _next_actions(case: _Case) -> list[dict]:
    """To reconvene the advisers for each decisive reading that the owner overturned, which comes first because the template shows
    the first few alone; what would settle each open must-have that could change the outcome; what is not known; and each
    must-have of the chosen option that is settled, but not by the owner, for the owner to confirm."""
    found = [_say(f"{_capital(crux['settle'])}: {crux['text']}", [crux["option"], crux["criterion"]]) for crux in case.decision["cruxes"]
             if crux["kind"] == "owner_overturn"]
    for crux in case.decision["cruxes"]:
        if crux["kind"] in OPEN_KINDS:
            cell, budget = case.matrix[(crux["option"], crux["criterion"])], case.frame.budget
            priced = case.calculation(crux["option"]) if budget is not None and crux["criterion"] == budget.id else None
            found.append(_say(f"{_capital(crux['settle'])}: {crux['text']}", [crux["option"], crux["criterion"], *cell["met_by"], *cell["failed_by"], priced]))
    found += _unknowns(case)
    chosen = case.decision["recommended"]
    for criterion in case.frame.must_haves if chosen is not None else ():
        cell = case.matrix[(chosen, criterion)]
        if cell["basis"] in ("agreement", "calculation", "verification"):
            name, label = case.name(chosen), case.criterion(criterion)
            what = f"{label} does not apply to {name}" if cell["value"] == "not_applicable" else f"{name} meets {label}"
            found.append(_say(f"Confirm that {what}.", [chosen, criterion]))
    return found


def _questions(case: _Case) -> list[dict]:
    """A question for each decisive crux on one option and criterion that the owner has not answered."""
    return [_say(f"Can you confirm whether {case.name(crux['option'])} meets {case.criterion(crux['criterion'])}?", [crux["option"], crux["criterion"]], MAX_QUESTION)
            for crux in case.decision["cruxes"]
            if crux["decisive"] and crux["kind"] in OPEN_KINDS and case.matrix[(crux["option"], crux["criterion"])]["basis"] != "owner"]


def _sources(case: _Case) -> list[dict]:
    """Each item of the pack that a sentence of the four lists cites, with its title cut at MAX_PASSAGE characters."""
    cited = {handle for name in LISTS for sentence in case.sections[name] or () for handle in sentence["cites"]}
    return [{"handle": item["handle"], "title": _excerpt(item["title"], MAX_PASSAGE), "origin": item["origin"], "party": item["party"]} for item in case.items
            if item["handle"] in cited]


#: The lists of sentences a clerk may choose from.
LISTS = ("reasons", "what_would_change", "next_actions", "questions")
#: Each section, in the record's order, with the function that builds it; ``sources`` reads the lists built before it.
SECTIONS: dict[str, Callable[[_Case], object]] = {
    "headline": _headline, "positions": _positions, "lean": _lean, "minority": lambda case: case.decision["minority"],
    "eliminated": lambda case: case.decision["eliminated"], "conditions": lambda case: case.decision["conditions"],
    "cruxes": lambda case: case.decision["cruxes"], "set_aside": _set_aside, "attestations": _attestations, "reasons": _reasons,
    "what_would_change": _what_would_change, "next_actions": _next_actions, "questions": _questions, "sources": _sources,
}


def _fitted(body: dict, failed: dict[str, str], limit: int) -> DecisionRecord:
    """The record of ``body``, without its largest sections, left out one at a time while its text is longer than ``limit``."""
    while True:
        record = DecisionRecord.of({**body, "degraded": [name for name in body["sections"] if name in failed]})
        if len(record.document) <= limit:
            return record
        sizes = {name: len(json.dumps(section, ensure_ascii=False)) for name, section in body["sections"].items() if section is not None}
        if not sizes:
            raise InvalidRecord(f"The decision alone is longer than the {limit:,} characters a record may hold")
        largest = max(sizes, key=lambda name: sizes[name])
        body["sections"][largest], failed[largest] = None, "too large"


def build_record(frame: Frame, *, decision: Mapping, board: Mapping, quotes: list, items: list, spec: Mapping, computed_from_step_ids: list,
                 valuation_date: date, limit: int) -> tuple[DecisionRecord, dict[str, str]]:
    """The record of a decision (see the module's docstring), and why each degraded section is missing, by its name: the type
    of the error its function raised, or "too large" for one left out so that the record's text holds at most ``limit``
    characters. InvalidRecord when the decision alone is longer."""
    case, failed = _Case(frame, decision, board, quotes, items, {}), {}
    for name, build in SECTIONS.items():
        try:
            case.sections[name] = build(case)
        except Exception as error:  # noqa: BLE001 - one section's error costs that section alone
            case.sections[name], failed[name] = None, type(error).__name__
    body = {"record_schema": RECORD_SCHEMA, "spec": spec, "valuation_date": valuation_date.isoformat(), "valuation_timezone": frame.timezone,
            "decision": decision, "board_sha256": decision["board_sha256"], "computed_from_step_ids": computed_from_step_ids, "sections": case.sections}
    return _fitted(body, failed, limit), failed
