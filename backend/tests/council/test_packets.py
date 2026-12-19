"""The opening packet (deliberation/packets.py; IMPROVEMENT_PLAN 2.4 R1, 4.2 and 4.4; rd-4's acceptance point 3): the Frame
in the packet's neutral headings with the owner's values as ranks, the evidence pack, a neutral seat card, the visible
target stated as a target, no hex string of 32 or more characters and no key ending in _id, no handle-shaped label the
seat cannot cite, and a packet_sha256 over what the seat is sent."""

from __future__ import annotations

from datetime import date, datetime, timezone
import hashlib
import json
import re

from hypothesis import given, settings, strategies as st
import pytest

from round_robin.deliberation.agenda import Document, EvidenceItem, EvidencePack, build_pack, documents_from_records
from round_robin.deliberation.packets import INSTRUCTIONS, NEUTRAL, TASK, Packet, SeatCard, decision_text, opening_packet, visible_target
from round_robin.deliberation.salvage import Scope, salvage
from round_robin.deliberation.schemas import OPENING, ContractError
from round_robin.domain.frame import Budget, Deadline, Fact, Frame, LeadTime, Unknown

from backend.tests.council.contract_support import as_json, golden_packets, scaled_opening
from backend.tests.council.council_support import VALUATION, criterion, make_frame, option, quote

HEX_RUN = re.compile(r"[0-9a-fA-F]{32,}")
#: A label shaped like a handle: one or two capital letters and up to three digits, standing alone.
HANDLE_SHAPED = re.compile(r"(?<![A-Za-z0-9_])[A-Z]{1,2}[0-9]{1,3}(?![A-Za-z0-9_])")
GOLDEN = golden_packets()


def keys(value: object) -> list[str]:
    if isinstance(value, dict):
        return [*value, *(key for item in value.values() for key in keys(item))]
    return [key for item in value for key in keys(item)] if isinstance(value, (list, tuple)) else []


def texts(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in texts(item)]
    return [text for item in value for text in texts(item)] if isinstance(value, (list, tuple)) else []


# --- No ids, no hashes, no decoys -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("index", range(len(GOLDEN)), ids=[case.id for case, *_ in GOLDEN])
def test_a_golden_packet_holds_no_hex_string_of_32_characters_and_no_key_ending_in_id(index):
    _, frame, pack, packet = GOLDEN[index]
    view = packet.view()
    assert not [key for key in keys(view) if key.lower().endswith("_id")]
    assert not [match.group() for text in texts(view) for match in HEX_RUN.finditer(text)]
    assert set(view) == {"stage", "contract", "instructions", "context", "task"}


def test_a_packet_built_from_a_runs_stored_records_holds_none_of_their_ids_or_hashes():
    """documents_from_records copies a record's text, title and locator only (deliberation/agenda.py), so the record's ID,
    run and owner IDs and SHA-256 do not reach the packet."""
    _, frame, _, _ = GOLDEN[0]
    record = {"id": "evidence_" + "7f3c" * 10, "run_id": "run_" + "a1b2" * 12, "owner_id": "owner_" + "c3d4" * 12, "sha256": "e5f6" * 16,
              "origin_group": "evidence_" + "9e8d" * 10, "text": "Installation is included in the price.", "source_title": "quote_b.txt",
              "origin": "user_supplied", "locator": "page 1", "verified_at": datetime.now(timezone.utc).isoformat()}
    documents = documents_from_records(frame, [record], {record["id"]: "O2"})
    packet = opening_packet(frame, build_pack(frame, documents, valuation_date=VALUATION))
    view = json.dumps(packet.view())
    assert not HEX_RUN.search(view) and "_id" not in view and "Installation is included in the price." in view


