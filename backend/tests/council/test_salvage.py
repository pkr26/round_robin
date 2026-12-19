"""Salvage of seats' and clerks' answers (deliberation/salvage.py; IMPROVEMENT_PLAN 4.4 "Salvage first"; rd-4's acceptance
point 2). RULE_TABLE, to which the module's docstring points, pins what each kind of field records and keeps for a missing
value, a value of another JSON type and a value the field does not take; further tests pin repeats, limits, text, the
ranking, the lean, keys, nesting and the repair turn. Hypothesis openings whose handles are well formed are never
rejected, are kept with their salvage recorded and give a valid rr_opening_v1 answer; stray and repeated keys, and
handles and choices in another case or with whitespace around them, change nothing but their own notes; and 1,000
natural-length openings up to 4 times the visible target are all kept, none rejected for size."""

from __future__ import annotations

from decimal import Decimal
import json
import random
import re

from hypothesis import HealthCheck, assume, given, settings, strategies as st
import pytest

from round_robin.deliberation.board import Board, Seat, check_board
from round_robin.deliberation.decide import decide
from round_robin.deliberation.diagnostics import (BYTES_PER_TOKEN, LINE_BREAK, LINE_BREAKS, MAX_PATH, MAX_REPAIR, MAX_SIZE, PATH, RULES, Diagnostic,
                                                  estimated_tokens, excerpt, quoted, repair_text)
from round_robin.deliberation.packets import opening_packet
from round_robin.deliberation.salvage import EXAMINED, KEY_CHARACTERS, MAX_ANSWER, NOTED_KEYS, Salvage, Scope, salvage
from round_robin.deliberation.schemas import CONTRACTS, MINUTES, OPENING, TRIM_MARKER, ContractError, Minutes, Opening, dump, schema
from round_robin.domain.frame import DEFER

from backend.tests.council.contract_support import (EVIDENCE, GOLDEN, HOSTILE_JSON, KEYS, WHITESPACE, Pairs, RawNumber, as_json, as_pairs, golden_frame,
                                                    minutes, natural_opening, openings, parsed, read_back, scaled_opening, scopes, violations)
from backend.tests.council.council_support import VALUATION

SCOPE = Scope(("O1", "O2", "O3"), ("K1", "K2"), ("E1", "E2", "E3", "E4", "E5"), ("C1", "C2"), ("A", "B", "C"), 2000)


def cell(option: str, criterion: str, **changes) -> dict:
    return {"option": option, "criterion": criterion, "quotes": [{"evidence": "E1", "text": "Installation is included in the price."}],
            "calculations": ["C1"], "reason": "The supplier's terms include it.", "verdict": "pass", "decisive": False, **changes}


def answer(**changes) -> dict:
    """A clean opening of SCOPE: every cell, one finding, and a full ranking with an exact lean."""
    base = {"findings": [{"options": ["O1"], "quotes": [{"evidence": "E2", "text": "Dispatch within 6-8 weeks of order."}], "calculations": [],
                          "text": "Dispatch takes 6-8 weeks."}],
            "cells": [cell(option, criterion) for option in SCOPE.options for criterion in SCOPE.criteria],
            "unknowns": [{"options": ["O2"], "criteria": [], "text": "Whether installation is quoted separately.", "decisive": True}],
            "case": "O2 meets both criteria on its own terms.",
            "questions_for_owner": [{"question": "Is the deadline firm?", "blocking": False, "would_change": True}],
            "alternatives": [{"label": "Lease month to month", "case": "It keeps the choice open."}],
            "ranking": ["O2", "O1", DEFER, "O3"], "p_best": [Decimal("0.5"), Decimal("0.3"), Decimal("0.15"), Decimal("0.05")]}
    return {**base, **changes}


def clean_minutes(**changes) -> dict:
    return {"reasons": [{"cites": ["O2", "K1", "E1", "C1", "A"], "text": "O2 meets the deadline on its own terms."}], "what_would_change": [],
            "next_steps": [{"cites": ["O2"], "text": "Ask for the installation date in writing."}], "questions_for_owner": [],
            "headline": {"text": "Consensus 3-0 for O2.", "status": "consensus", "options": ["O2"]}, **changes}


def run(value: object, scope: Scope = SCOPE, contract: str = OPENING) -> Salvage:
    return salvage(contract, scope, value if isinstance(value, str) else as_json(value))


def rules(result: Salvage) -> list[tuple[str, str]]:
    return [(item.rule, item.path) for item in result.actions]


def kept_json(result: Salvage) -> object:
    return parsed(dump(result.contribution))


CLEAN = run(answer())


# --- RULE_TABLE: each kind of field, and what a missing value, a value of another JSON type and a value it does not take do ---


ABSENT = object()


def changed(contract: str, path: str, value: object) -> Salvage:
    """Salvage of the clean answer of ``contract`` (``answer()`` or ``clean_minutes()``) with the field at ``path``, its
    keys and indexes separated by "/", set to ``value``, or removed when ``value`` is ABSENT."""
    document = answer() if contract == OPENING else clean_minutes()
    *parents, last = path.split("/")
    target = document
    for part in parents:
        target = target[int(part)] if part.isdigit() else target[part]
    key = int(last) if last.isdigit() else last
    if value is ABSENT:
        del target[key]
    else:
        target[key] = value
    return run(document, contract=contract)


def dropped_cell(result: Salvage) -> bool:
    return len(result.contribution.cells) == 5 and result.not_assessed == (("O1", "K1"),) and result.unsupported == ()


def unsupported_cell(result: Salvage) -> bool:
    return len(result.contribution.cells) == 6 and result.unsupported == ("$.cells[0]",)


def no_lean(result: Salvage) -> bool:
    return result.usable and result.contribution.p_best == () and result.position.p_best == () and result.position.ranking == ("O2", "O1", DEFER, "O3")


def ranked(*ranking: str, alternatives: tuple[str, ...] = ("Lease month to month",)):
    return lambda result: result.position.ranking == ranking and tuple(item.label for item in result.contribution.alternatives) == alternatives


