"""Each loop of the Council-Quick executor's code (rd-7-quick-executor), and the test that runs it over several items.

``inventory`` keys each ``for`` statement, each comprehension, and each call of a name in ``CALLS`` on a collection that is
neither a literal nor a comprehension (its first argument, or for map and filter each argument after the first; min and
max only with one argument), by its module, its function and the text it iterates (`` #2`` and on for a repeat in one
function). It reads orchestration/council.py, council_store.py and council_steps.py and api/council_views.py
whole, the functions ``FUNCTIONS`` names in the legacy modules, and, of a legacy function this item changed, the loops
``PARTS`` names. ``LOOPS`` names, for each key, a test that runs that loop over several items, or an ``Equivalent`` that
gives the reason none needs to.

test_each_loop_of_the_council_code_names_a_test_that_runs_it_over_several_items fails on a loop with no row, a row with no
loop, and a row naming a test that ``TEST_MODULES`` does not hold. test_the_loop_inventory_finds_each_form_of_loop checks
``loops`` on a written source.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1] / "src" / "round_robin"
#: The modules read whole.
WHOLE = ("orchestration/council.py", "orchestration/council_store.py", "orchestration/council_steps.py", "api/council_views.py")
#: The functions this item adds to legacy modules, by module.
FUNCTIONS = {"worker/tasks.py": ("council_claim", "_council_adapter", "_opening_claim", "_clerk_claim", "council_receipt", "_fail_council_opening"),
             "api/events.py": ("council_validity", "_certified", "_report_readiness", "council_run", "current_report_row"),
             "reports/read_adapters.py": ("read_council_report",),
             "api/preflight.py": ("council_configuration", "configuration_for", "pinned_depth", "council_seat_error", "council_input_error", "council_preflight_error"),
             "providers/http.py": ("HTTPProvider._council_payload", "HTTPProvider._body", "HTTPProvider._check_council_fit"),
             "schemas/application.py": ("PreflightRequest.council_pair",)}
#: The loop this item adds inside a legacy function, by module and function; that function's other loops are legacy
#: code.
PARTS = {("api/preflight.py", "preflight"): ("preflight.preflight: ('selected_parent_items', 'protocol', 'depth')",)}
#: The calls that read a collection item by item.
CALLS = {"list", "tuple", "set", "frozenset", "dict", "sorted", "zip", "map", "filter", "reversed", "enumerate", "Counter", "sum", "min", "max", "any", "all",
         "next"}
#: The test modules whose test functions a row may name.
TEST_MODULES = (*sorted(HERE.glob("test_*.py")), HERE.parent / "register" / "test_register_council.py",
                HERE.parent / "integration" / "test_council_quick_postgres.py", HERE.parent / "test_exhaustive_evidence_reuse.py")
LITERALS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.Constant, ast.Tuple, ast.List, ast.Set, ast.Dict)


@dataclass(frozen=True)
class Equivalent:
    """The reason a loop needs no test that runs it over several items."""

    reason: str


def loops(source: str, module: str, wanted: set[str] | None = None) -> list[str]:
    """The keys of the loops of ``source`` (see the module's docstring), a repeat numbered in the order
    ast.iter_child_nodes walks the tree, in the functions whose dotted names ``wanted`` holds, or in all of ``source``
    when it is None."""
    tree = ast.parse(source)
    iterated = {id(node.iter) for node in ast.walk(tree) if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension))}
    found = []

    def visit(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, f"{name}.{child.name}" if name else child.name)
                continue
            if isinstance(child, (ast.For, ast.AsyncFor)):
                found.append((name, ast.unparse(child.iter)))
            if isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                found.extend((name, ast.unparse(generator.iter)) for generator in child.generators)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name) and child.func.id in CALLS and id(child) not in iterated:
                collections = child.args[1:] if child.func.id in ("map", "filter") else child.args[:1]
                if collections and not (child.func.id in ("min", "max") and len(child.args) > 1) and any(not isinstance(item, LITERALS) for item in collections):
                    found.append((name, ast.unparse(child)))
            visit(child, name)

    visit(tree, "")
    keys, seen = [], {}
    for name, text in found:
        if wanted is not None and name not in wanted:
            continue
        key = f"{module}.{name}: {text}"
        seen[key] = seen.get(key, 0) + 1
        keys.append(key if seen[key] == 1 else f"{key} #{seen[key]}")
    return keys


def inventory() -> list[str]:
    """The key of each loop of the item's code (see the module's docstring)."""
    keys = [key for path in WHOLE for key in loops((ROOT / path).read_text(encoding="utf-8"), Path(path).stem)]
    keys += [key for path, names in FUNCTIONS.items() for key in loops((ROOT / path).read_text(encoding="utf-8"), Path(path).stem, set(names))]
    for (path, name), wanted in PARTS.items():
        found = loops((ROOT / path).read_text(encoding="utf-8"), Path(path).stem, {name})
        keys += [key for key in wanted if key in found]
    return keys


E4 = Equivalent("the positions _record_opening stores for a seat hold p for each alternative or for none: it stores the Position's lean "
                "for each alternative it ranks (orchestration/council.py), and an Opening's lean is one value for each ranked alternative "
                "or none (deliberation/schemas.py _check_lean)")
E7 = Equivalent("deliberation/spec.py CARDS holds one card, so each seat of a spec takes the same card and the same pin, and the check of "
                "a seat's card against its pin gives the same answer at every seat")
#: Each loop's test, by key.
LOOPS = {
    "council.refusal: spec.stages": "test_refusal_names_each_value_this_executor_does_not_apply_and_a_refused_spec_stops_its_run",
    "council.next_action: (*state.steps, *state.minutes)": "test_next_action_takes_the_first_action_its_state_needs",
    "council._frame: state.steps": "test_framing_spawns_only_the_missing_openings",
    "council._frame: state.seats": "test_the_first_advance_frames_the_meeting_and_spawns_one_opening_per_seat",
    "council._recover_intents: (*state.steps, *state.minutes)": "test_a_waiting_meeting_queues_an_execution_again_for_each_lost_intention_whichever_seats_lost_them",
    "council._cell_evidence: cell.calculations": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._cell_evidence: cell.quotes": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._cell_evidence: checked": "test_a_cells_evidence_and_party_follow_its_quotes_its_calculations_and_its_salvage",
    "council._cell_evidence: cell.quotes #2": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._cell_evidence: verified": "test_a_cells_evidence_and_party_follow_its_quotes_its_calculations_and_its_salvage",
    "council._cell_evidence: verified #2": "test_a_cells_evidence_and_party_follow_its_quotes_its_calculations_and_its_salvage",
    "council._cell_evidence: cell.quotes #3": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._position: tuple(zip(opening.ranking, opening.p_best))": "test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings",
    "council._position: zip(opening.ranking, opening.p_best)": "test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings",
    "council._record_opening: set(step.result_json['salvage']['unsupported'])": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._record_opening: enumerate(opening.cells)": "test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings",
    "council._record_opening: list(handles)": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._record_opening: enumerate(checked)": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._record_opening: enumerate(opening.findings)": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._record_opening: finding.calculations": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._record_opening: enumerate(finding.quotes)": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._record_opening: dict(position.p_best)": "test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings",
    "council._record_opening: enumerate(position.ranking, 1)": "test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings",
    "council._used: state.steps": "test_one_seat_failing_permanently_leaves_a_decision_of_two_seats_that_records_the_failure",
    "council._opening_steps: state.steps": "test_the_decision_record_is_these_bytes_and_its_events_and_row_name_what_it_decided",
    "council._seat_position: positions": "test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings",
    "council._seat_position: ranked": E4,
    "council._seat_position: ranked #2": "test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings",
    "council._seat_position: cells": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._seat_position: ranked #3": "test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings",
    "council._unknowns: sorted(openings.items())": "test_an_unknown_names_its_option_and_criterion_and_a_step_edited_after_the_decision_drops_its_position",
    "council._unknowns: enumerate(opening.unknowns, 1)": "test_an_unknown_names_its_option_and_criterion_and_a_step_edited_after_the_decision_drops_its_position",
    "council._attestations: held.items()": "test_an_owners_fail_eliminates_the_recommended_option_though_every_seat_said_pass",
    "council.compile_board: _opening_steps(session, state)": "test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings",
    "council.compile_board: state.seats": "test_the_board_view_is_this_record",
    "council.compile_board: cells": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council.compile_board: tuple(row.handles)": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._quotes: quotes": "test_the_board_view_is_this_record",
    "council._plain: fields(value)": "test_the_records_json_form_is_the_decisions_fields_with_fractions_decimals_and_dates_as_text",
    "council._plain: value": "test_the_records_json_form_is_the_decisions_fields_with_fractions_decimals_and_dates_as_text",
    "council._opening_quotes: state.steps": "test_an_owners_fail_eliminates_the_recommended_option_though_every_seat_said_pass",
    "council._opening_quotes: _contribution(step).cells": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._opening_quotes: _cell_evidence(state, cell, False)[-1]": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council._record: missing.items()": "test_each_section_failing_degrades_only_itself_and_the_meeting_still_publishes",
    "council.stored_record: list(session.scalars(select(Event).where(Event.run_id == state.run_id, Event.event_type == RECORDED).order_by(Event.sequence)))":
        "test_an_attestation_on_a_fenced_or_damaged_meeting_is_refused_and_saves_nothing",
    "council.stored_record: _columns(record).items()": "test_a_decision_damaged_before_its_publication_publishes_nothing",
    "council.stored_record: journal": "test_an_attestation_on_a_fenced_or_damaged_meeting_is_refused_and_saves_nothing",
    "council.clerk_repair: state.minutes": "test_the_second_request_names_each_refused_point_and_differs_from_the_first",
    "council._ask_clerk: state.spec.stages": "test_the_second_request_names_each_refused_point_and_differs_from_the_first",
    "council._kept_minutes: state.minutes": "test_the_second_request_names_each_refused_point_and_differs_from_the_first",
    "council._minutes: state.seats": "test_the_published_minutes_are_the_records_own_sentences_in_the_clerks_order_each_once",
    "council._decide: steps": "test_the_decision_record_is_these_bytes_and_its_events_and_row_name_what_it_decided",
    "council._seats: board.voters": "test_the_published_content_is_this_record_and_each_status_has_its_headline",
    "council._seats: state.steps": "test_the_published_content_is_this_record_and_each_status_has_its_headline",
    "council._seats: state.seats": "test_the_published_content_is_this_record_and_each_status_has_its_headline",
    "council._single: list(seat.position.ranking)": "test_the_published_content_is_this_record_and_each_status_has_its_headline",
    "council._skip_unsettled: read_saved_steps(session, select(Step).where(Step.run_id == run.id, Step.status.in_(UNSETTLED)))":
        "test_finalize_skips_each_unsettled_opening_and_clears_its_lease",
    "council.finalize: list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run.id)))":
        "test_a_broken_operation_fences_the_run_whether_it_is_the_runs_only_operation_or_follows_its_finish_hold",
    "council_store._lines: ('cost_lines', 'tax_rates', 'exchange_rates')":
        "test_the_frame_rows_of_the_sample_brief_and_of_a_frame_with_unknowns_are_these_rows",
    "council_store._lines: getattr(option, name)": "test_the_frame_rows_of_the_sample_brief_and_of_a_frame_with_unknowns_are_these_rows",
    "council_store.frame_rows: frame.facts": "test_the_frame_rows_of_the_sample_brief_and_of_a_frame_with_unknowns_are_these_rows",
    "council_store.frame_rows: frame.unknowns": "test_the_frame_rows_of_the_sample_brief_and_of_a_frame_with_unknowns_are_these_rows",
    "council_store.frame_rows: enumerate(frame.options, 1)": "test_the_frame_rows_of_the_sample_brief_and_of_a_frame_with_unknowns_are_these_rows",
    "council_store.frame_rows: frame.criteria": "test_the_frame_rows_of_the_sample_brief_and_of_a_frame_with_unknowns_are_these_rows",
    "council_store._values: _FRAME_COLUMNS[type(item)]": "test_load_refuses_each_frame_column_changed_by_hand",
    "council_store.CouncilRunState.__post_init__: kinds": "test_the_run_state_holds_typed_fields_and_reads_the_configuration_through_its_own_methods",
    "council_store.CouncilRunState.__post_init__: self.seats": "test_the_run_state_holds_typed_fields_and_reads_the_configuration_through_its_own_methods",
    "council_store._file: sorted(row.recipients)": "test_a_run_reads_exactly_the_files_its_frozen_brief_selects_or_is_stopped_with_nothing_sent",
    "council_store._file: sorted(PROVIDERS)": "test_a_run_reads_exactly_the_files_its_frozen_brief_selects_or_is_stopped_with_nothing_sent",
    "council_store.run_documents: entries": "test_a_run_reads_exactly_the_files_its_frozen_brief_selects_or_is_stopped_with_nothing_sent",
    "council_store.run_documents: entries #2": "test_a_run_reads_exactly_the_files_its_frozen_brief_selects_or_is_stopped_with_nothing_sent",
    "council_store.run_documents: entries #3": "test_a_run_reads_exactly_the_files_its_frozen_brief_selects_or_is_stopped_with_nothing_sent",
    "council_store.CouncilRunState.seat_plans: zip(spec.seats, cycle(PROVIDERS))":
        "test_seat_plans_seat_each_seat_on_its_provider_and_refuse_another_type_a_model_no_seat_takes_or_another_card",
    "council_store.CouncilRunState.seat_plans: zip(seats, spec.seats)": E7,
    "council_store._stored_frame: list(session.scalars(select(CouncilFrameOption).where(CouncilFrameOption.run_id == run_id)"
    ".order_by(CouncilFrameOption.ordinal)))": "test_load_refuses_each_frame_column_changed_by_hand",
    "council_store._stored_frame: list(session.scalars(select(CouncilFrameCriterion).where(CouncilFrameCriterion.run_id == run_id)"
    ".order_by(CouncilFrameCriterion.rank)))": "test_load_refuses_each_frame_column_changed_by_hand",
    "council_store.CouncilRunState.load: stored": "test_load_refuses_each_frame_column_changed_by_hand",
    "council_store.CouncilRunState.load: frame_rows(run.id, frame)": "test_load_refuses_each_frame_column_changed_by_hand",
    "council_store.CouncilRunState.load: (OPENING, MINUTES)": "test_the_second_request_names_each_refused_point_and_differs_from_the_first",
    "council_store.CouncilRunState.load: steps": "test_the_second_request_names_each_refused_point_and_differs_from_the_first",
    "council_store.clerk_vendor: state.steps": "test_the_clerk_sits_in_turn_on_each_vendor_whose_seats_opening_succeeded",
    "council_store.clerk_vendor: (*PROVIDERS[start:], *PROVIDERS[:start])": "test_the_clerk_sits_in_turn_on_each_vendor_whose_seats_opening_succeeded",
    "council_store.CouncilRunState.seat: self.seats": "test_the_run_state_holds_typed_fields_and_reads_the_configuration_through_its_own_methods",
    "council_store.record_frame: frame_rows(state.run_id, state.frame)": "test_framing_stores_these_rows_intentions_and_event_and_bumps_the_run_once",
    "council_store.record_frame: state.seats": "test_framing_stores_these_rows_intentions_and_event_and_bumps_the_run_once",
    "council_store.stored_rows: list(session.scalars(select(CouncilCell).where(CouncilCell.run_id == run_id).order_by(CouncilCell.seat_id, "
    "CouncilCell.round, CouncilCell.option_id, CouncilCell.criterion_id)))": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council_store.stored_rows: list(session.scalars(select(CouncilPosition).where(CouncilPosition.run_id == run_id).order_by(CouncilPosition.seat_id, "
    "CouncilPosition.round, CouncilPosition.rank)))": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council_store.stored_rows: list(session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run_id).order_by(CouncilQuote.id)))":
        "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council_store.decision_rows: rows": "test_an_owners_fail_eliminates_the_recommended_option_though_every_seat_said_pass",
    "council_store.owner_attestations: list(session.scalars(select(Event.payload).where(Event.run_id == run_id, Event.event_type == ATTESTED).order_by(Event.sequence)))":
        "test_a_mistaken_costs_complete_is_withdrawn_or_replaced_the_same_day",
    "council_store.owner_attestations: payloads": "test_a_mistaken_costs_complete_is_withdrawn_or_replaced_the_same_day",
    "council_store.owner_attestations: receipts": "test_a_mistaken_costs_complete_is_withdrawn_or_replaced_the_same_day",
    "council_store.standing: receipts": "test_a_mistaken_costs_complete_is_withdrawn_or_replaced_the_same_day",
    "council_store.standing: frame.option_ids": "test_an_owners_fail_eliminates_the_recommended_option_though_every_seat_said_pass",
    "council_store.standing: frame.criterion_ids": "test_an_owners_fail_eliminates_the_recommended_option_though_every_seat_said_pass",
    "council_store.standing: set(cells)": "test_an_owners_fail_eliminates_the_recommended_option_though_every_seat_said_pass",
    "council_store.standing: cells": "test_an_owners_fail_eliminates_the_recommended_option_though_every_seat_said_pass",
    "council_steps.minutes_request: checks": "test_the_clerks_request_takes_its_pinned_stage_and_each_mismatch_refuses_it_unsent",
    "council_steps.minutes_request: state.seats": "test_a_call_that_does_not_fit_its_model_fails_its_own_step_unsent_and_unpaid",
    "council_steps._timeout: steps": "test_an_openings_request_follows_its_pinned_stage_and_is_refused_as_its_docstring_says",
    "council_steps._salvage_record: dict(sorted(Counter((item.rule for item in kept.actions)).items()))":
        "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council_steps._salvage_record: sorted(Counter((item.rule for item in kept.actions)).items())":
        "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council_steps._salvage_record: kept.actions": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council_steps._salvage_record: list(kept.unsupported)": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council_steps._salvage_record: kept.not_assessed": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council_steps._salvage_record: list(pair)": "test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown",
    "council_steps.simulated_advisers: SEATS": "test_the_simulated_advisers_rank_defer_first_and_rate_each_cell_unknown_with_no_evidence",
    "read_adapters.read_council_report: ('id', 'run_id', 'version', 'event_cutoff')":
        "test_the_decision_route_reads_the_newest_version_and_the_reader_refuses_one_that_is_not_its_rows",
    "read_adapters.read_council_report: named": "test_each_exact_type_check_refuses_an_instance_of_a_subclass",
    "read_adapters.read_council_report: list(session.scalars(select(Step).where(Step.run_id == row.run_id, Step.id.in_(sorted(named)))))":
        "test_the_decision_reader_refuses_a_report_whose_named_contributions_do_not_verify",
    "read_adapters.read_council_report: sorted(named)": "test_the_decision_reader_refuses_a_report_whose_named_contributions_do_not_verify",
    "preflight.preflight: ('selected_parent_items', 'protocol', 'depth')": "test_legacy_command_hash_replays_after_new_optional_fields_are_added",
    "preflight.council_seat_error: seats": "test_preflight_the_request_builder_and_the_adapter_give_one_answer_for_each_seat",
}


def test_each_loop_of_the_council_code_names_a_test_that_runs_it_over_several_items():
    tests = {node.name for path in TEST_MODULES for node in ast.parse(path.read_text(encoding="utf-8")).body
             if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")}
    found = inventory()
    problems = [f"twice: {key}" for key in sorted({key for key in found if found.count(key) > 1})]
    problems += [f"no row: {key}" for key in found if key not in LOOPS] + [f"no loop: {key}" for key in LOOPS if key not in found]
    problems += [f"no such test: {key} -> {value}" for key, value in LOOPS.items() if not isinstance(value, Equivalent) and value not in tests]
    assert problems == []


def test_the_loop_inventory_finds_each_form_of_loop():
    source = '''
def outer(items, pairs):
    for item in items:
        pass
    a = [x for x in items]
    b = {x for x in items if x}
    c = {k: v for k, v in pairs}
    d = (x for x in items)
    e = list(items), tuple(items), set(items), frozenset(items), dict(pairs), sorted(items), zip(items, items)
    f = map(str, items), filter(None, items), reversed(items), enumerate(items), Counter(items), sum(items), min(items), max(items), any(items)
    g = all(items), next(items)
    h = list(x for x in items), list((1, 2)), list([1]), tuple({1}), len(items), dict(a=1), set(), min(1, 2), items.copy()
    for item in items:
        pass

    def inner(more):
        return [y for y in more]

    class Kept:
        def method(self, rows):
            return {row for row in rows}
    return inner


async def waiting(items):
    async for item in items:
        pass
'''
    assert loops(source, "m") == [
        "m.outer: items", "m.outer: items #2", "m.outer: items #3", "m.outer: pairs", "m.outer: items #4", "m.outer: list(items)", "m.outer: tuple(items)",
        "m.outer: set(items)", "m.outer: frozenset(items)", "m.outer: dict(pairs)", "m.outer: sorted(items)", "m.outer: zip(items, items)",
        "m.outer: map(str, items)", "m.outer: filter(None, items)", "m.outer: reversed(items)", "m.outer: enumerate(items)", "m.outer: Counter(items)",
        "m.outer: sum(items)", "m.outer: min(items)", "m.outer: max(items)", "m.outer: any(items)", "m.outer: all(items)", "m.outer: next(items)",
        "m.outer: items #5", "m.outer: items #6", "m.outer.inner: more", "m.outer.Kept.method: rows", "m.waiting: items"]
    assert loops(source, "m", {"outer.inner", "waiting"}) == ["m.outer.inner: more", "m.waiting: items"]
