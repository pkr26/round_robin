"""The interface of the evidence modules (deliberation/agenda.py and deliberation/quotes.py): each name their __all__ names;
and each field of each type they name (Document, EvidenceItem and EvidencePack) and each argument of each call, given each
SIZED and TYPED value and Hypothesis's HOSTILE values, is refused with the module's own error or handled, and an item or
pack that is made renders and answers its methods with no other error (the lead's hostile-input rule for rd-3).
frame_from_brief, which domain/frame.py's __all__ names, also takes HOSTILE values here; test_board.py sweeps it with SIZED
and TYPED values, and test_frame_from_brief.py each field of a brief."""

from __future__ import annotations

import inspect

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest

import round_robin.deliberation.agenda as agenda_module
from round_robin.deliberation.agenda import (Document, EvidenceItem, EvidencePack, InvalidPack, build_pack, documents_from_records, evidence_excess,
                                             passages)
import round_robin.deliberation.quotes as quotes_module
from round_robin.deliberation.quotes import RESULTS, QuoteError, numerals, verify
from round_robin.domain.frame import Fact, Frame, InvalidFrame, frame_from_brief

from backend.tests.council.council_support import (HOSTILE, SIZED, TYPED, VALUATION, criterion, lookalikes, make_frame, not_plain, option, quote)

MODULES = (agenda_module, quotes_module)
#: The types the two interfaces name, each swept field by field below.
PARTS = (Document, EvidenceItem, EvidencePack)
ERRORS = (InvalidPack, QuoteError)

PRICED = make_frame([option("O1", "Amber", lines=quote("O1", "quote_o1", upfront="900", installation="?", recurring="20")), option("O2", "Cobalt"),
                     option("O3", "Keep", baseline=True)], [criterion("K1", 1, "Prints labels")])
FRAME = Frame(PRICED.kind, PRICED.question, PRICED.options, PRICED.timezone, PRICED.criteria,
              (Fact("F1", "We open in March.", "owner"), Fact("F2", "Dispatch in 6-8 weeks.", "document", "O1"),
               Fact("F3", "The 12-month total is 1,140.00 USD.", "calculation", "neutral")), (), PRICED.currency, PRICED.horizon_months)
#: A valid value of each constructor argument of a Document.
DOCUMENT = {"origin": "upload", "title": "quote_b.txt", "text": "Installation is included in the price.", "party": "O2", "locator": "page 1"}
RECORD = {"id": "evidence_upload", "text": "Installation is included.", "source_title": "quote_b.txt", "origin": "user_supplied", "locator": "page 1"}
PACK = build_pack(FRAME, (Document(**DOCUMENT), Document("retrieved", "Printer review", "The printer jams weekly.", "neutral", "paragraph 3"),
                          Document("model", "Seat A", "Cobalt ships in 10 days.")), valuation_date=VALUATION)
#: Valid constructor arguments of each part, in each variant the sweep takes: a Document; an item of each origin of
#: agenda.py's ORIGIN_TIERS (quote lines, an owner's fact, a document's fact, a calculation's fact, an upload, a retrieved
#: page, a model's assertion and a calculation), each as build_pack made it; and the pack's items.
VARIANTS = {"Document": (Document, DOCUMENT),
            **{f"EvidenceItem {item.origin}": (EvidenceItem, dict(vars(item))) for item in PACK.items},
            "EvidencePack": (EvidencePack, {"items": PACK.items})}
#: Each function and public method the two interfaces name, with valid arguments.
CALLS = {
    "verify": (verify, lambda: {"quote": "Installation is included", "passage": "Installation is included in the price.", "claim": "costs 900",
                                "calculations": ("O1 Amber: 12-month cost 900.00 USD.",)}),
    "numerals": (numerals, lambda: {"text": "1,600.00 and 8.25%"}),
    "build_pack": (build_pack, lambda: {"frame": FRAME, "documents": (Document(**DOCUMENT),), "valuation_date": VALUATION}),
    "documents_from_records": (documents_from_records, lambda: {"frame": FRAME, "records": [dict(RECORD)], "parties": {"evidence_upload": "O2"}}),
    "evidence_excess": (evidence_excess, lambda: {"frame": FRAME, "documents": (Document(**DOCUMENT),)}),
    "passages": (passages, lambda: {"files": (("terms.txt", "Installation is included in the price.\n\nDelivery takes two weeks."),)}),
    "EvidencePack.excess": (PACK.excess, lambda: {}),
    "EvidenceItem.binds": (PACK.items[0].binds, lambda: {"option": "O1"}),
    "EvidencePack.item": (PACK.item, lambda: {"handle": "E1"}),
    "EvidencePack.cell_handles": (PACK.cell_handles, lambda: {"frame": FRAME, "handles": ("E1", "C1")}),
    "EvidencePack.render": (PACK.render, lambda: {}),
}
#: The error each module raises for an argument it refuses.
OWN_ERROR = {quotes_module.__name__: QuoteError, agenda_module.__name__: InvalidPack, frame_from_brief.__module__: InvalidFrame}