O, M = OPENING, MINUTES
QUOTE_1, QUOTE_2 = "Installation is included in the price.", "Dispatch within 6-8 weeks of order."
#: Each row: the kind of field, the contract, the field's path in the clean answer, the value it is given (ABSENT: none),
#: the (rule, path) of each action salvage records but ``not_assessed``, and what it keeps.
RULE_TABLE = [
    # Text: kept as empty text when missing or of another type; blank text is kept.
    ("text", O, "case", ABSENT, [("missing", "$.case")], lambda result: result.contribution.case == "" and result.position.statement == ""),
    ("text", O, "case", 5, [("wrong_type", "$.case")], lambda result: result.contribution.case == ""),
    ("text", O, "case", "  ", [], lambda result: result.contribution.case == "  "),
    ("text", O, "case", "a\x00b\ud800", [("unstorable", "$.case")], lambda result: result.contribution.case == "a\ufffdb\ufffd"),
    ("text", O, "case", "word " * 500, [("trimmed", "$.case")], lambda result: result.contribution.case == ("word " * 398).rstrip() + TRIM_MARKER),
    ("text", M, "headline/text", " ", [], lambda result: result.kept and result.contribution.headline.text == " "),
    # Essential text: its item is dropped when it is missing, of another type, or empty or only whitespace.
    ("essential text", O, "unknowns/0/text", ABSENT, [("missing", "$.unknowns[0].text")], lambda result: result.contribution.unknowns == ()),
    ("essential text", O, "unknowns/0/text", 5, [("wrong_type", "$.unknowns[0].text")], lambda result: result.contribution.unknowns == ()),
    ("essential text", O, "unknowns/0/text", " \u2028\u3000", [("blank", "$.unknowns[0].text")], lambda result: result.contribution.unknowns == ()),
    ("essential text", O, "findings/0/text", "", [("blank", "$.findings[0].text")], lambda result: result.contribution.findings == () and result.unsupported == ()),
    ("essential text", O, "questions_for_owner/0/question", "   ", [("blank", "$.questions_for_owner[0].question")],
     lambda result: result.contribution.questions_for_owner == ()),
    ("essential text", O, "alternatives/0/label", "", [("blank", "$.alternatives[0].label")], lambda result: result.contribution.alternatives == ()),
    ("essential text", M, "reasons/0/text", "\t", [("blank", "$.reasons[0].text")], lambda result: result.kept and result.contribution.reasons == ()),
    # A quote's text: trimmed without a marker; a quote dropped for its text marks its cell unsupported.
    ("quote text", O, "cells/0/quotes/0/text", 5, [("wrong_type", "$.cells[0].quotes[0].text")],
     lambda result: unsupported_cell(result) and result.contribution.cells[0].quotes == ()),
    ("quote text", O, "cells/0/quotes/0/text", "", [("blank", "$.cells[0].quotes[0].text")],
     lambda result: unsupported_cell(result) and result.contribution.cells[0].quotes == ()),
    ("quote text", O, "cells/0/quotes/0/text", "   " + "x" * 3000, [("trimmed", "$.cells[0].quotes[0].text"), ("blank", "$.cells[0].quotes[0].text")],
     lambda result: unsupported_cell(result) and result.contribution.cells[0].quotes == ()),
    ("quote text", O, "cells/0/quotes/0/text", "Installation " + "a" * 2500, [("trimmed", "$.cells[0].quotes[0].text")],
     lambda result: result.contribution.cells[0].quotes[0].text == "Installation" and result.unsupported == ()),
    # Flags: kept as false; an essential flag drops its item.
    ("flag", O, "cells/0/decisive", ABSENT, [("missing", "$.cells[0].decisive")], lambda result: result.contribution.cells[0].decisive is False),
    ("flag", O, "cells/0/decisive", "yes", [("wrong_type", "$.cells[0].decisive")], lambda result: result.contribution.cells[0].decisive is False),
    ("essential flag", O, "questions_for_owner/0/blocking", ABSENT, [("missing", "$.questions_for_owner[0].blocking")],
     lambda result: result.contribution.questions_for_owner == ()),
    ("essential flag", O, "questions_for_owner/0/blocking", 1, [("wrong_type", "$.questions_for_owner[0].blocking")],
     lambda result: result.contribution.questions_for_owner == ()),
    # A choice drops its item, unless it differs from one of its values only in case or whitespace around it.
    ("choice", O, "cells/0/verdict", ABSENT, [("missing", "$.cells[0].verdict")], dropped_cell),
    ("choice", O, "cells/0/verdict", 3, [("wrong_type", "$.cells[0].verdict")], dropped_cell),
    ("choice", O, "cells/0/verdict", "maybe", [("not_allowed", "$.cells[0].verdict")], dropped_cell),
    ("choice", O, "cells/0/verdict", " Pass ", [("normalized", "$.cells[0].verdict")], lambda result: result.contribution == CLEAN.contribution),
    # A handle that names its item drops it, unless it differs from a handle the scope holds only in case or whitespace.
    ("handle", O, "cells/0/option", ABSENT, [("missing", "$.cells[0].option")], dropped_cell),
    ("handle", O, "cells/0/option", 3, [("not_a_handle", "$.cells[0].option")], dropped_cell),
    ("handle", O, "cells/0/option", "Supplier", [("not_a_handle", "$.cells[0].option")], dropped_cell),
    ("handle", O, "cells/0/option", "O7", [("unknown_handle", "$.cells[0].option")], dropped_cell),
    ("handle", O, "cells/0/option", DEFER, [("not_allowed", "$.cells[0].option")], dropped_cell),
    ("handle", O, "cells/0/option", " o7", [("normalized", "$.cells[0].option"), ("unknown_handle", "$.cells[0].option")], dropped_cell),
    ("handle", O, "cells/0/option", " o1", [("normalized", "$.cells[0].option")], lambda result: result.contribution == CLEAN.contribution),
    ("handle", O, "cells/0/quotes/0/evidence", "E9", [("unknown_handle", "$.cells[0].quotes[0].evidence")],
     lambda result: unsupported_cell(result) and result.contribution.cells[0].quotes == ()),
    # Citing handles: a dropped entry, or a list of another type, marks the item unsupported; a missing list, a repeat
    # and a normalized handle do not.
    ("citing handles", O, "cells/0/calculations", ABSENT, [("missing", "$.cells[0].calculations")],
     lambda result: result.contribution.cells[0].calculations == () and result.unsupported == ()),
    ("citing handles", O, "cells/0/calculations", "C1", [("wrong_type", "$.cells[0].calculations")],
     lambda result: unsupported_cell(result) and result.contribution.cells[0].calculations == ()),
    ("citing handles", O, "cells/0/calculations", ["C9"], [("unknown_handle", "$.cells[0].calculations[0]")], unsupported_cell),
    ("citing handles", O, "cells/0/calculations", [3], [("not_a_handle", "$.cells[0].calculations[0]")], unsupported_cell),
    ("citing handles", O, "cells/0/calculations", [" c1 "], [("normalized", "$.cells[0].calculations[0]")], lambda result: result.contribution == CLEAN.contribution),
    ("citing handles", O, "cells/0/calculations", ["C1", "c1"], [("normalized", "$.cells[0].calculations[1]"), ("duplicate", "$.cells[0].calculations[1]")],
     lambda result: result.contribution == CLEAN.contribution and result.unsupported == ()),
    ("citing handles", M, "reasons/0/cites", ["O2", "D", "E9"], [("unknown_handle", "$.reasons[0].cites[1]"), ("unknown_handle", "$.reasons[0].cites[2]")],
     lambda result: result.unsupported == ("$.reasons[0]",) and result.contribution.reasons[0].cites == ("O2",)),
    # Other handles (a finding's options, an unknown's options and criteria, a headline's options): nothing is marked.
    ("other handles", O, "findings/0/options", ABSENT, [("missing", "$.findings[0].options")],
     lambda result: result.contribution.findings[0].options == () and result.unsupported == ()),
    ("other handles", O, "findings/0/options", "O1", [("wrong_type", "$.findings[0].options")],
     lambda result: result.contribution.findings[0].options == () and result.unsupported == ()),
    ("other handles", O, "findings/0/options", ["O7"], [("unknown_handle", "$.findings[0].options[0]")],
     lambda result: result.contribution.findings[0].options == () and result.unsupported == ()),
    ("other handles", O, "unknowns/0/options", [DEFER], [("not_allowed", "$.unknowns[0].options[0]")],
     lambda result: result.contribution.unknowns[0].options == () and result.unsupported == ()),
    ("other handles", O, "unknowns/0/criteria", ["K9", "K1"], [("unknown_handle", "$.unknowns[0].criteria[0]")],
     lambda result: result.contribution.unknowns[0].criteria == ("K1",) and result.unsupported == ()),
    ("other handles", M, "headline/options", ["O9"], [("not_a_handle", "$.headline.options[0]")],
     lambda result: result.kept and result.contribution.headline.options == () and result.unsupported == ()),
    # Citing items (quotes): a dropped quote, or a list of another type, marks the item unsupported; a missing list does not.
    ("citing items", O, "cells/0/quotes", ABSENT, [("missing", "$.cells[0].quotes")],
     lambda result: result.contribution.cells[0].quotes == () and result.unsupported == ()),
    ("citing items", O, "cells/0/quotes", "E1", [("wrong_type", "$.cells[0].quotes")],
     lambda result: unsupported_cell(result) and result.contribution.cells[0].quotes == ()),
    ("citing items", O, "cells/0/quotes", ["E1"], [("wrong_type", "$.cells[0].quotes[0]")],
     lambda result: unsupported_cell(result) and result.contribution.cells[0].quotes == ()),
    ("citing items", O, "cells/0/quotes", [{"evidence": "E1"}], [("missing", "$.cells[0].quotes[0].text")],
     lambda result: unsupported_cell(result) and result.contribution.cells[0].quotes == ()),
    ("citing items", O, "findings/0/quotes", [{"evidence": "E9", "text": QUOTE_2}], [("unknown_handle", "$.findings[0].quotes[0].evidence")],
     lambda result: result.unsupported == ("$.findings[0]",)),
    ("citing items", O, "cells/0/quotes", [{"evidence": "E1", "text": QUOTE_1}] * 2, [("duplicate", "$.cells[0].quotes[1]")],
     lambda result: result.contribution == CLEAN.contribution and result.unsupported == ()),
    # Items: empty when missing or of another type; the first of a list's limit kept, the entries past its window not read.
    ("items", O, "findings", ABSENT, [("missing", "$.findings")], lambda result: result.contribution.findings == ()),
    ("items", O, "findings", {}, [("wrong_type", "$.findings")], lambda result: result.contribution.findings == ()),
    ("items", O, "questions_for_owner", [{"question": f"Q{index}?", "blocking": False, "would_change": False} for index in range(3)],
     [("over_limit", "$.questions_for_owner[2]")], lambda result: len(result.contribution.questions_for_owner) == 2),
    ("items", O, "alternatives", [{"label": f"A{index}", "case": ""} for index in range(11)],
     [("over_limit", "$.alternatives"), *(("over_limit", f"$.alternatives[{index}]") for index in range(2, 8))],
     lambda result: [item.label for item in result.contribution.alternatives] == ["A0", "A1"]),
    ("items", O, "cells", [], [], lambda result: result.contribution.cells == () and len(result.not_assessed) == 6),
    # Nested: minutes without a valid headline are not kept.
    ("nested", M, "headline", ABSENT, [("missing", "$.headline"), ("no_headline", "$.headline")], lambda result: not result.kept),
    ("nested", M, "headline", "x", [("wrong_type", "$.headline"), ("no_headline", "$.headline")], lambda result: not result.kept),
    ("nested", M, "headline/status", "Unanimous", [("not_allowed", "$.headline.status"), ("no_headline", "$.headline")], lambda result: not result.kept),
    ("nested", M, "headline/status", " Consensus", [("normalized", "$.headline.status")],
     lambda result: result.kept and result.contribution.headline.status == "consensus"),
    # A field the contract does not have is dropped.
    ("stray field", O, "cells/0/dissent", "no", [("stray_field", "$.cells[0].dissent")], lambda result: result.contribution == CLEAN.contribution),
    # The ranking: missing, of another type or with none of the scope's alternatives, no position.
    ("ranking", O, "ranking", ABSENT, [("missing", "$.ranking"), ("no_position", "$.ranking")],
     lambda result: result.kept and result.position is None and result.contribution.ranking == () and result.contribution.p_best == ()),
    ("ranking", O, "ranking", "O1", [("wrong_type", "$.ranking"), ("no_position", "$.ranking")], lambda result: result.kept and result.position is None),
    ("ranking", O, "ranking", ["K1", "Lease it", "  "], [("not_a_handle", "$.ranking[0]"), ("out_of_set", "$.ranking[1]"), ("out_of_set", "$.ranking[2]"),
                                                         ("no_position", "$.ranking")], lambda result: result.position is None),
    # Ranking entries: an option the scope does not hold, a value that is not text and other text shaped like a handle
    # are dropped; other text becomes an alternative; the alternatives left out follow, DEFER first.
    ("ranking entries", O, "ranking", ["O7", "O2", "O1", DEFER, "O3"], [("unknown_handle", "$.ranking[0]"), ("lean_flagged", "$.p_best")],
     ranked("O2", "O1", DEFER, "O3")),
    ("ranking entries", O, "ranking", [7, "O2", "O1", DEFER], [("not_a_handle", "$.ranking[0]"), ("ranking_completed", "$.ranking"), ("lean_flagged", "$.p_best")],
     ranked("O2", "O1", DEFER, "O3")),
    ("ranking entries", O, "ranking", ["O9", "O2", "O1", DEFER], [("not_a_handle", "$.ranking[0]"), ("ranking_completed", "$.ranking"), ("lean_flagged", "$.p_best")],
     ranked("O2", "O1", DEFER, "O3")),
    ("ranking entries", O, "ranking", [" o2 ", "Lease it", "O1", DEFER], [("normalized", "$.ranking[0]"), ("out_of_set", "$.ranking[1]"),
                                                                           ("ranking_completed", "$.ranking"), ("lean_flagged", "$.p_best")],
     ranked("O2", "O1", DEFER, "O3", alternatives=("Lease month to month", "Lease it"))),
    ("ranking entries", O, "ranking", ["O2", "o2", "O1", DEFER], [("normalized", "$.ranking[1]"), ("duplicate", "$.ranking[1]"), ("ranking_completed", "$.ranking"),
                                                                   ("lean_flagged", "$.p_best")], ranked("O2", "O1", DEFER, "O3")),
    ("ranking entries", O, "ranking", ["Lease month to month", "O2", "O1", DEFER], [("duplicate", "$.ranking[0]"), ("ranking_completed", "$.ranking"),
                                                                                     ("lean_flagged", "$.p_best")], ranked("O2", "O1", DEFER, "O3")),
    ("ranking entries", O, "ranking", ["O3"], [("ranking_completed", "$.ranking"), ("lean_flagged", "$.p_best")], ranked("O3", DEFER, "O1", "O2")),
    # The lean: left out unless it is one number from 0 to 1 per entry summing to 1 within 0.02; renormalized within it.
    ("lean", O, "p_best", ABSENT, [("lean_flagged", "$.p_best")], no_lean),
    ("lean", O, "p_best", "x", [("lean_flagged", "$.p_best")], no_lean),
    ("lean", O, "p_best", [Decimal("1")], [("lean_flagged", "$.p_best")], no_lean),
    ("lean", O, "p_best", [RawNumber("NaN"), Decimal("0.3"), Decimal("0.15"), Decimal("0.05")], [("lean_flagged", "$.p_best")], no_lean),
    ("lean", O, "p_best", [Decimal("1.5"), Decimal("0.3"), Decimal("0.15"), Decimal("0.05")], [("lean_flagged", "$.p_best")], no_lean),
    ("lean", O, "p_best", [Decimal("0.5"), Decimal("0.3"), Decimal("0.1"), Decimal("0.07")], [("lean_flagged", "$.p_best")], no_lean),
    ("lean", O, "p_best", [Decimal("0.5"), Decimal("0.3"), Decimal("0.15"), Decimal("0.04")], [("lean_renormalized", "$.p_best")],
     lambda result: dict(result.position.p_best)["O2"] == Decimal("0.5051") and result.contribution.p_best[3] == Decimal("0.04")),
]
#: Whole answers: the contract, the text, every (rule, path) salvage records, and whether it keeps the answer.
ANSWER_TABLE = [
    (O, "", [("not_json", "$")], False), (O, "[]", [("not_object", "$")], False), (M, "null", [("not_object", "$")], False),
    (O, "{}", [("missing", f"$.{name}") for name in ("findings", "cells", "unknowns", "case", "questions_for_owner", "alternatives", "ranking")]
     + [("no_position", "$.ranking")] + [("not_assessed", "$.cells")] * 6, True),
    (M, "{}", [("missing", f"$.{name}") for name in ("reasons", "what_would_change", "next_steps", "questions_for_owner", "headline")]
     + [("no_headline", "$.headline")], False),
    (O, "x" * (MAX_ANSWER + 1), [("too_long", "$")], False), (O, "[" * 100_000 + "]" * 100_000, [("too_deep", "$")], False),
]