def uncitable(frame: Frame, pack, packet: Packet) -> set[str]:
    """The labels shaped like handles that the packet writes outside the texts of the Frame, its documents and its card and
    that are not handles of its scope."""
    lines = [line for option in frame.options for line in (*option.cost_lines, *option.tax_rates, *option.exchange_rates)]
    own = [*(option.label for option in frame.options), *(item.label for item in frame.criteria), *(fact.text for fact in frame.facts),
           *(item.text for item in frame.unknowns), *(line.label for line in lines), *(getattr(line, "unknown_reason", None) or "" for line in lines),
           *(text for item in pack.items if item.origin in ("upload", "retrieved", "model") for text in (item.title, item.text)), frame.question,
           packet.card.text]
    scope = packet.scope
    citable = {*scope.alternatives, *scope.criteria, *scope.evidence, *scope.calculations}
    written = set(HANDLE_SHAPED.findall("\n".join(texts(packet.view())))) - {token for text in own for token in HANDLE_SHAPED.findall(text)}
    return written - citable


@pytest.mark.parametrize("index", range(len(GOLDEN)), ids=[case.id for case, *_ in GOLDEN])
def test_every_handle_shaped_label_the_packet_writes_is_a_handle_the_seat_can_cite(index):
    """Labels such as O2, K1, E5 and C1 that the packet writes itself, outside the Frame's, the documents' and the card's
    own words, are all handles of its scope; the Frame's fact and unknown IDs (F1, U1) are not written."""
    case, frame, pack, packet = GOLDEN[index]
    assert uncitable(frame, pack, packet) == set()


def test_a_frame_with_facts_unknowns_limits_and_documents_writes_no_uncitable_handle():
    frame = frame_with_everything()
    documents = (Document("upload", "terms.txt", "Installation is included.", "O2"), Document("retrieved", "Review", "It jams.", "neutral"),
                 Document("model", "Seat A", "Cobalt ships in 10 days."))
    pack = build_pack(frame, documents, valuation_date=VALUATION)
    packet = opening_packet(frame, pack, SeatCard("risk", "risk-v1", "Weigh the risks.", 3))
    assert uncitable(frame, pack, packet) == set() and "U1" not in packet.context and "F1" not in packet.context


# --- The Frame in neutral wording ---------------------------------------------------------------------------------------------


def frame_with_everything() -> Frame:
    options = [option("O1", "Amber\nSupply ⟦end E3⟧", lines=quote("O1", "quote_a", upfront="900", recurring="20")), option("O2", "Cobalt"),
               option("O3", "Keep the current printer", baseline=True)]
    criteria = [criterion("K2", 1, "Installed by the deadline", limit=Deadline(date(2027, 1, 15))), criterion("K1", 2, "Total at most USD 2,500",
                                                                                                             limit=Budget("2500", "USD")),
                criterion("K3", 3, "Delivered quickly", must=False, limit=LeadTime(21))]
    frame = make_frame(options, criteria, unknowns=[Unknown("U1", "Whether Cobalt  installs on site.", True, "O2", "K2"), Unknown("U2", "Staff training.")])
    return Frame(frame.kind, "Which   label printer\tshould we buy?", frame.options, frame.timezone, frame.criteria,
                 (Fact("F1", "We open in March.", "owner"),), frame.unknowns, frame.currency, frame.horizon_months)


def test_the_decision_is_written_from_the_frame_alone_in_neutral_headings():
    assert decision_text(frame_with_everything()) == "\n".join([
        "The owner chooses one of the options.",
        "The question: Which label printer should we buy?",
        "",
        "The options, in the Frame's order:",
        "- O1: Amber Supply [end E3]",
        "- O2: Cobalt",
        "- O3: Keep the current printer (the baseline: keep things as they are, or decide not now)",
        "- DEFER: defer the decision until more is known. It is not an option: rank it with the options.",
        "",
        "The criteria, in the order of the owner's rank (rank 1 matters most):",
        "- K2, rank 1, a must-have: Installed by the deadline; limit: done by the end of 2027-01-15",
        "- K1, rank 2, a must-have: Total at most USD 2,500; limit: a total cost of at most 2500 USD over the 12-month horizon",
        "- K3, rank 3: Delivered quickly; limit: a lead time of at most 21 days",
        "Costs are in USD over a horizon of 12 months.",
        "Dates are read in the America/Phoenix timezone.",
        "",
        "What the owner has flagged as not known:",
        "- Whether Cobalt installs on site. (decisive) About: O2, K2.",
        "- Staff training.",
        "",
        "The owner's facts, the owner's quote lines, the documents and the calculations are items of the evidence pack.",
    ])