def test_each_name_in_an_interface_is_a_part_an_error_a_call_or_a_constant():
    """Each name in the two modules' __all__ is a part, one of the two errors, a function or public method in CALLS, or a
    str, int or tuple constant; and CALLS holds nothing else."""
    calls = set()
    for module in MODULES:
        for name in module.__all__:
            value = getattr(module, name)
            if inspect.isclass(value):
                assert value in (*PARTS, *ERRORS), name
                calls |= {f"{name}.{method}" for method, member in vars(value).items() if inspect.isfunction(member) and not method.startswith("_")}
            elif callable(value):
                calls.add(name)
            else:
                assert type(value) in (str, int, tuple), name
    assert calls == set(CALLS)


def test_every_class_an_interface_names_is_a_swept_part_or_an_error():
    """No class of the two interfaces is left out of the sweep: each is a part with a variant below, or an error; each
    variant names every constructor argument of its part; and the item variants are the pack's items, one of each origin
    of ORIGIN_TIERS, the origins an EvidenceItem takes, so they cover each origin build_pack gives."""
    named = {getattr(module, name) for module in MODULES for name in module.__all__ if inspect.isclass(getattr(module, name))}
    assert named == {*PARTS, *ERRORS}
    assert {kind for kind, _ in VARIANTS.values()} == set(PARTS)
    for kind, valid in VARIANTS.values():
        assert set(valid) == set(inspect.signature(kind).parameters)
    origins = [valid["origin"] for kind, valid in VARIANTS.values() if kind is EvidenceItem]
    assert sorted(origins) == sorted(agenda_module.ORIGIN_TIERS) and len(PACK.items) == len(agenda_module.ORIGIN_TIERS)


@pytest.mark.parametrize("call", CALLS)
def test_each_call_returns_for_its_valid_arguments(call):
    function, valid = CALLS[call]
    assert set(valid()) == set(inspect.signature(function).parameters)
    function(**valid())


ARGUMENTS = [(call, argument) for call, (_, valid) in CALLS.items() for argument in valid()]


@pytest.mark.parametrize("value", [*SIZED.values(), *TYPED.values()], ids=[*SIZED, *TYPED])
@pytest.mark.parametrize("call, argument", ARGUMENTS)
def test_each_call_refuses_a_value_with_its_own_error_or_returns(call, argument, value):
    """Each argument of each call in CALLS, given each SIZED and TYPED value: the call returns (verify one of its results),
    or raises its module's own error, QuoteError in quotes.py and InvalidPack in agenda.py."""
    function, valid = CALLS[call]
    try:
        returned = function(**{**valid(), argument: value})
    except OWN_ERROR[function.__module__]:
        return
    if call == "verify":
        assert returned in RESULTS


def exercised(variant: str, field: str, value: object) -> None:
    """Make the part of ``variant`` with ``value`` in ``field``. When it is made: it holds only plain values; a Document is
    packed and rendered; an item takes the place of build_pack's item of its origin in the pack; and the pack renders,
    encodes as UTF-8 and answers item(), binds() and cell_handles() for each of its handles. InvalidPack may stop any
    step; nothing else may."""
    kind, valid = VARIANTS[variant]
    try:
        part = kind(**{**valid, field: value})
        assert not_plain(part) == []
        if kind is Document:
            pack = build_pack(FRAME, (part,), valuation_date=VALUATION)
        elif kind is EvidenceItem:
            pack = EvidencePack(tuple(part if item.handle == valid["handle"] else item for item in PACK.items))
        else:
            pack = part
        assert pack.render().encode("utf-8")
        for item in pack.items:
            assert pack.item(item.handle) is item and item.binds("O1") in (True, False)
            pack.cell_handles(FRAME, (item.handle,))
    except InvalidPack:
        return


FIELDS = [(variant, field) for variant, (_, valid) in VARIANTS.items() for field in valid]


@pytest.mark.parametrize("value", [*SIZED.values(), *TYPED.values()], ids=[*SIZED, *TYPED])
@pytest.mark.parametrize("variant, field", FIELDS)
def test_a_sized_or_typed_value_in_any_field_of_a_part_is_refused_or_handled(variant, field, value):
    exercised(variant, field, value)


@pytest.mark.parametrize("variant, field", [(variant, field) for variant, field in FIELDS if type(VARIANTS[variant][1][field]) is str])
def test_a_str_subclass_or_enumeration_in_a_text_field_of_a_part_is_refused(variant, field):
    kind, valid = VARIANTS[variant]
    for value in lookalikes(valid[field]):
        with pytest.raises(InvalidPack):
            kind(**{**valid, field: value})


#: Every target of the shared property: each argument of each call, each field of each part, and frame_from_brief's brief.
TARGETS = [*(("call", call, argument) for call, argument in ARGUMENTS), *(("part", variant, field) for variant, field in FIELDS),
           ("brief", "frame_from_brief", "brief")]


@settings(max_examples=4000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(st.sampled_from(TARGETS), HOSTILE)
def test_a_hostile_value_in_any_argument_of_a_new_type_or_function_is_refused_with_its_own_error_or_handled(target, value):
    """Each part rd-3 adds, field by field, and each public function and method it adds, given a HOSTILE value in one
    argument, return or raise their module's own error: InvalidPack in agenda.py, QuoteError in quotes.py and InvalidFrame
    for frame_from_brief."""
    kind, name, argument = target
    if kind == "part":
        exercised(name, argument, value)
        return
    function, arguments = (CALLS[name][0], {**CALLS[name][1](), argument: value}) if kind == "call" else (frame_from_brief, {"brief": value})
    try:
        function(**arguments)
    except OWN_ERROR[function.__module__]:
        pass