def test_each_row_of_the_rule_table_is_what_salvage_records():
    """The single test of the per-kind rules: each row is applied to a clean answer, and every row that records or keeps
    something else is reported."""
    wrong = []
    for kind, contract, path, value, actions, effect in RULE_TABLE:
        result = changed(contract, path, value)
        recorded = [(item.rule, item.path) for item in result.actions if item.rule != "not_assessed"]
        if recorded != actions or not effect(result):
            shown = "ABSENT" if value is ABSENT else repr(value)[:40]
            wrong.append(f"{kind} {path}={shown}: recorded {recorded}, effect {effect(result)}")
    for contract, text, actions, kept in ANSWER_TABLE:
        result = run(text, contract=contract)
        if rules(result) != actions or result.kept != kept:
            wrong.append(f"answer {text[:20]!r}: recorded {rules(result)[:9]}, kept {result.kept}")
    assert wrong == []


def test_the_rule_table_holds_each_kind_of_field_with_a_missing_value_another_type_and_a_value_it_does_not_take():
    found = {}
    for kind, _, _, value, actions, _ in RULE_TABLE:
        found.setdefault(kind, set()).update("missing" if value is ABSENT else rule for rule, _ in actions)
    assert {kind for kind, rules_ in found.items() if "missing" in rules_} >= {
        "text", "essential text", "flag", "essential flag", "choice", "handle", "citing handles", "other handles", "citing items", "items", "nested", "ranking",
        "lean"}
    assert {kind for kind, rules_ in found.items() if rules_ & {"wrong_type", "not_a_handle", "lean_flagged"}} >= {
        "text", "essential text", "quote text", "flag", "essential flag", "choice", "handle", "citing handles", "other handles", "citing items", "items",
        "nested", "ranking", "ranking entries", "lean"}


# --- Each rule ----------------------------------------------------------------------------------------------------------------


def test_a_clean_opening_is_kept_as_written_with_no_action():
    result = run(answer())
    assert result.kept and result.usable and result.actions == () and result.unsupported == () and result.not_assessed == ()
    assert kept_json(result) == parsed(as_json(answer()))
    assert result.position.ranking == ("O2", "O1", DEFER, "O3") and result.position.p_best == (("DEFER", Decimal("0.15")), ("O1", Decimal("0.3")),
                                                                                            ("O2", Decimal("0.5")), ("O3", Decimal("0.05")))
    assert result.position.statement == "O2 meets both criteria on its own terms." and result.tokens > 0 and result.target == 2000


@pytest.mark.parametrize("text, rule", [("{", "not_json"), ("", "not_json"), ("[]", "not_object"), ('"opening"', "not_object"), ("null", "not_object"),
                                        ("[" * 100_000 + "]" * 100_000, "too_deep"), ("x" * (MAX_ANSWER + 1), "too_long")])
def test_an_answer_that_is_not_one_json_object_within_the_read_limit_is_not_kept(text, rule):
    result = run(text)
    assert not result.kept and not result.usable and result.position is None and rules(result) == [(rule, "$")]
    assert result.repair().splitlines()[1].startswith(f"- $") and "Size: about" in result.repair()