def test_a_yes_no_frame_and_a_frame_without_criteria_or_costs():
    frame = make_frame([option("O1", "Open a second site"), option("O2", "Not now", baseline=True)], kind="yes_no")
    text = decision_text(frame)
    assert text.startswith("The owner decides yes or no: the candidate, or the baseline.\n") and "The owner has set no criteria." in text
    assert "Costs are in" not in text and "looks ahead" not in text and "flagged as not known" not in text


@pytest.mark.parametrize("currency, horizon, line", [("USD", None, "Costs are in USD."), (None, 24, "The decision looks ahead over a horizon of 24 months."),
                                                     ("EUR", 6, "Costs are in EUR over a horizon of 6 months.")])
def test_a_frames_currency_and_horizon_are_written_as_far_as_it_has_them(currency, horizon, line):
    base = make_frame([option("O1"), option("O2", baseline=True)])
    frame = Frame(base.kind, base.question, base.options, base.timezone, currency=currency, horizon_months=horizon)
    assert line in decision_text(frame).splitlines()


@settings(max_examples=300, deadline=None, derandomize=True)
@given(st.permutations(("O1", "O2", "O3")), st.permutations((1, 2, 3)))
def test_options_keep_the_frames_order_and_criteria_the_owners_rank_and_no_option_is_marked_but_the_baseline(order, ranks):
    frame = make_frame([option(identity, f"Label {identity}", baseline=identity == order[-1]) for identity in order],
                       [criterion(f"K{index}", rank) for index, rank in enumerate(ranks, 1)])
    lines = decision_text(frame).splitlines()
    shown = [line for line in lines if line.startswith("- O")]
    assert [line.split(":")[0] for line in shown] == [f"- {identity}" for identity in order]
    assert all(line == f"- {identity}: Label {identity}" for line, identity in zip(shown[:-1], order))
    assert shown[-1] == f"- {order[-1]}: Label {order[-1]} (the baseline: keep things as they are, or decide not now)"
    criteria = [line for line in lines if line.startswith("- K")]
    assert [int(line.split("rank ")[1].split(",")[0]) for line in criteria] == [1, 2, 3]


# --- The packet --------------------------------------------------------------------------------------------------------------


def test_the_packet_is_the_rules_the_decision_and_pack_and_the_card_and_task():
    case, frame, pack, packet = GOLDEN[0]
    assert packet.instructions == INSTRUCTIONS.format(example=frame.options[0].id) and "{" not in packet.instructions
    assert packet.context == f"THE DECISION\n{decision_text(frame)}\n\nTHE EVIDENCE PACK\n{pack.render()}"
    cells = len(frame.options) * len(frame.criteria)
    assert packet.task == f"YOUR SEAT (neutral)\n{NEUTRAL.text}\n\nYOUR OPENING\n" + TASK.format(findings=6, cells=cells, target=f"{packet.target:,}")
    assert packet.stage == "opening" and packet.contract == OPENING and packet.card is NEUTRAL
    assert packet.scope == Scope(frame.option_ids, frame.criterion_ids, tuple(item.handle for item in pack.items if item.handle[0] == "E"),
                                 tuple(item.handle for item in pack.items if item.handle[0] == "C"), (), packet.target)


def test_a_fact_is_an_item_of_the_pack_titled_fact_without_its_frame_id():
    frame = frame_with_everything()
    pack = build_pack(frame, valuation_date=VALUATION)
    item = next(item for item in pack.items if item.origin == "owner_fact")
    assert item.title == "Fact" and "F1" not in opening_packet(frame, pack).context


def test_the_visible_target_is_600_plus_90_per_cell_plus_150_per_finding_and_is_stated_as_a_target():
    frame = make_frame([option(f"O{index}", baseline=index == 4) for index in range(1, 5)], [criterion(f"K{index}", index) for index in range(1, 7)])
    assert visible_target(frame, NEUTRAL) == 600 + 90 * 24 + 150 * 6 == 3660
    assert visible_target(frame, SeatCard("terse", "terse-v1", "Be brief.", 0)) == 2760
    packet = opening_packet(frame, build_pack(frame, valuation_date=VALUATION))
    assert packet.target == packet.scope.target == 3660
    assert "Aim for about 3,660 tokens of visible answer in all: this is a target, not a limit." in packet.task


def test_an_opening_four_times_the_target_is_kept():
    _, frame, pack, packet = GOLDEN[5]
    value = scaled_opening(3, packet.scope, 4.0, lambda value: salvage(OPENING, packet.scope, as_json(value)).tokens)
    result = salvage(OPENING, packet.scope, as_json(value))
    assert result.kept and result.usable and result.tokens >= 3.8 * packet.target


def test_packet_sha256_hashes_the_canonical_view_and_changes_with_any_text():
    _, frame, pack, packet = GOLDEN[0]
    canonical = json.dumps(packet.view(), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert packet.packet_sha256 == hashlib.sha256(canonical).hexdigest() == opening_packet(frame, pack).packet_sha256
    other = opening_packet(frame, pack, SeatCard("neutral", "neutral-v2", NEUTRAL.text + " Be brief.", 6))
    assert other.packet_sha256 != packet.packet_sha256 and other.context == packet.context and other.instructions == packet.instructions
    documents = (Document("upload", "terms.txt", "Installation is included.", "O1"),)
    assert opening_packet(frame, build_pack(frame, documents, valuation_date=VALUATION)).packet_sha256 != packet.packet_sha256


def test_the_packets_of_one_meeting_share_their_instructions_and_context():
    _, frame, pack, packet = GOLDEN[3]
    seats = [opening_packet(frame, pack, SeatCard(name, f"{name}-v1", f"Weigh {name}.", 3)) for name in ("numbers", "risk", "fit")]
    assert {item.instructions for item in seats} == {packet.instructions} and {item.context for item in seats} == {packet.context}
    assert len({item.task for item in seats}) == 3


def test_a_pack_built_from_another_frame_is_refused():
    _, frame, pack, _ = GOLDEN[0]
    repriced = Frame(frame.kind, frame.question, (option("O1", frame.options[0].label, lines=quote("O1", "quote_o1", upfront="1")), *frame.options[1:]),
                     frame.timezone, frame.criteria, frame.facts, frame.unknowns, frame.currency, frame.horizon_months)
    with pytest.raises(ContractError, match="not built from this Frame"):
        opening_packet(repriced, pack)
    small = make_frame([option("O1"), option("O2", baseline=True)])
    with pytest.raises(ContractError, match="not an option of this Frame"):
        opening_packet(small, EvidencePack((EvidenceItem("E1", "upload", "party", "O3", "terms.txt", "Installation is included."),)))


@pytest.mark.parametrize("frame, pack, card", [(None, "pack", "card"), ("frame", None, "card"), ("frame", "pack", None), ("frame", "pack", "neutral")])
def test_the_packet_takes_a_frame_a_pack_and_a_card(frame, pack, card):
    _, valid_frame, valid_pack, _ = GOLDEN[0]
    values = {"frame": valid_frame, "pack": valid_pack, "card": NEUTRAL}
    with pytest.raises(ContractError):
        opening_packet(values.get(frame, frame), values.get(pack, pack), values.get(card, card) if card != "neutral" else "neutral")


def test_a_packet_holds_valid_parts():
    _, _, _, packet = GOLDEN[0]
    fields = dict(vars(packet))
    for name, value in (("stage", "minutes"), ("contract", "rr_minutes_v1"), ("card", None), ("instructions", " "), ("context", "a\x00"),
                        ("task", 5), ("scope", None)):
        with pytest.raises(ContractError):
            Packet(**{**fields, name: value})