def test_an_answer_past_the_read_limit_is_estimated_from_its_characters():
    """Over MAX_ANSWER, the estimate is the characters divided by BYTES_PER_TOKEN, rounded up: at most the UTF-8 estimate."""
    for text in ("x" * (MAX_ANSWER + 1), "\U0001F600" * (MAX_ANSWER + 1)):
        assert run(text).tokens == -(-len(text) // BYTES_PER_TOKEN) <= estimated_tokens(text)


def test_an_object_nested_past_the_json_readers_limit_is_too_deep_and_one_within_it_is_kept():
    for depth, kept in ((1_000, True), (100_000, False)):
        result = run(as_json(answer())[:-1] + ',"stray":' + "[" * depth + "]" * depth + "}")
        assert result.kept == kept
        assert ("stray_field", "$.stray") in rules(result) if kept else rules(result) == [("too_deep", "$")] and result.actions[0].value == ""


def test_json_inside_a_code_fence_or_after_prose_is_not_json():
    """A known limit (ADR 0026): salvage reads the answer's text as JSON and does not look for JSON inside it."""
    for text in ("```json\n" + as_json(answer()) + "\n```", "Here is my opening: " + as_json(answer())):
        assert rules(run(text)) == [("not_json", "$")]


def test_a_repeated_key_keeps_its_first_value():
    text = as_json(answer())[:-1] + ',"case":"later","case":"latest"}'
    result = run(text)
    assert result.contribution.case == "O2 meets both criteria on its own terms."
    assert rules(result) == [("duplicate_key", "$.case"), ("duplicate_key", "$.case")]


def test_stray_fields_are_dropped_and_named_and_past_sixteen_are_counted():
    value = answer(questions=["Is the deadline firm?"], **{"critical_defects": ["x"], "a b": 1})
    value["cells"][0]["dissent"] = "no"
    result = run(value)
    assert ("stray_field", "$.questions") in rules(result) and ("stray_field", "$.critical_defects") in rules(result)
    assert ("stray_field", '$["a b"]') in rules(result) and ("stray_field", "$.cells[0].dissent") in rules(result)
    assert kept_json(result) == parsed(as_json(answer()))
    many = run(answer(**{f"x{index}": index for index in range(NOTED_KEYS + 5)}))
    assert sum(rule == "stray_field" for rule, _ in rules(many)) == NOTED_KEYS + 1 and many.actions[-1].detail == "5 more such keys are not listed"


def oracle_path(path: str, key: str) -> str:
    """The path salvage writes for ``key`` of the object at ``path``, written here independently of salvage.py: ``.key`` for
    an identifier of at most 40 characters, otherwise the key's first 40 characters, NUL and surrogates as U+FFFD, then
    "\u2026" when it is longer, as a JSON string with each line break escaped, in brackets."""
    if len(key) <= 40 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return f"{path}.{key}"
    shown = "".join("\ufffd" if character == "\x00" or "\ud800" <= character <= "\udfff" else character for character in key[:40])
    text = json.dumps(shown + ("\u2026" if len(key) > 40 else ""), ensure_ascii=False)
    for character in "\x85\u2028\u2029":
        text = text.replace(character, f"\\u{ord(character):04x}")
    return f"{path}[{text}]"


#: Keys at and past each bound, of each kind of character.
LONG_KEYS = {"399-character identifier": "x" * 399, "500-character identifier": "y" * 500, "40-character identifier": "z" * 40,
             "41-character identifier": "w" * 41, "33 emoji": "\U0001F600" * 33, "2,000 C0 controls": "\x01" * 2000, "2,000 lone surrogates": "\ud800" * 2000,
             "NULs": "\x00" * 50, "quotes and backslashes": '"\\' * 500, "line breaks": "\u2028\x85\n" * 100, "1.9 million characters": "k" * 1_900_000}
#: Each object a stray key is put in, by its path, in a clean answer of each contract.
OBJECTS = {(OPENING, "$"): lambda value: value, (OPENING, "$.cells[0]"): lambda value: value["cells"][0],
           (OPENING, "$.cells[0].quotes[0]"): lambda value: value["cells"][0]["quotes"][0],
           (OPENING, "$.findings[0].quotes[0]"): lambda value: value["findings"][0]["quotes"][0], (OPENING, "$.unknowns[0]"): lambda value: value["unknowns"][0],
           (OPENING, "$.questions_for_owner[0]"): lambda value: value["questions_for_owner"][0],
           (OPENING, "$.alternatives[0]"): lambda value: value["alternatives"][0], (MINUTES, "$"): lambda value: value,
           (MINUTES, "$.headline"): lambda value: value["headline"], (MINUTES, "$.reasons[0]"): lambda value: value["reasons"][0]}


def test_a_long_or_unusual_key_anywhere_is_noted_on_a_path_within_the_limit():
    for name, key in LONG_KEYS.items():
        for (contract, path), where in OBJECTS.items():
            value = answer() if contract == OPENING else clean_minutes()
            where(value)[key] = 1
            result = run(value, contract=contract)
            assert result.kept and [item.path for item in result.actions if item.rule == "stray_field"] == [oracle_path(path, key)], (name, path)
            assert all(len(item.path) <= MAX_PATH and PATH.fullmatch(item.path) for item in result.actions), (name, path)
    assert oracle_path("$", "z" * 40) == "$." + "z" * 40 and oracle_path("$", "w" * 41) == '$["' + "w" * 40 + '\u2026"]'
    assert oracle_path("$", "\U0001F600" * 33) == '$["' + "\U0001F600" * 33 + '"]' and oracle_path("$", "\x01" * 41) == '$["' + "\\u0001" * 40 + '\u2026"]'
    repeated = run(as_json(answer())[:-1] + ',"' + "k" * 450 + '":1,"' + "k" * 450 + '":2}')
    assert rules(repeated) == [("duplicate_key", oracle_path("$", "k" * 450)), ("stray_field", oracle_path("$", "k" * 450))]


def test_the_longest_path_salvage_writes_fits_the_diagnostic_limit():
    """The longest path to an object, then a key of 41 C0 controls (each written as a 6-character escape) cut to 40: 270
    characters in an opening, and 269 in minutes."""
    key = "\x01" * (KEY_CHARACTERS + 1)
    quote = {"evidence": "E1", "text": "Installation is included in the price.", key: 1}
    result = run(answer(findings=[{"options": [], "quotes": [quote] * 16, "calculations": [], "text": "F."}] * 48))
    assert result.kept and max(len(item.path) for item in result.actions) == 270 <= MAX_PATH
    question = {"question": "Q?", "blocking": True, "would_change": False, key: 1}
    point = {"cites": [], "text": "P.", key: 1}
    minutes_result = run(clean_minutes(questions_for_owner=[question] * 8, what_would_change=[point] * 12), contract=MINUTES)
    assert minutes_result.kept and max(len(item.path) for item in minutes_result.actions) == 269


def objects_with_paths(value: Pairs, path: str = "$") -> list[tuple[str, Pairs]]:
    """Each object of ``value`` (Pairs with identifier keys) and its path, in the order the answer writes them."""
    found = [(path, value)]
    for key, item in value:
        if isinstance(item, Pairs):
            found += objects_with_paths(item, f"{path}.{key}")
        elif isinstance(item, list):
            for index, child in enumerate(item):
                found += objects_with_paths(child, f"{path}.{key}[{index}]") if isinstance(child, Pairs) else []
    return found


def key_notes(path: str, pairs: list, names: list[str]) -> list[tuple[str, str]]:
    """The notes salvage writes for one object's keys: its repeated keys, then its stray keys, the first NOTED_KEYS of each
    by name and the rest counted at the object's path."""
    first, repeated = {}, []
    for key, _ in pairs:
        if key in first:
            repeated.append(key)
        else:
            first[key] = True
    notes = []
    for rule, keys in (("duplicate_key", repeated), ("stray_field", [key for key in first if key not in names])):
        notes += [(rule, oracle_path(path, key)) for key in keys[:NOTED_KEYS]] + ([(rule, path)] if len(keys) > NOTED_KEYS else [])
    return notes


@settings(max_examples=200, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(st.sampled_from(CONTRACTS), st.data())
def test_stray_and_repeated_keys_change_nothing_but_their_own_notes(contract, data):
    """Stray keys (KEYS, none a field of its object) at each object of a clean answer of either contract, and keys
    repeated after their first, with any values: the contribution, position, unsupported paths and cells not assessed
    are the clean answer's, the other actions are the clean answer's, and each object's notes are its first NOTED_KEYS
    repeated keys and a count of the rest, then its first NOTED_KEYS stray keys and a count of the rest, on oracle_path."""
    question = {"question": "Is the deadline firm?", "blocking": True, "would_change": False}
    clean = answer() if contract == OPENING else clean_minutes(what_would_change=[{"cites": ["K1"], "text": "A firm date."}], questions_for_owner=[question])
    value = as_pairs(clean)
    expected = []
    crowded = data.draw(st.integers(0, 20))
    for index, (path, pairs) in enumerate(objects_with_paths(value)):
        names = [key for key, _ in pairs]
        strays = data.draw(st.lists(KEYS.map(read_back).filter(lambda key: key not in names), max_size=20 if index == crowded else 2))
        for key in strays:
            pairs.insert(data.draw(st.integers(0, len(pairs))), (key, data.draw(HOSTILE_JSON)))
        for key in data.draw(st.lists(st.sampled_from(names + strays), max_size=20 if index == crowded else 2)):
            pairs.append((key, data.draw(HOSTILE_JSON)))
        expected += key_notes(path, pairs, names)
    text = as_json(value)
    assume(len(text) <= MAX_ANSWER)
    result, reference = run(text, contract=contract), run(clean, contract=contract)
    assert (result.contribution, result.position, result.unsupported, result.not_assessed) == (reference.contribution, reference.position,
                                                                                               reference.unsupported, reference.not_assessed)
    assert [item for item in result.actions if item.rule not in ("stray_field", "duplicate_key")] == list(reference.actions)
    assert [(item.rule, item.path) for item in result.actions if item.rule in ("stray_field", "duplicate_key")] == expected


def test_a_handle_or_choice_with_whitespace_or_another_case_around_it_is_read_as_the_value():
    for ranking in ([" O2", "O1", DEFER, "O3"], ["O2 ", "O1", DEFER, "O3"], ["\xa0o2\t", "O1", DEFER, "O3"]):
        result = run(answer(ranking=ranking))
        assert (result.contribution, result.position) == (CLEAN.contribution, CLEAN.position)
        assert [(item.rule, item.path, item.detail) for item in result.actions] == [("normalized", "$.ranking[0]", "it is read as O2")]
    value = answer()
    value["cells"][0].update(option=" o1", verdict=" Pass ", calculations=["C1\u3000"])
    value["cells"][0]["quotes"][0]["evidence"] = "e1 "
    result = run(value)
    assert result.contribution == CLEAN.contribution and rules(result) == [("normalized", "$.cells[0].option"), ("normalized", "$.cells[0].quotes[0].evidence"),
                                                                          ("normalized", "$.cells[0].calculations[0]"), ("normalized", "$.cells[0].verdict")]
    padded = clean_minutes(reasons=[{"cites": [" O2", "k1", "E1 ", "c1", " a "], "text": "O2 meets the deadline on its own terms."}],
                           headline={"text": "Consensus 3-0 for O2.", "status": " consensus", "options": ["o2 "]})
    assert run(padded, contract=MINUTES).contribution == run(clean_minutes(), contract=MINUTES).contribution


def test_a_handle_or_choice_in_another_letter_case_is_read_as_the_value_it_stands_for():
    """Anthropic documents that a returned enum value may differ from the schema's in capitalization."""
    value = answer(ranking=["o2", "Defer", "O1", "O3"])
    value["cells"][0] = {**value["cells"][0], "option": "o1", "criterion": "k1", "verdict": "Pass", "calculations": ["c1"]}
    value["cells"][0]["quotes"][0]["evidence"] = "e1"
    result = run(value)
    assert result.contribution.cells[0] == CLEAN.contribution.cells[0] and result.unsupported == ()
    assert result.position.ranking == ("O2", DEFER, "O1", "O3") and result.contribution.alternatives == CLEAN.contribution.alternatives
    assert [(item.rule, item.path, item.detail) for item in result.actions] == [
        ("normalized", "$.cells[0].option", "it is read as O1"), ("normalized", "$.cells[0].criterion", "it is read as K1"),
        ("normalized", "$.cells[0].quotes[0].evidence", "it is read as E1"), ("normalized", "$.cells[0].calculations[0]", "it is read as C1"),
        ("normalized", "$.cells[0].verdict", "it is read as pass"), ("normalized", "$.ranking[0]", "it is read as O2"),
        ("normalized", "$.ranking[1]", "it is read as DEFER")]
    minutes_result = run(clean_minutes(headline={"text": "x", "status": "Consensus", "options": ["o2"]}, reasons=[{"cites": ["a", "c1"], "text": "t"}]),
                         contract=MINUTES)
    assert minutes_result.contribution.headline.status == "consensus" and minutes_result.contribution.headline.options == ("O2",)
    assert minutes_result.contribution.reasons[0].cites == ("A", "C1")


#: The handle and choice fields of both contracts: those that hold one value, and those that hold a list of them.
SINGLE, LISTED = ("option", "criterion", "evidence", "verdict", "status"), ("options", "criteria", "calculations", "cites", "ranking")


@st.composite
def recased(draw, text: str) -> str:
    """``text`` with some of its ASCII letters in the other case, and whitespace around it."""
    flips = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    padding = st.text(st.sampled_from(WHITESPACE), max_size=2)
    return draw(padding) + "".join(character.swapcase() if flip and character.isascii() else character for character, flip in zip(text, flips)) + draw(padding)


def respelled(draw, value: object) -> object:
    """``value`` with each handle and choice ``recased``."""
    if isinstance(value, dict):
        return {key: draw(recased(item)) if key in SINGLE and isinstance(item, str)
                else [draw(recased(entry)) for entry in item] if key in LISTED else respelled(draw, item) for key, item in value.items()}
    return [respelled(draw, item) for item in value] if isinstance(value, list) else value


@settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(st.data())
def test_a_handle_or_choice_in_another_case_or_with_whitespace_around_it_changes_nothing_but_its_note(data):
    contract = data.draw(st.sampled_from(CONTRACTS))
    scope = data.draw(scopes(seats=contract == MINUTES))
    clean = data.draw(openings(scope) if contract == OPENING else minutes())
    result, reference = run(respelled(data.draw, clean), scope, contract), run(clean, scope, contract)
    assert (result.contribution, result.position, result.unsupported, result.not_assessed) == (reference.contribution, reference.position,
                                                                                               reference.unsupported, reference.not_assessed)
    assert [(item.rule, item.path, item.allowed, item.detail) for item in result.actions if item.rule != "normalized"] == [
        (item.rule, item.path, item.allowed, item.detail) for item in reference.actions]
    assert all(item.detail.startswith("it is read as ") for item in result.actions if item.rule == "normalized")


def test_a_lookalike_character_is_not_read_as_a_letter_of_a_handle():
    value = answer()
    value["cells"][0]["criterion"] = "\u212a1"
    result = run(value)
    assert ("not_a_handle", "$.cells[0].criterion") in rules(result) and ("O1", "K1") in result.not_assessed


def test_no_two_values_a_field_takes_differ_only_in_letter_case():
    from round_robin.deliberation.board import VERDICTS
    from round_robin.deliberation.schemas import FAMILIES
    from round_robin.deliberation.vote import STATUSES
    values = [value for family in FAMILIES.values() for value in family[0]] + list(VERDICTS) + list(STATUSES)
    assert all(value.isascii() for value in values) and len({value.lower() for value in values}) == len(set(values))
    assert {character for character in map(chr, range(0x110000)) if character.isspace()} == set(WHITESPACE)


def test_salvage_records_the_same_actions_in_processes_with_other_hash_seeds():
    import os
    import subprocess
    import sys
    from pathlib import Path
    from backend.tests.hang_guard import HANG_GUARD_SECONDS
    keys = {"k" * 450: 1, "\U0001F600" * 50: 2, "a\u2028b": 3, "\x00" * 45: 4} | {f"x{index}": index for index in range(16)}
    text = as_json(answer(**keys, ranking=["O3", "Lease", "o1", " x12 "], p_best=[Decimal("0.5")] * 4))[:-1] + ',"' + "r" * 300 + '":1,"' + "r" * 300 + '":2}'
    script = ("import sys, json; sys.path[:0] = ['backend/src', '.']\n"
              "from round_robin.deliberation.salvage import Scope, salvage\n"
              "scope = Scope(('O1', 'O2', 'O3'), ('K1', 'K2'), ('E1', 'E2', 'E3', 'E4', 'E5'), ('C1', 'C2'), ('A', 'B', 'C'), 2000)\n"
              "print(salvage('rr_opening_v1', scope, sys.stdin.read()).repair())")
    root = Path(__file__).resolve().parents[3]
    outputs = {subprocess.run([sys.executable, "-c", script], cwd=root, input=text, env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONIOENCODING": "utf-8"},
                              capture_output=True, encoding="utf-8", check=True, timeout=HANG_GUARD_SECONDS).stdout for seed in ("0", "1", "777")}
    result = run(text)
    assert outputs == {result.repair() + "\n"} and ("stray_field", '$["' + "k" * 40 + '\u2026"]') in rules(result)
    assert {"stray_field", "duplicate_key", "normalized", "not_a_handle", "out_of_set"} <= {item.rule for item in result.actions}


@pytest.mark.parametrize("change, rule, path", [
    ({"quotes": [{"evidence": "E9", "text": "Installation is included in the price."}]}, "unknown_handle", "$.cells[0].quotes[0].evidence"),
    ({"quotes": [{"evidence": "evidence_7f3c", "text": "Installation is included."}]}, "not_a_handle", "$.cells[0].quotes[0].evidence"),
    ({"quotes": [{"evidence": "E1"}]}, "missing", "$.cells[0].quotes[0].text"), ({"quotes": ["E1"]}, "wrong_type", "$.cells[0].quotes[0]"),
    ({"quotes": "E1 says so"}, "wrong_type", "$.cells[0].quotes"), ({"calculations": ["C9"]}, "unknown_handle", "$.cells[0].calculations[0]"),
    ({"calculations": [DEFER]}, "not_a_handle", "$.cells[0].calculations[0]"),
])
def test_a_dropped_citation_marks_its_cell_unsupported_and_keeps_the_cell(change, rule, path):
    value = answer()
    value["cells"][0] = {**value["cells"][0], **change}
    result = run(value)
    assert (rule, path) in rules(result) and result.unsupported == ("$.cells[0]",) and len(result.contribution.cells) == 6
    assert result.contribution.cells[0].verdict == "pass"


def test_a_dropped_citation_of_a_finding_marks_the_finding_unsupported_and_a_dropped_option_does_not():
    value = answer(findings=[{"options": ["O7"], "quotes": [], "calculations": [], "text": "One."},
                             {"options": [], "quotes": [], "calculations": ["C1", "C40"], "text": "Two."}])
    result = run(value)
    assert ("unknown_handle", "$.findings[0].options[0]") in rules(result) and ("unknown_handle", "$.findings[1].calculations[1]") in rules(result)
    assert result.unsupported == ("$.findings[1]",) and result.contribution.findings[1].calculations == ("C1",)


def test_an_invalid_entry_past_the_limit_marks_its_item_and_a_valid_one_does_not():
    """Decision D-P1 (round 2): among the entries salvage reads, a quote or calculation dropped for any reason but a
    repeat or the limit marks its cell, wherever it stands; a valid entry past the limit, an entry after the window and
    a missing list mark nothing, and a list of another type marks its cell."""
    def quote(evidence: str, index: int) -> dict:
        return {"evidence": evidence, "text": f"Quote number {index} is long enough."}
    four = [quote(f"E{index}", index) for index in range(1, 5)]
    scope = Scope(SCOPE.options, SCOPE.criteria, SCOPE.evidence, ("C1", "C2", "C3", "C4", "C5"), SCOPE.seats, SCOPE.target)
    cases = [({"quotes": [*four, quote("E99", 5)]}, True), ({"quotes": [*four, quote("E5", 5)]}, False), ({"quotes": [*four, {"evidence": "E5"}]}, True),
             ({"quotes": [quote("E1", index) for index in range(16)] + [quote("E99", 16)]}, False),
             ({"calculations": ["C1", "C2", "C3", "C4", "C9"]}, True), ({"calculations": ["C1", "C2", "C3", "C4", "C5"]}, False),
             ({"calculations": ["C1"] * 16 + ["C9"]}, False), ({"calculations": "C1"}, True), ({"quotes": "E1"}, True)]
    for change, marked in cases:
        value = answer()
        value["cells"][0].update(change)
        result = run(value, scope)
        assert (result.unsupported == ("$.cells[0]",)) == marked and len(result.contribution.cells) == 6, change
    missing = answer()
    del missing["cells"][0]["quotes"], missing["cells"][0]["calculations"]
    assert run(missing).unsupported == ()


def test_repeats_keep_the_first_copy_without_marking_anything_unsupported():
    value = answer(ranking=["O2", "O2", "O1", DEFER, "O3"], p_best=[Decimal("0.5"), Decimal("0.2"), Decimal("0.3"), Decimal("0.15"), Decimal("0.05")])
    value["cells"].append(cell("O1", "K1", verdict="fail"))
    value["cells"][1]["quotes"] *= 2
    value["cells"][1]["calculations"] = ["C1", "C1"]
    result = run(value)
    assert {("duplicate", "$.ranking[1]"), ("duplicate", "$.cells[6]"), ("duplicate", "$.cells[1].quotes[1]"), ("duplicate", "$.cells[1].calculations[1]")} \
        <= set(rules(result))
    assert result.contribution.cells[0].verdict == "pass" and result.unsupported == () and result.position.ranking == ("O2", "O1", DEFER, "O3")
    assert dict(result.position.p_best)["O2"] == Decimal("0.5")


def test_entries_past_a_limit_are_dropped_and_past_four_times_it_are_not_read():
    value = answer(questions_for_owner=[{"question": f"Q{index}?", "blocking": False, "would_change": False} for index in range(3)])
    value["cells"][0]["quotes"] = [{"evidence": "E1", "text": f"Quote number {index} is long enough."} for index in range(5)]
    result = run(value)
    assert ("over_limit", "$.questions_for_owner[2]") in rules(result) and ("over_limit", "$.cells[0].quotes[4]") in rules(result)
    assert len(result.contribution.questions_for_owner) == 2 and len(result.contribution.cells[0].quotes) == 4 and result.unsupported == ()
    unread = run(answer(alternatives=[{"label": f"A{index}", "case": ""} for index in range(2 * EXAMINED + 3)]))
    assert ("over_limit", "$.alternatives") in rules(unread) and "3 entries after the first 8 are not read" in [item.detail for item in unread.actions]


def test_text_past_its_limit_is_trimmed_at_a_space_with_a_marker_and_a_quote_without_one():
    reason = ("word " * 700).strip()
    quote = "Installation " + "a" * 2500
    value = answer()
    value["cells"][0]["reason"], value["cells"][0]["quotes"][0]["text"] = reason, "Installation is included " * 100
    value["cells"][1]["quotes"][0]["text"] = quote
    result = run(value)
    kept = result.contribution.cells
    assert kept[0].reason.endswith("word" + TRIM_MARKER) and len(kept[0].reason) <= 2000 and kept[0].reason[:-len(TRIM_MARKER)] in reason
    text = kept[0].quotes[0].text
    assert len(text) <= 2000 and not text.endswith(TRIM_MARKER) and ("Installation is included " * 100).startswith(text) and text.endswith("included")
    assert kept[1].quotes[0].text == "Installation"
    assert [path for rule, path in rules(result) if rule == "trimmed"] == ["$.cells[0].quotes[0].text", "$.cells[0].reason", "$.cells[1].quotes[0].text"]
    hard = run(answer(case="x" * 3000)).contribution.case
    assert hard == "x" * (2000 - len(TRIM_MARKER)) + TRIM_MARKER
    assert run(answer(case=" " + "x" * 3000)).contribution.case == " " + "x" * (1999 - len(TRIM_MARKER)) + TRIM_MARKER
    assert run(answer(case="y" * 1985 + "\t" * 10 + "z" * 100)).contribution.case == "y" * 1985 + TRIM_MARKER


def test_a_nul_character_or_a_surrogate_code_point_is_written_as_the_replacement_character():
    text = as_json(answer(case="a\x00b")).replace("a\\u0000b", "a\\u0000b\\ud800c")
    result = run(text)
    assert result.contribution.case == "a\ufffdb\ufffdc" and rules(result) == [("unstorable", "$.case")]
    assert "\\ufffd" in json.dumps(result.actions[0].value) or "\ufffd" in result.actions[0].value


def test_a_blank_essential_text_drops_its_item():
    unknown = {"options": [], "criteria": [], "decisive": False}
    value = answer(unknowns=[{**unknown, "text": ""}, {**unknown, "text": " \u3000"}], questions_for_owner=[{"question": "   ", "blocking": True, "would_change": True}],
                   alternatives=[{"label": "\n", "case": "It keeps the choice open."}], findings=[{"options": ["O1"], "quotes": [], "calculations": [], "text": ""}])
    value["cells"][0]["quotes"][0]["text"] = ""
    value["cells"][1]["quotes"][0]["text"] = "   " + "x" * 3000
    result = run(value)
    kept = result.contribution
    assert (kept.unknowns, kept.questions_for_owner, kept.alternatives, kept.findings, kept.cells[0].quotes, kept.cells[1].quotes) == ((),) * 6
    assert result.unsupported == ("$.cells[0]", "$.cells[1]") and len(kept.cells) == 6
    assert [path for rule, path in rules(result) if rule == "blank"] == [
        "$.findings[0].text", "$.cells[0].quotes[0].text", "$.cells[1].quotes[0].text", "$.unknowns[0].text", "$.unknowns[1].text",
        "$.questions_for_owner[0].question", "$.alternatives[0].label"]
    minutes_result = run(clean_minutes(reasons=[{"cites": ["O2"], "text": " "}]), contract=MINUTES)
    assert minutes_result.kept and minutes_result.contribution.reasons == () and ("blank", "$.reasons[0].text") in rules(minutes_result)


# --- The ranking ---------------------------------------------------------------------------------------------------------------


def test_a_ranking_entry_that_is_text_but_not_a_handle_becomes_an_alternative_while_fewer_than_two_are_kept():
    value = answer(alternatives=[], ranking=["Lease it", "O2", "Hybrid", "Buy used", "  ", "O1", DEFER, "O3"],
                   p_best=[Decimal("0.1")] * 8)
    result = run(value)
    assert [item.label for item in result.contribution.alternatives] == ["Lease it", "Hybrid"]
    assert [item.detail for item in result.actions if item.rule == "out_of_set"] == ["it is kept as an alternative", "it is kept as an alternative",
                                                                                    "it is dropped: 2 alternatives are kept", "it is dropped: it is blank"]
    assert result.position.ranking == ("O2", "O1", DEFER, "O3")


def test_a_handle_shaped_ranking_entry_is_not_a_handle_and_never_an_alternative():
    for entry in ("O9", "E151", "x12", " K13 ", "K1", "e2", " a ", "c41"):
        result = run(answer(ranking=[entry, "O2", "O1", DEFER, "O3"], p_best=[]))
        assert ("not_a_handle", "$.ranking[0]") in rules(result), entry
        assert result.contribution.alternatives == CLEAN.contribution.alternatives and result.position.ranking == ("O2", "O1", DEFER, "O3"), entry


def test_an_out_of_set_label_records_what_salvage_changes():
    result = run(answer(alternatives=[], ranking=["Lease\x00it", "O2", "O1", DEFER, "O3"], p_best=[]))
    assert [item.label for item in result.contribution.alternatives] == ["Lease\ufffdit"]
    assert [rule for rule, path in rules(result) if path == "$.ranking[0]"] == ["unstorable", "out_of_set"]
    long = run(answer(alternatives=[], ranking=[" " + "Lease " * 60, "O2", "O1", DEFER, "O3"], p_best=[]))
    label = long.contribution.alternatives[0].label
    assert label == ("Lease " * 31).rstrip() + TRIM_MARKER and len(label) <= 200
    assert [rule for rule, path in rules(long) if path == "$.ranking[0]"] == ["trimmed", "out_of_set"]
    assert [item.label for item in run(answer(alternatives=[], ranking=["\tLease it  ", "O2"], p_best=[])).contribution.alternatives] == ["Lease it"]


def test_a_ranked_alternative_the_answer_lists_is_not_added_twice():
    result = run(answer(alternatives=[{"label": "Lease", "case": "It keeps the choice open."}], ranking=["Lease", "O2", "O1", DEFER, "O3", " Lease "], p_best=[]))
    assert [item.label for item in result.contribution.alternatives] == ["Lease"]
    assert [(rule, path) for rule, path in rules(result) if path.startswith("$.ranking[")] == [("duplicate", "$.ranking[0]"), ("duplicate", "$.ranking[5]")]
    twice = run(answer(alternatives=[], ranking=["Hybrid", "O2", "Hybrid"], p_best=[]))
    assert [item.label for item in twice.contribution.alternatives] == ["Hybrid"] and ("duplicate", "$.ranking[2]") in rules(twice)


def test_a_ranking_that_names_an_option_by_its_label_keeps_it_as_an_alternative():
    """A known limit (ADR 0026): salvage holds the scope's handles, not the Frame's labels, so a ranking entry that is an
    option's label becomes an alternative, and the option it names is put after DEFER (rd-7, which has the labels)."""
    frame, pack = golden_frame(GOLDEN[0])
    scope = opening_packet(frame, pack).scope
    label = frame.options[0].label
    result = salvage(OPENING, scope, as_json(answer(findings=[], cells=[], unknowns=[], alternatives=[], ranking=[label, "O2", DEFER], p_best=[])))
    assert [item.label for item in result.contribution.alternatives] == [label] and ("out_of_set", "$.ranking[0]") in rules(result)
    assert result.position.ranking == ("O2", DEFER, "O1", "O3")


def test_the_alternatives_a_ranking_leaves_out_follow_its_last_entry_defer_first():
    result = run(answer(ranking=["O3"], p_best=[Decimal(1)]))
    assert result.position.ranking == ("O3", DEFER, "O1", "O2") and result.contribution.ranking == ("O3", DEFER, "O1", "O2")
    assert result.contribution.p_best == (Decimal(1), Decimal(0), Decimal(0), Decimal(0))
    assert ("ranking_completed", "$.ranking") in rules(result) and result.actions[0].detail.endswith(": DEFER, O1, O2")


@pytest.mark.parametrize("ranking", [[], ["O7"], ["O4", 7, "O8"], "O2", None])
def test_a_ranking_with_none_of_the_scopes_alternatives_gives_no_position_but_the_opening_is_kept(ranking):
    value = answer(ranking=ranking, p_best=[])
    if ranking is None:
        del value["ranking"]
    result = run(value)
    assert result.kept and not result.usable and result.position is None and result.contribution.ranking == () and result.contribution.p_best == ()
    assert ("no_position", "$.ranking") in rules(result) and len(result.contribution.cells) == 6


@pytest.mark.parametrize("lean, why", [
    ([Decimal("0.5"), Decimal("0.3"), Decimal("0.15")], "it gives 3 numbers for 4 ranking entries"), ([], "no lean is given"),
    ([True, Decimal("0.3"), Decimal("0.15"), Decimal("0.05")], "the number of a kept entry is not from 0 to 1"),
    ([RawNumber("NaN"), Decimal("0.3"), Decimal("0.15"), Decimal("0.05")], "the number of a kept entry is not from 0 to 1"),
    ([Decimal("1.5"), Decimal("0.3"), Decimal("0.15"), Decimal("0.05")], "the number of a kept entry is not from 0 to 1"),
    ([Decimal("0.5"), Decimal("0.3"), Decimal("0.1"), Decimal("0.07")], "its numbers do not sum to 1 within 0.02"), ("0.5", "it is not a list"),
])
def test_a_lean_that_is_not_one_number_from_0_to_1_per_entry_summing_to_1_within_002_is_left_out(lean, why):
    result = run(answer(p_best=lean))
    assert result.usable and result.position.p_best == () and result.contribution.p_best == ()
    assert [(item.rule, item.detail) for item in result.actions] == [("lean_flagged", why)]


def test_a_missing_lean_is_left_out():
    value = answer()
    del value["p_best"]
    assert [(item.rule, item.detail) for item in run(value).actions] == [("lean_flagged", "it is missing")]


def test_a_lean_within_002_of_1_is_renormalized_by_the_position():
    result = run(answer(p_best=[Decimal("0.5"), Decimal("0.3"), Decimal("0.15"), Decimal("0.04")]))
    assert result.contribution.p_best == (Decimal("0.5"), Decimal("0.3"), Decimal("0.15"), Decimal("0.04"))
    assert dict(result.position.p_best) == {"O2": Decimal("0.5051"), "O1": Decimal("0.3030"), DEFER: Decimal("0.1515"), "O3": Decimal("0.0404")}
    assert [(item.rule, item.detail) for item in result.actions] == [("lean_renormalized", "its numbers sum to 0.99; the Position divides each by the sum")]


def test_cells_the_answer_does_not_give_are_recorded_as_not_assessed_in_the_scopes_order():
    result = run(answer(cells=[cell("O2", "K2")]))
    assert result.not_assessed == (("O1", "K1"), ("O1", "K2"), ("O2", "K1"), ("O3", "K1"), ("O3", "K2"))
    assert [item.detail for item in result.actions] == [f"{option} on {criterion} is recorded as not assessed" for option, criterion in result.not_assessed]


def test_decisive_cells_and_the_case_reach_the_position():
    value = answer()
    value["cells"][3]["decisive"] = True
    assert run(value).position.decisive == (("O2", "K2"),)


# --- Minutes ---------------------------------------------------------------------------------------------------------------------


def test_clean_minutes_are_kept_as_written():
    result = run(clean_minutes(), contract=MINUTES)
    assert result.kept and result.usable and result.actions == () and kept_json(result) == parsed(as_json(clean_minutes()))
    assert result.position is None and result.not_assessed == ()


@pytest.mark.parametrize("headline", [None, "Consensus", {"text": "x", "status": "unanimous", "options": []}, {"text": "x", "options": []}])
def test_minutes_without_a_valid_headline_are_not_kept(headline):
    value = clean_minutes(headline=headline)
    if headline is None:
        del value["headline"]
    result = run(value, contract=MINUTES)
    assert not result.kept and not result.usable and rules(result)[-1] == ("no_headline", "$.headline")


def test_a_minutes_point_citing_a_handle_the_scope_does_not_hold_is_marked_unsupported():
    value = clean_minutes(reasons=[{"cites": ["O2", "D", "E9"], "text": "One."}, {"cites": ["O9"], "text": "Two."}])
    result = run(value, contract=MINUTES)
    assert result.unsupported == ("$.reasons[0]", "$.reasons[1]") and result.contribution.reasons[0].cites == ("O2",)
    assert ("not_a_handle", "$.reasons[1].cites[0]") in rules(result) and ("unknown_handle", "$.reasons[0].cites[1]") in rules(result)


# --- Diagnostics -----------------------------------------------------------------------------------------------------------------


def test_an_offending_value_is_written_as_json_of_at_most_200_characters():
    long = excerpt("x" * 1000)
    assert len(long) == 200 and long == '"' + "x" * 198 + "\u2026"
    assert excerpt(10**5000) == "<int>" and excerpt(Decimal("1E+999999999")) == "1E+999999999" and excerpt(object()) == "<object>"
    assert excerpt({"a": "b\x00c", "d": [True, None, 1.5]}) == '{"a":"b\ufffdc","d":[true,null,1.5]}'
    assert excerpt(["a\u2028b", "\x85", "\n"]) == '["a\\u2028b","\\u0085","\\n"]' and excerpt(type("a\nb", (), {})()) == "<a\\u000ab>"
    deep = []
    for _ in range(50):
        deep = [deep]
    assert excerpt(deep).count("\u2026") == 1 and len(excerpt(list(range(1000)))) == 200
    assert Diagnostic("trimmed", "$.case", "x" * 200).value == "x" * 200
    for field, value in (("value", "x" * 201), ("detail", "x" * 201), ("path", "cells[0]"), ("path", "$." + "a" * 400), ("rule", "dropped"),
                         ("allowed", ("O1",) * 401), ("allowed", ["O1"])):
        with pytest.raises(ContractError):
            Diagnostic(**{"rule": "trimmed", "path": "$.case", field: value})


def test_quoted_writes_text_as_one_line_of_json():
    assert quoted('a"b\\c\x00\ud800\n\u2028\x85\u2029\U0001F600') == '"a\\"b\\\\c\ufffd\ufffd\\n\\u2028\\u0085\\u2029\U0001F600"'
    assert json.loads(quoted("x\u2028y\x85")) == "x\u2028y\x85"
    for value in (None, 1, b"x", ["x"]):
        with pytest.raises(ContractError):
            quoted(value)


def test_each_diagnostic_is_one_line():
    """A line break in an answer reaches a diagnostic only escaped: Diagnostic refuses a line break in any of its texts,
    and LINE_BREAK is the set of characters str.splitlines() breaks at."""
    answers = [as_json(answer(note="a\u2028b")), as_json(answer(**{"no\x85te": 1, "x\u2029": "\x1c"})), as_json(answer(case="x" * 10 + "\u2029" + "y" * 2990)),
               "\u2028{", '{"case": "\x85' + "z" * 300, as_json(answer(ranking=["Lease\u2028it", "O2"], p_best=[]))]
    for text in answers:
        result = run(text)
        assert result.actions and all(len(item.line().splitlines()) == 1 for item in result.actions), text[:20]
        assert len(result.repair().splitlines()) == len(result.actions) + 2
    for character in LINE_BREAKS:
        for field, value in (("path", '$["a' + character + 'b"]'), ("value", "a" + character), ("detail", character), ("allowed", ("O1", character))):
            with pytest.raises(ContractError, match="line break"):
                Diagnostic(**{"rule": "trimmed", "path": "$.case", field: value})
    breaks = {chr(code) for code in range(0x110000) if len(("a" + chr(code) + "b").splitlines()) == 2}
    assert breaks == set(LINE_BREAKS) == {chr(code) for code in range(0x110000) if LINE_BREAK.search(chr(code))}
    assert not any(LINE_BREAK.search(sentence) for sentence in RULES.values())


def test_a_repair_turn_names_each_path_value_rule_and_allowed_handle_and_the_size_against_the_target():
    value = answer()
    value["cells"][0]["option"] = "O7"
    result = run(value)
    lines = result.repair().splitlines()
    assert lines[0] == "These points of your answer need fixing. Answer again with the whole JSON object:"
    assert lines[1] == '- $.cells[0].option = "O7": the packet holds no such handle. The item is dropped. Allowed: O1, O2, O3.'
    assert lines[-1] == f"Size: about {result.tokens:,} tokens against a visible target of about 2,000 tokens, which is a target, not a limit."
    assert all(line.startswith("- $") and (" = " in line or ". " in line.split(": ", 1)[1]) for line in lines[1:-1])
    assert run("{").repair().splitlines()[1].startswith('- $ = "{": the answer is not valid JSON. Expecting property name')


FIRST = "These points of your answer need fixing. Answer again with the whole JSON object:"


def more(count: int) -> str:
    return "- 1 more point is not listed; check it the same way." if count == 1 else f"- {count:,} more points are not listed; check them the same way."


def checked_turn(diagnostics: tuple, tokens: int, target: int) -> None:
    """The repair turn of ``diagnostics`` is at most MAX_REPAIR characters and is, line by line: the first line; the lines
    of the first k diagnostics, k being how many fit, in order, while room is kept for the longest count line; the count
    of the rest when any are left out; and the size line."""
    turn = repair_text(diagnostics, tokens, target)
    size = f"Size: about {tokens:,} tokens against a visible target of about {target:,} tokens, which is a target, not a limit."
    room, listed = MAX_REPAIR - len(FIRST) - len(size) - len(more(len(diagnostics))) - 2, 0
    for item in diagnostics:
        if len(item.line()) + 1 > room:
            break
        room, listed = room - len(item.line()) - 1, listed + 1
    count = [more(len(diagnostics) - listed)] if listed < len(diagnostics) else []
    assert len(turn) <= MAX_REPAIR and turn.split("\n") == [FIRST, *(item.line() for item in diagnostics[:listed]), *count, size]


def test_the_repair_turn_holds_at_most_max_repair_characters_and_counts_what_it_leaves_out():
    scope = Scope(("O1", "O2", "O3", "O4"), ("K1", "K2", "K3", "K4", "K5", "K6"), EVIDENCE, ("C1",), (), 3660)
    quotes = [{"evidence": "evidence_7f3c", "text": "The quote text is here."}] * 2
    cells = [cell(option, criterion, quotes=quotes, calculations=[]) for option in scope.options for criterion in scope.criteria]
    for copies in (1, 16):
        result = salvage(OPENING, scope, as_json(answer(findings=[], cells=cells * copies, unknowns=[], ranking=["O1", DEFER, "O2", "O3", "O4"], p_best=[])))
        turn = result.repair().split("\n")
        assert len(result.repair()) <= MAX_REPAIR and turn[-2].endswith("more points are not listed; check them the same way.") and len(turn) > 10
        checked_turn(result.actions, result.tokens, result.target)
    filler = Diagnostic("trimmed", "$.case", detail="y" * 50)
    for size in range(1, MAX_PATH - 1):
        checked_turn((Diagnostic("missing", "$." + "a" * size), *(filler,) * 200), MAX_SIZE, MAX_SIZE)
    checked_turn((Diagnostic("missing", "$.case"),), 0, 0)
    checked_turn((), 0, 0)
    huge = Diagnostic("trimmed", "$.case", allowed=("x" * 200,) * 400)
    assert repair_text((huge,), 1, 1).split("\n")[1] == "- 1 more point is not listed; check it the same way."
    checked_turn((huge,), 1, 1)
    checked_turn((huge,) * 2, 1, 1)


SIZES = st.integers(0, MAX_SIZE)
DIAGNOSTICS = st.builds(Diagnostic, st.sampled_from(sorted(RULES)), st.builds(lambda size: "$." + "a" * size, st.integers(1, 398)),
                        st.builds(lambda size: "v" * size, st.integers(0, 200)),
                        st.builds(lambda size, count: ("w" * size,) * count, st.integers(1, 200), st.integers(0, 400)),
                        st.builds(lambda size: "d" * size, st.integers(0, 200)))


@settings(max_examples=150, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(st.lists(DIAGNOSTICS, max_size=6), st.integers(0, 2000), SIZES, SIZES)
def test_any_repair_turn_holds_at_most_max_repair_characters(pool, copies, tokens, target):
    checked_turn(tuple(pool[index % len(pool)] for index in range(copies)) if pool else (), tokens, target)


def test_the_size_estimate_is_utf8_bytes_over_four_rounded_up():
    assert [estimated_tokens(text) for text in ("", "abcd", "abcde", "\xe9", "\u4e2d" * 4, "\ud800")] == [0, 1, 2, 1, 3, 1]


# --- The Position on the Board --------------------------------------------------------------------------------------------------


def test_salvaged_openings_of_a_golden_case_make_a_board_that_decide_takes():
    frame, pack = golden_frame(GOLDEN[0])
    packet = opening_packet(frame, pack)
    rng = random.Random(7)
    seats = []
    for letter in "ABC":
        result = salvage(OPENING, packet.scope, as_json(natural_opening(rng, packet.scope, 1.0)))
        assert result.usable
        seats.append(Seat(letter, "neutral", position=result.position))
    board = Board(tuple(seats))
    check_board(frame, board)
    assert decide(frame, board, valuation_date=VALUATION).status in ("consensus", "majority", "split", "needs_evidence", "no_feasible_option")


# --- Properties ------------------------------------------------------------------------------------------------------------------


def expected_cells(scope: Scope, cells: list[dict]) -> list[tuple[int, tuple[str, str]]]:
    """The raw index and identity of each cell salvage keeps, computed here independently: the first cell of each of the
    scope's options and criteria, among the first 384, up to 96."""
    kept, seen = [], set()
    for index, item in enumerate(cells[:96 * EXAMINED]):
        key = (item["option"], item["criterion"])
        if item["option"] in scope.options and item["criterion"] in scope.criteria and key not in seen and len(kept) < 96:
            seen.add(key)
            kept.append((index, key))
    return kept


def expected_ranking(scope: Scope, ranking: list[str]) -> list[str]:
    ranked = list(dict.fromkeys(entry for entry in ranking[:9 * EXAMINED] if entry in scope.alternatives))
    return ranked + [item for item in (DEFER, *scope.options) if item not in ranked] if ranked else []


@settings(max_examples=1500, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(st.data())
def test_an_opening_whose_handles_are_well_formed_is_never_rejected_and_is_kept_with_its_salvage_recorded(data):
    scope = data.draw(scopes())
    raw = data.draw(openings(scope))
    result = run(raw, scope)
    assert result.kept and all(item.rule in RULES and item.path.startswith("$") for item in result.actions)
    kept = kept_json(result)
    assert violations(kept, schema(OPENING)) == []
    cells = expected_cells(scope, raw["cells"])
    assert [(item["option"], item["criterion"]) for item in kept["cells"]] == [key for _, key in cells]
    matrix = [(option, criterion) for option in scope.options for criterion in scope.criteria]
    assert result.not_assessed == tuple(key for key in matrix if key not in {key for _, key in cells})
    kept_indexes = {index for index, _ in cells}
    for index in range(min(len(raw["cells"]), 96 * EXAMINED)):
        assert index in kept_indexes or any(item.path.startswith(f"$.cells[{index}]") for item in result.actions), index
    ranking = expected_ranking(scope, raw["ranking"])
    assert result.usable == bool(ranking) and list(result.contribution.ranking) == ranking
    if ranking:
        assert result.position.ranking == tuple(ranking) and set(ranking) == set(scope.alternatives)
        check_board_seat(scope, result)
    for index, entry in enumerate(raw["ranking"][:9 * EXAMINED]):
        first = raw["ranking"].index(entry) == index and entry in scope.alternatives
        assert first or any(item.path == f"$.ranking[{index}]" for item in result.actions), index
    assert all(path.startswith(("$.cells[", "$.findings[")) for path in result.unsupported)


def check_board_seat(scope: Scope, result: Salvage) -> None:
    """The Position is one a Board's seat can hold for a Frame of the scope's options and criteria."""
    from backend.tests.council.council_support import criterion as make_criterion, make_frame, option as make_option
    options = [make_option(identity, baseline=index == len(scope.options) - 1) for index, identity in enumerate(scope.options)]
    if len(options) < 2:
        return
    frame = make_frame(options, [make_criterion(identity, rank) for rank, identity in enumerate(scope.criteria, 1)])
    check_board(frame, Board((Seat("A", "neutral", position=result.position),)))


@settings(max_examples=600, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(st.data())
def test_salvaging_a_kept_opening_again_changes_nothing_and_drops_nothing(data):
    scope = data.draw(scopes())
    first = run(data.draw(openings(scope)), scope)
    again = run(dump(first.contribution), scope)
    assert again.contribution == first.contribution and again.position == first.position and again.unsupported == ()
    assert {item.rule for item in again.actions} <= {"not_assessed", "lean_renormalized", "lean_flagged", "no_position"}


@settings(max_examples=600, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(scopes(seats=True), st.data())
def test_minutes_whose_handles_are_well_formed_are_kept_as_a_valid_rr_minutes_v1_answer(scope, data):
    raw = data.draw(minutes())
    result = run(raw, scope, MINUTES)
    assert result.kept and result.usable and isinstance(result.contribution, Minutes)
    assert violations(kept_json(result), schema(MINUTES)) == []
    allowed = set((*scope.alternatives, *scope.criteria, *scope.evidence, *scope.calculations, *scope.seats))
    for name in ("reasons", "what_would_change", "next_steps"):
        assert all(set(point.cites) <= allowed for point in getattr(result.contribution, name))


def test_a_thousand_natural_length_openings_up_to_four_times_the_visible_target_are_all_kept():
    rng = random.Random(20261219)
    scopes_ = [opening_packet(*golden_frame(case)).scope for case in GOLDEN]
    kept, rejected_for_size, ratios = 0, 0, []
    for index in range(1000):
        scope = scopes_[index % len(scopes_)]
        value = scaled_opening(index, scope, rng.uniform(0.25, 4.0), lambda value: run(value, scope).tokens)
        result = run(value, scope)
        ratios.append(result.tokens / scope.target)
        kept += result.kept and result.usable and isinstance(result.contribution, Opening)
        rejected_for_size += any(item.rule == "too_long" for item in result.actions)
    assert kept == 1000 and rejected_for_size == 0
    assert max(ratios) > 3.8 and min(ratios) < 0.3 and max(ratios) <= 4.2


def test_salvage_takes_only_a_contract_a_scope_and_text():
    for contract, scope, text in (("rr_opening_v2", SCOPE, "{}"), (OPENING, None, "{}"), (OPENING, SCOPE, b"{}"), (OPENING, SCOPE, None)):
        with pytest.raises(ContractError):
            salvage(contract, scope, text)
