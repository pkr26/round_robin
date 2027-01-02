"""The documented behaviour of orchestration/council.py, council_store.py, council_steps.py and api/council_views.py, and of
the council texts of the legacy modules the Council's executor joins (rd-7-quick-executor), as data, and the tests that
hold it to those texts and that code.

``BEHAVIOURS`` holds each behaviour that the docstrings and ``#:`` comments of the four modules state, and those of the
texts ``ONLY`` names in worker/tasks.py, reports/read_adapters.py, api/events.py, api/preflight.py,
orchestration/admission.py, schemas/application.py and providers/http.py, by name: where it is stated, its exact words and
the code that does it; ``TITLES`` the sentences that state none. ``DOCUMENT_BEHAVIOURS`` and ``DOCUMENT_TITLES`` do the
same for ``DOCUMENTS``: the list items and paragraphs of ADR 0029's sections (``SECTIONS``) and each sentence of another
doc that links ADR 0029 (``DOCS``). Each row states one claim, and a test names the rows it checks with ``pins``, here or
in another module of TEST_MODULES.
test_each_behaviour_is_quoted_from_its_text_and_pinned_and_each_word_of_those_texts_is_in_a_behaviour_or_a_title checks the
tables by the rules of backend/tests/council/documented.py ``problems``, and
test_each_sentence_this_item_adds_to_the_docs_is_a_text_the_table_reads checks that each link to ADR 0029 in docs/ and
README.md lies in a text of ``DOCS``. The tests below pin the rows that the other modules
do not, and test_each_public_call_refuses_each_hostile_value_with_its_own_error sweeps the shared table of hostile values
(simulator_support.py hostile_values) over each argument ``calls`` names: each argument of each public call of the three
orchestration modules, the Run and Step rows among them; PreflightRequest's protocol and depth; the mode, protocol,
depth and configuration of the preflight helpers of api/preflight.py; and the content api/events.py council_validity reads.
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import inspect
import itertools
import json
from pathlib import Path
import string
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest
from sqlalchemy import func, select

from backend.tests.council.documented import Behaviour, markdown_texts, pins, problems, quoted_texts, texts
from backend.tests.council.meeting_support import (advanced, application, brief, council_run_configuration, drain, frame_and_pack, live_configuration,  # noqa: F401
                                                   on_v1, registry, scripts, seed, start, steps, to_clerk)
from backend.tests.council.record_support import clerk_request, scripted
from backend.tests.council.simulator_support import hostile_values
from round_robin.api import council_views, events as events_module, preflight as preflight_module
from round_robin.configuration import Settings
from round_robin.database.council_models import CouncilCell, CouncilDecision, CouncilFrame, CouncilPosition, CouncilQuote, CouncilSeat
from round_robin.database.models import BudgetOperation, Event, Meeting, Outbox, ReportVersion, Run, Step, utcnow
from round_robin.deliberation.agenda import EvidencePack
from round_robin.deliberation.packets import NEUTRAL, SeatCard
from round_robin.deliberation.spec import SPECS, ProtocolSpec, SpecError, spec_document
from round_robin.domain.capacity import SIMULATED, CapacityModel
from round_robin.domain.frame import DEFER
from round_robin.orchestration import admission as admission_module, council, council_steps, council_store
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.council_store import CouncilRunState, CouncilStateError, SeatPlan
from round_robin.providers import http as http_module
from round_robin.providers.base import PROVIDERS, ProviderResult
from round_robin.providers.scripted_council import CouncilRequest, ScriptedCouncilProvider
from round_robin.reports import read_adapters as read_adapters_module
from round_robin.schemas import application as application_module
from round_robin.schemas.application import PreflightRequest
from round_robin.worker import tasks as tasks_module

HERE = Path(__file__).resolve().parent
#: The meetings of this module run council-quick-v1, whose rows they pin; the clerk's are in test_clerk_contract.py.
pytestmark = pytest.mark.usefixtures("on_v1")
QUICK, WITH_CLERK = SPECS["council-quick-v1"], SPECS["council-quick-v2"]
B = Behaviour
#: Each behaviour that the docstrings and ``#:`` comments of the four modules, and the texts ONLY names, state, by name.
BEHAVIOURS = {
    # orchestration/council.py
    "council-handoff": B("council", "orchestration/controller.py advance_run and finalize_run hand a council run (orchestration/council_store.py "
                                    "is_council) to ``advance`` and ``finalize``.", "council.advance"),
    "advance-admits": B("council", "``advance`` admits the run as advance_run does (orchestration/admission.py admit_run, which checks it with "
                                   "check_eligible first),", "council.advance"),
    "advance-action": B("council", "then takes the action ``next_action`` names:", "council._apply"),
    "frame-store": B("council", "- ``frame``: store the spec, the Frame's rows and the seats,", "council._frame"),
    "frame-spawn": B("council", "and spawn one opening step for each seat of the spec (stage opening, round 1, the seat's letter as its role slot), each "
                                "with its contract and its packet's SHA-256;", "council._frame"),
    "frame-refused": B("council", "or, when ``refusal`` names what the spec states that this executor does not apply, end the run failed with stop reason "
                                  "protocol_spec_unsupported;", "council._apply"),
    "wait-action": B("council", "- ``wait``: queue an execution again for each pending opening or clerk's step that has no execution intention pending or "
                                "published in the outbox;", "council._recover_intents"),
    "decide-verify": B("council", "- ``decide`` (C1): verify the quotes of each succeeded opening (deliberation/quotes.py),", "council._record_opening"),
    "decide-store": B("council", "store its cells, positions and quotes,", "council._record_opening"),
    "decide-compile": B("council", "compile the Board (``compile_board``),", "council._decide"),
    "decide-decision": B("council", "decide it (deliberation/decide.py) and store the decision as a decision record (decision/build.py build_record) whose hash the "
                                    "run's journal keeps;", "council._decide"),
    "decide-publish": B("council", "then ask the clerk, or else ``publish``;", "council._apply"),
    "minutes-action": B("council", "- ``minutes``: ask the clerk a second time, with the repair text of its first answer, or else ``publish``;", "council._ask_clerk"),
    "publish-store": B("council", "- ``publish``: store a report version of kind ``KIND``, sealed at publication (reports/integrity.py, ADR 0012),",
                       "council._publish"),
    "publish-validity": B("council", "which holds the stored record, the run's valuation date and the Frame's timezone among its values,", "council._publish"),
    "publish-minutes": B("council", "with the minutes (deliberation/minutes.py published),", "council._minutes"),
    "publish-end": B("council", "and end the run:", "council._end"),
    "publish-completed": B("council", "completed when each seat voted,", "council._outcome"),
    "publish-limited": B("council", "completed_with_limitations when a seat did not vote or too few did,", "council._outcome"),
    "publish-failed": B("council", "and failed when none did.", "council._outcome"),
    "clerk-step": B("council", "The clerk is asked by a step of stage minutes and role slot clerk (docs/adr/0030), on the vendor "
                               "orchestration/council_store.py clerk_vendor gives.", "council._ask_clerk"),
    "clerk-not-asked": B("council", "It is not asked when the spec has no minutes stage, when too few advisers voted, or when its packet cannot be built or would "
                                    "repeat the first one;", "council._ask_clerk"),
    "clerk-template": B("council", "the minutes are then the template, as they are when none of its answers is kept.", "council._minutes"),
    "publish-checks-record": B("council", "Before it publishes, ``publish`` checks the stored record (``stored_record``),", "council._publish"),
    "publish-checks-board": B("council", "that the Board compiled again and the steps used are the record's,", "council._publish"),
    "publish-checks-clerk": B("council", "and the seal of a kept clerk's answer and the record's hash in it;", "council._kept_minutes"),
    "publish-refuses": B("council", "otherwise it raises and publishes nothing.", "council._publish"),
    "cell-verified": B("council", "A cell's evidence is verified when one of its quotes verifies in its item,", "council._cell_evidence"),
    "cell-party": B("council", "its party then that of the first such item that may bind the cell's option (deliberation/agenda.py EvidenceItem.binds), "
                               "else of the first such item;", "council._cell_evidence"),
    "cell-calculation": B("council", "a calculation, neutral, when it quotes nothing, cites one and its criterion is not a must-have (docs/adr/0030);",
                          "council._rests_on_calculations"),
    "cell-unverified": B("council", "and otherwise unverified and unbound,", "council._cell_evidence"),
    "cell-marked": B("council", "which it also is when salvage marked it unsupported.", "council._cell_evidence"),
    "refusal-none": B("council.refusal", "What ``spec`` states that this executor does not apply, or None:", "council.refusal"),
    "refusal-depth": B("council.refusal", "a depth other than quick,", "council.refusal"),
    "refusal-stage": B("council.refusal", "a stage other than the opening and the minutes,", "council.refusal"),
    "refusal-pause": B("council.refusal", "an owner pause,", "council.refusal"),
    "refusal-repair": B("council.refusal", "an opening's repair or any failover,", "council.refusal"),
    "refusal-cap": B("council.refusal", "an output cap above providers/base.py MAX_OUTPUT_TOKENS_CEILING,", "council.refusal"),
    "refusal-ceiling": B("council.refusal", "or a time ceiling above its MAX_STAGE_TIMEOUT_SECONDS.", "council.refusal"),
    "refusal-type": B("council.refusal", "CouncilStateError when ``spec`` is not of exactly the type ProtocolSpec.", "council.refusal"),
    "next-action-frame": B("council.next_action", "The action for the state of a council run that has not ended (see the module's docstring): frame while "
                                                  "its frame rows are not stored,", "council.next_action"),
    "next-action-wait": B("council.next_action", "wait while an opening or a clerk's step has not settled,", "council.next_action"),
    "next-action-decide": B("council.next_action", "decide while no decision is stored,", "council.next_action"),
    "next-action-minutes": B("council.next_action", "minutes when the clerk's last answer was not kept and its stage has a repair left,", "council.next_action"),
    "next-action-publish": B("council.next_action", "and otherwise publish.", "council.next_action"),
    "next-action-type": B("council.next_action", "CouncilStateError when ``state`` is not of exactly the type CouncilRunState.", "council.next_action"),
    "board-compile-rows": B("council.compile_board", "The Board of the run's stored cells and positions,", "council.compile_board"),
    "board-compile-openings": B("council.compile_board", "with each succeeded opening's statement and known unknowns", "council._unknowns"),
    "board-compile-attestations": B("council.compile_board", "and the owner's standing attestations (orchestration/council_store.py ``standing``),", "council._attestations"),
    "board-compile-costs": B("council.compile_board", "one that an option's costs are complete as a pass on its budget.", "council._attestations"),
    "board-checks-packet": B("council.compile_board", "Each succeeded opening is first checked against its seat's packet (CouncilStateError)",
                             "council._opening_steps"),
    "board-checks-seal": B("council.compile_board", "and its contribution's seal (reports/integrity.py IntegrityFailure);", "council._opening_steps"),
    "board-type": B("council.compile_board", "CouncilStateError when ``state`` is not of exactly the type CouncilRunState.", "council.compile_board"),
    "board-view": B("council.board_view", "The run's Board as JSON (``compile_board``), its hash, and whether a decision is stored and the Board hash the newest "
                                          "one recorded;", "council.board_view"),
    "board-view-type": B("council.board_view", "CouncilStateError when ``state`` is not of exactly the type CouncilRunState.", "council.board_view"),
    "stored-record": B("council.stored_record", "The run's newest stored decision record.", "council.stored_record"),
    "stored-record-text": B("council.stored_record", "CouncilStateError unless the stored text is a decision record,", "council.stored_record"),
    "stored-record-columns": B("council.stored_record", "its row's other columns are those the record gives, its hash among them,", "council._columns"),
    "stored-record-journal": B("council.stored_record", "and the hashes of the run's stored decisions, by version, are those of its ``decision.recorded`` events, in "
                                                        "order.", "council.stored_record"),
    "clerk-repair": B("council.clerk_repair", "The repair text that the clerk's request of round ``number`` carries: none in the first, and in the next what was "
                                              "refused in the answer of the round before,", "council.clerk_repair"),
    "clerk-repair-empty": B("council.clerk_repair", "or nothing when checking that answer raised an error.", "council.clerk_repair"),
    "finalize-scope": B("council.finalize", "End a council run that has not ended and whose meeting exists and is not deleted;", "council.finalize"),
    "finalize-skips": B("council.finalize", "its unsettled steps are skipped.", "council._skip_unsettled"),
    "finalize-ledger": B("council.finalize", "When orchestration/budget.py checked_finish_hold or validate_run_ledger refuses its ledger, it ends failed "
                                             "(cancelled when its owner asked to stop) with stop reason ledger_integrity_failed,", "council.finalize"),
    "finalize-ledger-holds": B("council.finalize", "and releases none of its holds.", "council.finalize"),
    "finalize-release": B("council.finalize", "Otherwise its unused finish money is released and it ends:", "council.finalize"),
    "finalize-cancel": B("council.finalize", "cancelled with no report when its owner asked to stop;", "council.finalize"),
    "finalize-unpinned": B("council.finalize", "failed with no decision when its pin names no released spec or its meeting was not framed;",
                           "council.finalize"),
    "finalize-decides": B("council.finalize", "and otherwise with its decision, stored or else computed from the openings that succeeded, published without asking the "
                                              "clerk,", "council.finalize"),
    "finalize-reason": B("council.finalize", "with stop reason ``reason`` (protocol_complete when None),", "council.finalize"),
    "finalize-status-voters": B("council.finalize", "completed_with_limitations when a seat voted and failed when none did.", "council._outcome"),
    "finalize-status": B("council.finalize", "``status`` is taken for finalize_run's signature and not read.", "council.finalize"),
    "advance-steps": B("council.advance", "Admit a council run, then take its next action (see the module's docstring);", "council.advance"),
    "advance-stop": B("council.advance", "``finalize`` a run whose owner asked to stop,", "council.advance"),
    "advance-ended": B("council.advance", "and leave as it is a run that has ended or awaits its owner's input.", "council.advance"),
    "advance-denial": B("council.advance", "A denial (BudgetDenied) ends the run through ``finalize`` with the denial as its reason,", "council.advance"),
    "advance-pause": B("council.advance", "but a pause (orchestration/admission.py PAUSES) leaves it waiting.", "council.advance"),
    "kind": B("council.KIND", "The kind of a council report version.", "council.KIND"),
    "settled": B("council.SETTLED", "The statuses of a step that has settled.", "council.SETTLED"),
    "not-kept": B("council.NOT_KEPT", "The error code of a step whose answer arrived but was not kept (worker/tasks.py).", "council.NOT_KEPT"),
    "recorded-no-clerk": B("council.RECORDED", "The journal event of a stored decision, and why a report's minutes are the template when no clerk was asked.",
                           "council.RECORDED"),
    # orchestration/council_store.py
    "one-reader": B("council_store", "CouncilRunState is the one reader of a council run's configuration in domain/, deliberation/, decision/ and "
                                     "orchestration/council*.py:", "council_store.CouncilRunState"),
    "one-reader-reads": B("council_store", "``load`` reads the run's pin (deliberation/spec.py pinned_spec), the manifest of its files and, through "
                                           "``seat_plans``, its seats' models and what each can take (domain/capacity.py configured) there, ``simulated_run`` "
                                           "its mode and ``pinned`` its pin.", "council_store.CouncilRunState.load"),
    "state-frame": B("council_store", "The Frame is built from the run's frozen brief (domain/frame.py frame_from_brief),", "council_store.CouncilRunState.load"),
    "state-pack": B("council_store", "the evidence pack from the Frame and the run's files (``run_documents``) on the run's valuation date (``valuation_date``),",
                    "council_store.CouncilRunState.load"),
    "state-rest": B("council_store", "and the rest from the council tables and the run's opening and clerk's steps.", "council_store.CouncilRunState.load"),
    "state-error": B("council_store.CouncilStateError", "A council run's stored state that does not fit its pin or its frozen brief, or an argument of a "
                                                        "council module of another type than it takes.", "council_store.CouncilStateError"),
    "refusing": B("council_store.refusing", "``call``, raising CouncilStateError, from the error, in place of any other Exception raised inside it.",
                  "council_store.refusing"),
    "checked-row-takes": B("council_store.checked_row", "``value`` when it is of exactly the type ``kind`` and SQLAlchemy holds its instance state, as for "
                                                        "a row loaded from the database or one made with ``kind(...)``;", "council_store.checked_row"),
    "checked-row-refuses": B("council_store.checked_row", "CouncilStateError otherwise.", "council_store.checked_row"),
    "is-council": B("council_store.is_council", "Whether ``configuration`` is a dict, of exactly that type, holding the key ``protocol_version``: a "
                                                "council run's.", "council_store.is_council"),
    "seat-plan": B("council_store.SeatPlan", "A seat of the run: its letter and lens card, from the spec, the vendor and model it sits on, and what a call of "
                                             "that model can take.", "council_store.SeatPlan"),
    "seat-plan-letter": B("council_store.SeatPlan", "CouncilStateError unless the letter is a seat's (A to E),", "council_store.SeatPlan"),
    "seat-plan-card": B("council_store.SeatPlan", "the card a SeatCard,", "council_store.SeatPlan"),
    "seat-plan-vendor": B("council_store.SeatPlan", "the vendor one of providers/base.py PROVIDERS,", "council_store.SeatPlan"),
    "seat-plan-model": B("council_store.SeatPlan", "the model text of 1 to 120 characters with no NUL character or surrogate code point (the seats "
                                                   "table's limit)", "council_store.SeatPlan"),
    "seat-plan-capacity": B("council_store.SeatPlan", "and the capacity a CapacityModel,", "council_store.SeatPlan"),
    "seat-plan-exact": B("council_store.SeatPlan", "each of exactly its type.", "council_store.SeatPlan"),
    "max-model": B("council_store.MAX_MODEL", "The longest model name a seat holds: the seats table's (database/council_models.py CouncilSeat.model).",
                   "council_store.MAX_MODEL"),
    "valuation-date": B("council_store.valuation_date", "The day, in the Frame's timezone, of the run's first admission, or of its creation while it has "
                                                        "none.", "council_store.valuation_date"),
    "valuation-type": B("council_store.valuation_date", "CouncilStateError unless ``run`` is a Run row (``checked_row``) and ``frame`` a Frame.",
                        "council_store.valuation_date"),
    "frame-rows": B("council_store.frame_rows", "The rows of ``frames``, ``frame_options`` and ``frame_criteria`` that hold ``frame`` for the run "
                                                "``run_id``.", "council_store.frame_rows"),
    "frame-rows-type": B("council_store.frame_rows", "CouncilStateError unless ``run_id`` is a str and ``frame`` a Frame.", "council_store.frame_rows"),
    "run-state": B("council_store.CouncilRunState", "A council run's state (see the module's docstring): its ID, spec, Frame, evidence pack, valuation "
                                                    "date, whether it is simulated, its seats, its opening steps by letter, whether its frame rows and its "
                                                    "decision are stored, and its clerk's steps by round.", "council_store.CouncilRunState"),
    "run-state-type": B("council_store.CouncilRunState", "CouncilStateError when a field is not of exactly its type (the steps a tuple).",
                        "council_store.CouncilRunState"),
    "simulated-run": B("council_store.CouncilRunState.simulated_run", "Whether the run's configuration sets its mode to simulated, or sets none.",
                       "council_store.CouncilRunState.simulated_run"),
    "simulated-run-type": B("council_store.CouncilRunState.simulated_run", "CouncilStateError unless ``run`` is a Run row (``checked_row``) whose "
                                                                           "configuration is a dict.", "council_store.CouncilRunState.simulated_run"),
    "pinned": B("council_store.CouncilRunState.pinned", "Whether the run's configuration pins a released spec exactly (deliberation/spec.py verify_spec).",
                "council_store.CouncilRunState.pinned"),
    "pinned-type": B("council_store.CouncilRunState.pinned", "CouncilStateError unless ``run`` is a Run row (``checked_row``).",
                     "council_store.CouncilRunState.pinned"),
    "seat-plans": B("council_store.CouncilRunState.seat_plans", "The seats of ``spec`` under ``configuration``: seat i of the spec (from 0) sits on "
                                                                "PROVIDERS[i % 3] with the model the configuration names for it,",
                    "council_store.CouncilRunState.seat_plans"),
    "seat-plans-capacity": B("council_store.CouncilRunState.seat_plans", "and the capacity it states for that model (domain/capacity.py configured).",
                             "council_store.CouncilRunState.seat_plans"),
    "seat-plans-type": B("council_store.CouncilRunState.seat_plans", "CouncilStateError unless ``spec`` is a ProtocolSpec and ``configuration`` a dict, "
                                                                     "each of exactly its type;", "council_store.CouncilRunState.seat_plans"),
    "seat-plans-model": B("council_store.CouncilRunState.seat_plans", "when the configuration names no model or no capacity a SeatPlan takes for a seat;",
                          "council_store.CouncilRunState.seat_plans"),
    "seat-plans-card": B("council_store.CouncilRunState.seat_plans", "or when a seat's card does not hash to the spec's pin.",
                         "council_store.CouncilRunState.seat_plans"),
    "load-seats": B("council_store.CouncilRunState.load", "its seats those ``seat_plans`` gives for its spec under its configuration.",
                    "council_store.CouncilRunState.load"),
    "load-refuses-pin": B("council_store.CouncilRunState.load", "A ValueError when the run's pin names no released spec (SpecError),",
                          "council_store.CouncilRunState.load"),
    "load-refuses-brief": B("council_store.CouncilRunState.load", "its brief has no Frame or evidence pack,", "council_store.CouncilRunState.load"),
    "load-refuses-row": B("council_store.CouncilRunState.load", "or (CouncilStateError) ``run`` is not a Run row (``checked_row``),",
                          "council_store.CouncilRunState.load"),
    "load-refuses-files": B("council_store.CouncilRunState.load", "``run_documents`` refuses its files,", "council_store.run_documents"),
    "load-refuses-seats": B("council_store.CouncilRunState.load", "``seat_plans`` refuses its spec and configuration,",
                            "council_store.CouncilRunState.load"),
    "load-refuses-frame": B("council_store.CouncilRunState.load", "its stored frame rows are not the Frame's,", "council_store.CouncilRunState.load"),
    "load-refuses-undecodable": B("council_store.CouncilRunState.load", "or one of its stored frame, option, criterion and decision rows does not decode "
                                                                        "(UNDECODABLE).", "council_store._decoded"),
    "run-documents": B("council_store.run_documents", "The passages (deliberation/agenda.py ``passages``) of the files a run is given: those that ``selected``, "
                                                      "the selection of its brief, names.", "council_store.run_documents"),
    "run-documents-manifest": B("council_store.run_documents", "``manifest`` is what the run's preflight froze of them, and None stands for an empty one.",
                                "council_store.run_documents"),
    "run-documents-refused": B("council_store.run_documents", "CouncilStateError unless the manifest names exactly the selected files, in their order, and each is a "
                                                              "ready upload of this meeting and owner, shared with each of PROVIDERS, whose text and row both hold "
                                                              "the SHA-256 that the manifest gives.", "council_store._file"),
    "run-documents-database": B("council_store.run_documents", "A database error is raised as it is.", "council_store.run_documents"),
    "file-row": B("council_store._file", "The name and text of the file that ``entry`` of a manifest names, or None unless its row is one the run may read.",
                  "council_store._file"),
    "seat-lookup": B("council_store.CouncilRunState.seat", "The seat with this letter; CouncilStateError when the run has none.",
                     "council_store.CouncilRunState.seat"),
    "clerk-vendor": B("council_store.clerk_vendor", "The vendor the clerk sits on, so that the vendors take turns from one run to the next: counting through "
                                                    "PROVIDERS from the SHA-256 of the run's ID, the first one whose seat's opening succeeded.",
                      "council_store.clerk_vendor"),
    "clerk-vendor-type": B("council_store.clerk_vendor", "CouncilStateError unless ``state`` is a CouncilRunState in which one did.", "council_store.clerk_vendor"),
    "record-frame": B("council_store.record_frame", "Store the run's frame rows and its seats, each seat with assignment seed 0 and duty seat.",
                      "council_store.record_frame"),
    "stored-rows": B("council_store.stored_rows", "The run's cells by seat, round, option and criterion, its positions by seat, round and rank, and its "
                                                  "quotes by ID;", "council_store.stored_rows"),
    "stored-rows-undecodable": B("council_store.stored_rows", "CouncilStateError when one of those stored rows does not decode (UNDECODABLE).",
                                 "council_store._decoded"),
    "decision-rows": B("council_store.decision_rows", "The run's newest stored decision, or None while it has none, and the record hash of each of its decisions by "
                                                      "version;", "council_store.decision_rows"),
    "decision-rows-undecodable": B("council_store.decision_rows", "CouncilStateError when one of those stored values does not decode (UNDECODABLE).",
                                   "council_store._decoded"),
    "owner-attestations": B("council_store.owner_attestations", "The receipts of the run's attestations, in the order its journal holds them;",
                            "council_store.owner_attestations"),
    "owner-attestations-refused": B("council_store.owner_attestations", "CouncilStateError when one of those events does not decode, holds no receipt, or holds another "
                                                                        "run's.", "council_store.owner_attestations"),
    "standing": B("council_store.standing", "The attestation that stands on each cell of ``frame``, in the Frame's order: the newest of ``receipts`` on that cell, unless "
                                            "it takes the verdict back (``unknown``).", "council_store.standing"),
    "standing-costs": B("council_store.standing", "One of an option's costs is on its budget.", "council_store._cell"),
    "standing-no-cell": B("council_store.standing", "CouncilStateError when a receipt names no cell of the Frame.", "council_store.standing"),
    "attested-event": B("council_store.ATTESTED", "The journal event of an owner's attestation, which holds its receipt.", "council_store.ATTESTED"),
    "undecodable": B("council_store.UNDECODABLE", "The errors that this module's reads of the council tables refuse as a stored value that does not decode "
                                                  "(CouncilStateError): ValueError, TypeError and RecursionError,", "council_store.UNDECODABLE"),
    "undecodable-cases": B("council_store.UNDECODABLE", "as a read raises them for text that is not JSON in a JSON column, a number in a date-and-time "
                                                        "column on SQLite, and JSON nested deeper than Python's JSON reader reads.", "council_store.UNDECODABLE"),
    "opening-stage": B("council_store.OPENING", "The stages of the openings and of the clerk's minutes, as their steps name them.", "council_store.OPENING"),
    "pin-key": B("council_store.PIN_KEY", "The configuration key that makes a run a council run.", "council_store.PIN_KEY"),
    # orchestration/council_steps.py
    "request": B("council_steps", "- ``opening_request`` builds an opening step's CouncilRequest (providers/scripted_council.py) from the run's state: the "
                                  "seat's card, the pinned stage's output cap and effort,", "council_steps.opening_request"),
    "request-timeout": B("council_steps", "and a timeout that is the least of the stage's time ceiling and the spec's active time left after ``margin``.",
                         "council_steps.opening_request"),
    "request-packet": B("council_steps", "BudgetDenied when the packet is not the one the step was spawned with,", "council_steps.opening_request"),
    "request-contract": B("council_steps", "or the request's contract's schema does not hash to the stage's pin (invalid_frozen_inputs);",
                          "council_steps.opening_request"),
    "request-calls": B("council_steps", "when the run's openings have made the stage's calls already (step_call_limit);", "council_steps.opening_request"),
    "request-floor": B("council_steps", "when the timeout would be under ``floor`` (deadline_infeasible);", "council_steps.opening_request"),
    "request-clock": B("council_steps", "or when the run's active clock started more than a second after now (clock_regression, orchestration/budget.py "
                                        "active_elapsed).", "council_steps.opening_request"),
    "request-fits": B("council_steps", "ProviderFailure, not sent, when the call does not fit what the seat's model can take (deliberation/packets.py ``unfit``, "
                                       "which preflight and the adapter ask too): reasoning_effort_unsupported for the effort, and context_limit for any other "
                                       "limit.", "council_steps._sendable"),
    "minutes-request-fits": B("council_steps", "Its call must fit the model of its vendor's seat.", "council_steps.minutes_request"),
    "minutes-request": B("council_steps", "- ``minutes_request`` builds a clerk's step's CouncilRequest in the same way, its calls counted over both rounds against "
                                          "the stage's calls and repairs, from the stored decision record (orchestration/council.py stored_record).",
                         "council_steps.minutes_request"),
    "minutes-refuses": B("council_steps", "It computes the decision again from the Board and refuses, with the log naming what differs, a decision whose outcome or "
                                          "wording is not the record's, a vendor that is not the step's and a packet that is not the one the step was spawned with "
                                          "(invalid_frozen_inputs).", "council_steps.minutes_request"),
    "kept": B("council_steps", "- ``kept_opening`` salvages the answer's text in the request's scope (deliberation/salvage.py), whatever adapter wrote it,",
              "council_steps.kept_opening"),
    "kept-records": B("council_steps", "and gives the contribution's record, or None when salvage keeps no opening, and the salvage's record.",
                      "council_steps.kept_opening"),
    "kept-minutes": B("council_steps", "``kept_minutes`` does the same with the minutes, which deliberation/minutes.py ``judged`` must also let stand;",
                      "council_steps.kept_minutes"),
    "kept-minutes-record": B("council_steps", "their record holds what the clerk chose and the decision record's hash, and none of the clerk's text but what the salvage's "
                                              "record quotes.", "council_steps.kept_minutes"),
    "simulated-advisers": B("council_steps", "- ``simulated_advisers`` is the adapter a simulated council run's steps are sent to when no adapter is "
                                             "given:", "council_steps.simulated_advisers"),
    "simulated-advisers-defer": B("council_steps", "each seat ranks DEFER first and rates each option on each criterion unknown, citing nothing in "
                                                   "those cells (deliberation/simulator.py's oracle persona with the truth DEFERRING),", "council_steps.DEFERRING"),
    "simulated-advisers-outcome": B("council_steps", "so such a meeting recommends no option (deliberation/vote.py rules 2 to 4);",
                                    "council_steps.simulated_advisers"),
    "simulated-clerk": B("council_steps", "and its clerk copies the first sentences of each list.", "council_steps.simulated_advisers"),
    "request-type": B("council_steps.opening_request", "CouncilStateError unless ``state`` is a CouncilRunState, ``run`` a Run row and ``step`` a Step "
                                                       "row (orchestration/council_store.py checked_row), and ``margin`` a number from 0 and ``floor`` one "
                                                       "above 0, each an int or a float, neither above deliberation/spec.py MAX_ACTIVE_SECONDS.",
                      "council_steps.opening_request"),
    "minutes-request-type": B("council_steps.minutes_request", "The request of a clerk's step (see the module's docstring), for the arguments ``opening_request`` "
                                                               "takes.", "council_steps.minutes_request"),
    "kept-minutes-type": B("council_steps.kept_minutes", "CouncilStateError unless ``request`` is a CouncilRequest with a clerk's packet and ``result`` a "
                                                         "ProviderResult, each of exactly its type.", "council_steps.kept_minutes"),
    "kept-empty": B("council_steps.kept_opening", "The contribution's record and the salvage's record of an answer (see the module's docstring): an answer "
                                                  "whose text is not of exactly the type str is salvaged as empty text.", "council_steps.kept_opening"),
    "kept-type": B("council_steps.kept_opening", "CouncilStateError unless ``request`` is a CouncilRequest and ``result`` a ProviderResult, each of "
                                                 "exactly its type.", "council_steps.kept_opening"),
    "deferring": B("council_steps.DEFERRING", "The truth of a simulated adviser: it ranks DEFER first and holds no reading.", "council_steps.DEFERRING"),
    # api/council_views.py
    "decision-route": B("council_views", "``GET /api/runs/{run_id}/decision`` gives the run's newest report version as it was published,",
                        "council_views.decision"),
    "decision-route-checks": B("council_views", "its seal and the contributions it rests on checked first (reports/read_adapters.py read_council_report),",
                               "council_views.decision"),
    "decision-route-current": B("council_views", "and finds that version as ``GET /api/runs/{run_id}/report`` does (api/events.py current_report_row).",
                                "council_views.decision"),
    "board-route": B("council_views", "``GET /api/runs/{run_id}/board`` gives orchestration/council.py ``board_view``.", "council_views.board"),
    "route-refusals-404": B("council_views", "Each answers 404 for a run the caller does not own and for one that is not a council run,",
                            "council_views._council_run"),
    "route-refusals-503": B("council_views", "and 503 when what it reads after the run and its meeting does not decode or fails a check made in reading it.", "council_views.board"),
    # worker/tasks.py
    "skipped-stages": B("tasks.SKIPPED_STAGES", "The stages whose calls a denial in PROPOSAL_SKIP_DENIALS skips: the legacy proposals and the Council's "
                                                "openings (orchestration/council.py), each a parallel wave of independent calls.", "tasks.SKIPPED_STAGES"),
    "optional-stages": B("tasks.OPTIONAL_STAGES", "The stages whose calls any denial but a pause (PAUSES) skips while their run is running: the council clerk's minutes, "
                                                  "which are asked for once the decision is stored (docs/adr/0030).", "tasks.OPTIONAL_STAGES"),
    "optional-stages-end": B("tasks.OPTIONAL_STAGES", "The advance that follows ends the run when the denial holds for all of it.", "tasks.OPTIONAL_STAGES"),
    "claim-adapter": B("tasks.council_claim", "The adapter and the request of a council run's step (orchestration/council_steps.py opening_request, and "
                                              "minutes_request for the clerk's): the given adapter registry's, else the simulated advisers for a simulated run and "
                                              "the configured adapter for a live one.", "tasks.council_claim"),
    "claim-refused": B("tasks.council_claim", "An opening whose state's load raises a ValueError, or that the state does not plan (its seat letter names no seat "
                                              "of the state, or its provider is not that seat's vendor), is BudgetDenied invalid_frozen_inputs,",
                       "tasks._opening_claim"),
    "clerk-claim-error": B("tasks.council_claim", "and so is a clerk's step at any error that has no path of its own, which is logged by its type;", "tasks._clerk_claim"),
    "claim-floor": B("tasks.council_claim", "a task with less than the stage's sending floor left is TaskTimeExhausted,", "tasks.council_claim"),
    "claim-timeout": B("tasks.council_claim", "and the request's timeout is at most the task's own time left.", "tasks.council_claim"),
    "receipt-record": B("tasks.council_receipt", "The record a council answer commits and the salvage's record, the first None when the answer is not kept "
                                                 "(orchestration/council_steps.py kept_opening, and kept_minutes for the clerk's).", "tasks.council_receipt"),
    "receipt-error": B("tasks.council_receipt", "An Exception raised there is logged by its type and counts as an answer not kept, with an empty salvage record, so an "
                                                "error in salvage fails the step and not the receipt of the paid call.", "tasks.council_receipt"),
    "fail-opening": B("tasks._fail_council_opening", "Fail a council run's step whose call failed, an opening or the clerk's, and return the advance its run needs.",
                      "tasks._fail_council_opening"),
    "fail-opening-once": B("tasks._fail_council_opening", "The call is not sent again and moves to no other provider, even when its failure shows it was never sent "
                                                          "(the released specs state one call per seat, and orchestration/council.py refusal refuses a spec that "
                                                          "states an opening's repair or a failover);", "tasks._fail_council_opening"),
    "fail-opening-configuration": B("tasks._fail_council_opening", "nothing is saved in the run's configuration.", "tasks._fail_council_opening"),
    "fail-opening-seat": B("tasks._fail_council_opening", "An opening's seat is left out of the decision;", "tasks._fail_council_opening"),
    "fail-opening-clerk": B("tasks._fail_council_opening", "a clerk's answer that was not kept may be asked for once more, by a step of its own.",
                            "tasks._fail_council_opening"),
    # reports/read_adapters.py
    "council-reader": B("read_adapters.read_council_report", "Read a council run's saved report version (orchestration/council.py KIND) as it was "
                                                             "published, or raise UnreadableReport:", "read_adapters.read_council_report"),
    "council-reader-checks": B("read_adapters.read_council_report", "its seal and the contributions committed by its cutoff are checked first "
                                                                    "(verify_saved_report),", "read_adapters.read_council_report"),
    "council-reader-identity": B("read_adapters.read_council_report", "then its kind and its identity, version and cutoff against its row,",
                                 "read_adapters.read_council_report"),
    "council-reader-contributions": B("read_adapters.read_council_report", "and then each contribution that its computed_from_step_ids names, a list of "
                                                                           "distinct step IDs of the run, against the run's journal (reports/integrity.py "
                                                                           "verify_contributions);", "read_adapters.read_council_report"),
    "council-reader-log": B("read_adapters.read_council_report", "the log names the report, the run and why, when one of them does not verify.",
                            "read_adapters.read_council_report"),
    # api/events.py
    "council-run": B("events.council_run", "Whether ``run`` is a council run (orchestration/council_store.py is_council).", "events.council_run"),
    "council-run-view": B("events.council_run", "For one, the run view reads its newest report version with reports/read_adapters.py read_council_report,",
                          "events._report_readiness"),
    "council-run-snapshot": B("events.council_run", "the snapshot holds no report,", "events.snapshot"),
    "council-run-reports": B("events.council_run", "and GET /api/runs/{run_id}/report and GET /api/runs/{run_id}/reports/{version} answer 409 "
                                                   "council_report.", "events.current_report"),
    "certified-values": B("events.CERTIFIED", "The readiness values the run view reports only while the report's validity date has not passed in its timezone "
                                              "(docs/adr/0018).", "events.CERTIFIED"),
    "council-validity": B("events.council_validity", "The readiness, valuation timezone and decision_valid_through of a council report's content "
                                                     "(orchestration/council.py ``publish``):", "events.council_validity"),
    "council-validity-readiness": B("events.council_validity", "a readiness that schemas/reports.py Readiness names,", "events.council_validity"),
    "council-validity-zone": B("events.council_validity", "a timezone of at most domain/frame.py MAX_TIMEZONE characters that zoneinfo loads,",
                               "events.council_validity"),
    "council-validity-date": B("events.council_validity", "and a decision_valid_through that is None or an ISO date in its canonical form,",
                               "events.council_validity"),
    "council-validity-exact": B("events.council_validity", "each text of exactly the type str;", "events.council_validity"),
    "council-validity-refused": B("events.council_validity", "(None, None, None) when the content or its decision is not of exactly the type dict, or one "
                                                             "of them is not so.", "events.council_validity"),
    "certified": B("events._certified", "The readiness the run view reports for a report of ``readiness``:", "events._certified"),
    "certified-zone": B("events._certified", "None when that is one of CERTIFIED and the report names no timezone (``zone``)", "events._certified"),
    "certified-expiry": B("events._certified", "or its validity date (``expiry``, ISO text) is before today in that timezone,", "events._certified"),
    "certified-kept": B("events._certified", "and ``readiness`` otherwise.", "events._certified"),
    "report-readiness": B("events._report_readiness", "The readiness the run view reports for ``report``, the run's newest report version or None "
                                                      "(``latest_report``):", "events.run_view"),
    "report-readiness-none": B("events._report_readiness", "None for None;", "events._report_readiness"),
    "report-readiness-council": B("events._report_readiness", "the readiness that reports/read_adapters.py read_council_report and ``council_validity`` "
                                                              "read for a council run,", "events._report_readiness"),
    "report-readiness-legacy": B("events._report_readiness", "and read_runtime_report for any other,", "events._report_readiness"),
    "report-readiness-unreadable": B("events._report_readiness", "None when that read raises UnreadableReport;", "events._report_readiness"),
    "report-readiness-certified": B("events._report_readiness", "then ``_certified``'s, with the report's timezone and validity date "
                                                                "(decision_valid_through for a council report, evidence_valid_through otherwise).",
                                    "events._report_readiness"),
    "current-report-row": B("events.current_report_row", "The run's newest report version, for a read of its current report (``latest_report``):",
                            "events.current_report_row"),
    "current-report-ledger": B("events.current_report_row", "503 ledger_integrity_failed when its ledger does not verify,", "events.current_report_row"),
    "current-report-saved-state": B("events.current_report_row", "else 503 saved_state_integrity_failed when its saved state is flagged unreadable,",
                                    "events.current_report_row"),
    "current-report-pending": B("events.current_report_row", "and else 404 report_pending when it has none.", "events.current_report_row"),
    # api/preflight.py
    "modes": B("preflight.MODES", "The modes a run is preflighted in (schemas/application.py PreflightRequest).", "preflight.MODES"),
    "council-configuration": B("preflight.council_configuration", "A council run's configuration: run_configuration's, with its protocol named by the "
                                                                  "current spec of ``depth`` (deliberation/spec.py current_spec) and that spec's pin "
                                                                  "added.", "preflight.council_configuration"),
    "council-configuration-refused": B("preflight.council_configuration", "SpecError for a mode other than those of ``MODES``, or a depth with no current "
                                                                          "spec.", "preflight.council_configuration"),
    "configuration-for": B("preflight.configuration_for", "The configuration a run of ``protocol`` freezes: council_configuration's for council-v1 and "
                                                          "run_configuration's for None.", "preflight.configuration_for"),
    "configuration-for-refused": B("preflight.configuration_for", "SpecError for another protocol, or a mode other than those of ``MODES``.",
                                   "preflight.configuration_for"),
    "pinned-depth": B("preflight.pinned_depth", "The depth of the spec a council preflight's configuration pins;", "preflight.pinned_depth"),
    "pinned-depth-stale": B("preflight.pinned_depth", "preflight_stale when it pins no released spec.", "preflight.pinned_depth"),
    "input-error": B("preflight.council_input_error", "The first reason a draft does not start a council meeting under ``configuration`` with ``documents``, the "
                                                      "passages of its files, as a (code, message) pair, or None:", "preflight.council_input_error"),
    "input-error-spec": B("preflight.council_input_error", "the configuration pins no released spec, or one the Council's executor refuses "
                                                           "(orchestration/council.py refusal), both protocol_spec_unsupported;",
                          "preflight.council_input_error"),
    "input-error-seats": B("preflight.council_input_error", "orchestration/council_store.py CouncilRunState.seat_plans refuses that spec under the "
                                                           "configuration, as it does a model name longer than a seat holds (council_seat_unsupported);",
                           "preflight.council_input_error"),
    "input-error-inputs": B("preflight.council_input_error", "the draft reuses a parent's items, or follows up an earlier meeting (council_input_unsupported);",
                            "preflight.council_input_error"),
    "input-error-brief": B("preflight.council_input_error", "its brief has no Frame (domain/frame.py frame_from_brief), or its Frame's evidence pack "
                                                            "fails to build (council_brief_unsupported);", "preflight.council_input_error"),
    "input-error-evidence": B("preflight.council_input_error", "its evidence passes a limit (deliberation/agenda.py evidence_excess, council_evidence_limit);",
                              "preflight.council_input_error"),
    "input-error-seats-fit": B("preflight.council_input_error", "or ``council_seat_error`` gives one.", "preflight.council_seat_error"),
    "seat-error": B("preflight.council_seat_error", "The first of ``seats`` whose model cannot take its opening on ``frame`` and ``pack`` at the cap and effort that "
                                                    "``spec`` pins (deliberation/packets.py unfit, which the worker's request builder and the vendor's adapter ask "
                                                    "again), as a (code, message) pair, or None:", "preflight.council_seat_error"),
    "seat-error-limits": B("preflight.council_seat_error", "council_seat_unsupported for the effort, and council_context_limit for the context window.",
                           "preflight.council_seat_error"),
    "preflight-error": B("preflight.council_preflight_error", "What ``council_input_error`` gives for the draft with the files that ``manifest`` names, read as its run "
                                                              "will read them (orchestration/council_store.py run_documents),", "preflight.council_preflight_error"),
    "preflight-error-hash": B("preflight.council_preflight_error", "or input_hash_invalid when one no longer holds the text it was saved with.",
                              "preflight.council_preflight_error"),
    # orchestration/admission.py
    "admission-retry": B("admission.ADMISSION_RETRY", "The delay of the advance that orchestration/controller.py advance_run and orchestration/council.py "
                                                      "advance queue for a run that admission could not take yet;", "admission.ADMISSION_RETRY"),
    "admission-retry-kept": B("admission.ADMISSION_RETRY", "when the outbox already holds a pending or published advance of the run, "
                                                           "database/services.py enqueue keeps that one instead.", "admission.ADMISSION_RETRY"),
    # schemas/application.py
    "preflight-pair": B("application.protocol", "The Council's protocol and depth (api/preflight.py council_configuration); both or neither, and neither "
                                                "for the legacy meeting.", "application.PreflightRequest.council_pair"),
    # providers/http.py
    "council-payload": B("http.HTTPProvider._council_payload", "A council request's call: the packet's instructions as the instructions, its context and "
                                                               "task as the one user message, and its contract's schema (deliberation/schemas.py) through "
                                                               "the vendor's keyword allowlist, in the request layout of this adapter's legacy calls "
                                                               "(``_body``).", "http.HTTPProvider._council_payload"),
    "council-fit": B("http.HTTPProvider._check_council_fit", "Refuse a council request that the configured model cannot take, before it is sent:",
                     "http.HTTPProvider._check_council_fit"),
    "council-fit-rule": B("http.HTTPProvider._check_council_fit", "by the one rule that council preflight and the worker's request builder apply "
                                                                  "(deliberation/packets.py unfit; docs/adr/0032), and not by the byte rule of the legacy requests.",
                          "http.HTTPProvider._check_council_fit"),
    "body": B("http.HTTPProvider._body", "The vendor's endpoint, headers and body for ``instructions``, the user message ``packet``, the output ``schema``, "
                                         "the output cap and the reasoning effort (None sends none).", "http.HTTPProvider._body"),
}
TITLES = [("council", "The Council-Quick executor (IMPROVEMENT_PLAN 2.4 R1 and C1, 2.5 and 3.4 T3): the transition of a council run."),
          ("council_store", "A council run's typed state (IMPROVEMENT_PLAN 3.3): what orchestration/council.py and its worker steps read, and the rows "
                            "they write."),
          ("council_store", "A ``session`` argument is a SQLAlchemy session."),
          ("council_store.CouncilRunState.load", "The state of ``run``,"),
          ("council_steps", "The worker's council steps (IMPROVEMENT_PLAN 3.4 T1 and T2): the request of an opening or of the clerk's minutes, the receipt "
                            "of its answer, and the simulated advisers of a simulated council run."),
          ("council_steps.kept_minutes", "The same two records of a clerk's answer."),
          ("council_steps.opening_request", "The request of an opening step (see the module's docstring)."),
          ("council_steps.simulated_advisers", "The simulated advisers' adapter for ``provider`` (see the module's docstring)."),
          ("council_views", "A council run's decision and Board (orchestration/council.py), as JSON.")]
MODULES = {"council": council, "council_store": council_store, "council_steps": council_steps, "council_views": council_views, "tasks": tasks_module,
           "read_adapters": read_adapters_module, "events": events_module, "preflight": preflight_module, "admission": admission_module,
           "application": application_module, "http": http_module}
#: The texts of the legacy modules that this item adds or changes, the only texts of those modules the table holds.
ONLY = {"tasks": {"tasks.SKIPPED_STAGES", "tasks.OPTIONAL_STAGES", "tasks.council_claim", "tasks.council_receipt", "tasks._fail_council_opening"},
        "read_adapters": {"read_adapters.read_council_report"},
        "events": {"events.council_run", "events.CERTIFIED", "events.council_validity", "events._certified", "events._report_readiness",
                   "events.current_report_row"},
        "preflight": {"preflight.MODES", "preflight.council_configuration", "preflight.configuration_for", "preflight.pinned_depth",
                      "preflight.council_seat_error", "preflight.council_input_error", "preflight.council_preflight_error"},
        "admission": {"admission.ADMISSION_RETRY"}, "application": {"application.protocol"},
        "http": {"http.HTTPProvider._council_payload", "http.HTTPProvider._body", "http.HTTPProvider._check_council_fit"}}
TEST_MODULES = (Path(__file__), HERE / "test_quick_e2e.py", HERE / "test_council_spec_use.py", HERE / "test_council_state.py", HERE / "test_council_contract.py",
                HERE / "test_council_paths.py", HERE / "test_council_records.py", HERE / "test_council_readers.py", HERE / "test_clerk_contract.py",
                HERE / "test_decision_record.py", HERE / "test_owner_attestations.py", HERE / "test_capacity.py",
                HERE.parent / "integration" / "test_council_quick_postgres.py")

# --- the documents: ADR 0029 and each sentence of another doc that links it -----------------------------------------------

ROOT = HERE.parents[2]
ADR_0029 = ROOT / "docs" / "adr" / "0029-council-quick-is-the-first-runnable-council.md"
LINK = "0029-council-quick-is-the-first-runnable-council.md"
#: The sections of ADR 0029 whose list items and paragraphs the table reads (documented.py markdown_texts).
SECTIONS = ("Context", "Decision", "Consequences", "Known limits", "Earlier records", "Not chosen")
#: Each sentence this item adds to a doc other than ADR 0029 that links ADR 0029, by key: its file and its exact words.
DOCS = {
    "readme": ("README.md", "and Council-Quick, the first council meeting that runs, behind `ROUND_ROBIN_COUNCIL=1`: three sealed openings, by the simulated "
                            "advisers in a simulated meeting or the configured HTTP adapters in a live one, and a decision computed and published from "
                            "them, with minutes that a clerk chooses from the record's own sentences "
                            "([ADR 0029](docs/adr/0029-council-quick-is-the-first-runnable-council.md)"),
    "operations:setting": ("docs/OPERATIONS.md", "| `ROUND_ROBIN_COUNCIL` | `0`; only `1` lets preflight and Start take protocol `council-v1` at depth `quick`, "
                                                 "the Council-Quick meeting ([ADR 0029](adr/0029-council-quick-is-the-first-runnable-council.md)) |"),
    "operations:tables": ("docs/OPERATIONS.md", "in which a council meeting stores its rows ([ADR 0029](adr/0029-council-quick-is-the-first-runnable-council.md))"),
    "operations:protocol": ("docs/OPERATIONS.md", "A council meeting pins that version too and is refused at its next step (`discussion_policy_incompatible`) when "
                                                  "the running code lacks it, but it runs the stages and quorum of the protocol spec it pins and opens no "
                                                  "obligations; so refused, it ends as `orchestration/council.py` `finalize` ends a council run "
                                                  "([ADR 0029](adr/0029-council-quick-is-the-first-runnable-council.md))."),
    "operations:effort": ("docs/OPERATIONS.md", "The requests of a council's openings and clerk take their effort and cap from their pinned stages instead, in "
                                                "council-quick-v2 low and 16,000 tokens for an opening and low and 8,000 for the clerk, which `stage_efforts` does "
                                                "not change ([ADR 0029](adr/0029-council-quick-is-the-first-runnable-council.md))."),
    "adr0007": ("docs/adr/0007-a-truncated-answer-is-never-sent-again-unchanged.md",
                "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): a council opening is not a stage of "
                "`STAGE_REQUESTS`; its request takes the effort and output cap of its pinned stage, and a timeout of at most that stage's time "
                "ceiling.)"),
    "adr0012:read": ("docs/adr/0012-a-saved-report-is-sealed-at-publication-and-read-as-published.md",
                     "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): when a council decision is made, the decision "
                     "rule it names and its status are checked against the decision rule and quorum of the spec its run pinned, not by "
                     "`RuntimeDecisionReport`, and its report version is read as published.)"),
    "adr0012:ledger": ("docs/adr/0012-a-saved-report-is-sealed-at-publication-and-read-as-published.md",
                       "(a council run keeps no discussion ledger and re-derives none: [ADR 0029](0029-council-quick-is-the-first-runnable-council.md))"),
    "adr0013": ("docs/adr/0013-every-run-executes-the-protocol-version-it-pinned.md",
                "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): a council run pins this version too and "
                "admission checks it, but it executes the protocol spec it pins "
                "([ADR 0028](0028-each-council-run-pins-an-immutable-protocol-spec-and-council-state-lives-in-constrained-tables.md)) through "
                "`orchestration/council.py` and keeps no discussion ledger.)"),
    "adr0018": ("docs/adr/0018-a-decision-holds-only-while-its-dated-inputs-do.md",
                "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): the run view applies the same check to a council "
                "decision, with its `decision_valid_through` and the Frame's timezone, which is the brief's.)"),
    "adr0024:scope": ("docs/adr/0024-the-councils-answer-is-a-computed-evidence-gated-vote.md",
                      "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): a Council-Quick meeting now calls them.)"),
    "adr0024:consequence": ("docs/adr/0024-the-councils-answer-is-a-computed-evidence-gated-vote.md",
                            "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): a Council-Quick meeting now calls these packages.)"),
    "adr0025": ("docs/adr/0025-evidence-is-quoted-verbatim-from-a-pack-of-party-bound-items.md",
                "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): a Council-Quick meeting now calls them.)"),
    "adr0026": ("docs/adr/0026-each-stage-answers-a-static-pinned-contract-and-salvage-keeps-what-it-can.md",
                "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): a Council-Quick meeting now calls them.)"),
    "adr0027": ("docs/adr/0027-scripted-seats-write-the-councils-answers-offline-behind-the-workers-adapter-interface.md",
                "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): a Council-Quick meeting now calls them.)"),
    "adr0028": ("docs/adr/0028-each-council-run-pins-an-immutable-protocol-spec-and-council-state-lives-in-constrained-tables.md",
                "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md): a Council-Quick meeting now does both.)"),
}
DOCUMENTS = {**markdown_texts(ADR_0029, "adr0029", SECTIONS), **quoted_texts(ROOT, DOCS)[0]}
AMENDED = "(Amended 2026-12-21 by [ADR 0029](0029-council-quick-is-the-first-runnable-council.md):"
AMENDED_0030 = ("(Amended 2027-01-01 by [ADR 0030](0030-a-council-decision-is-a-hashed-record-and-its-clerk-chooses-what-the-owner-reads-first"
                ".md):")
AMENDED_0031 = "(Amended 2027-01-01 by [ADR 0031](0031-the-owners-attestation-decides-its-cell-and-the-decision-is-computed-again.md):"
AMENDED_0032 = "(Amended 2027-01-02 by [ADR 0032](0032-a-council-call-must-fit-its-model-before-its-meeting-starts.md):"
OPERATIONS_LINK = "([ADR 0029](adr/0029-council-quick-is-the-first-runnable-council.md))"
#: The modules whose code, and none of whose texts, a row of DOCUMENT_BEHAVIOURS names.
CODE = {"controller": "round_robin.orchestration.controller", "budget": "round_robin.orchestration.budget", "service": "round_robin.dispatcher.service",
        "configuration": "round_robin.configuration", "artifacts": "round_robin.api.artifacts", "assessments": "round_robin.api.assessments"}
#: Each behaviour that ADR 0029 and the DOCS texts state, by name: ``where`` is a key of DOCUMENTS.
DOCUMENT_BEHAVIOURS = {
    # ADR 0029, Decision
    "adr-council-run": B("adr0029:Decision:2", "A run whose configuration holds `protocol_version` is a council run (`orchestration/council_store.py` `is_council`),", "council_store.is_council"),
    "adr-preflight-pin": B("adr0029:Decision:2", "and the configuration a council preflight freezes holds that key, with the current spec's `spec_id` and `spec_hash` "
                                                 "(`api/preflight.py` `council_configuration`).", "preflight.council_configuration"),
    "adr-preflight-setting": B("adr0029:Decision:2", "Preflight and Start take protocol `council-v1` only when the deployment sets `ROUND_ROBIN_COUNCIL=1`.", "preflight.preflight"),
    "adr-handoff": B("adr0029:Decision:2", "`orchestration/controller.py` `advance_run` and `finalize_run` hand a council run to `orchestration/council.py`, the T3 "
                                           "advance of IMPROVEMENT_PLAN 3.4, before any legacy stage.", "controller.advance_run"),
    "adr-request-limits": B("adr0029:Decision:3", "An opening's request takes its effort and output cap from the stage its run's spec pins,",
                            "council_steps.opening_request"),
    "adr-request-timeout": B("adr0029:Decision:3", "and a timeout of at most that stage's time ceiling and at most the spec's active time left, after the worker's margin "
                                                   "for the receipt, when the worker claims it (`orchestration/council_steps.py` `opening_request`).", "council_steps.opening_request"),
    "adr-send-task-time": B("adr0029:Decision:3", "The worker sends an opening with no more than the task's own time left,", "tasks.council_claim"),
    "adr-send-floor": B("adr0029:Decision:3", "and not while that is under the stage's sending floor (`worker/tasks.py` `council_claim` and `sending_floor`);", "tasks.sending_floor"),
    "adr-skip-infeasible": B("adr0029:Decision:3", "an opening whose claim is refused with `deadline_infeasible` is skipped.", "tasks.SKIPPED_STAGES"),
    "adr-refusal": B("adr0029:Decision:3", "The executor refuses a spec that states what it does not apply (`orchestration/council.py` `refusal`),", "council.refusal"),
    "adr-decision-follows-spec": B("adr0029:Decision:3", "and a run is quarantined when its decision names another decision rule than its spec's, or is "
                                                         "`insufficient_openings` when as many seats as the spec's quorum voted, or is not when fewer did.",
                                   "council._decide"),
    "adr-one-call": B("adr0029:Decision:4", "council-quick-v1 states one call per seat and no repair or failover.", "council.refusal"),
    "adr-failed-opening": B("adr0029:Decision:4", "An opening that fails is not sent again, and its seat is left out of the decision (`worker/tasks.py` "
                                                  "`_fail_council_opening`).", "tasks._fail_council_opening"),
    "adr-quorum": B("adr0029:Decision:4", "council-quick-v1's quorum is 2 (board-decision-v2 rule 2);", "council._decide"),
    "adr-single": B("adr0029:Decision:4", "when one seat alone voted, the report shows that seat's position, labelled.", "council._single"),
    "adr-salvage-worker": B("adr0029:Decision:5", "The worker, not the adapter, salvages each opening's answer (`orchestration/council_steps.py` `kept_opening`),",
                            "tasks.council_receipt"),
    "adr-unsupported-cell": B("adr0029:Decision:5", "and a cell that salvage marks unsupported, such as one quoting an item its packet does not hold, stays in "
                                                    "the kept opening as unverified.", "council._cell_evidence"),
    "adr-one-reader": B("adr0029:Decision:6", "`orchestration/council_store.py` `CouncilRunState` is the one reader of a council run's configuration among the "
                                              "modules of `domain/`, `deliberation/`, `decision/` and `orchestration/council*.py`,", "council_store.CouncilRunState"),
    "adr-no-writer": B("adr0029:Decision:6", "and none of those modules writes to it;", "council_store.CouncilRunState"),
    "adr-state-fences": B("adr0029:Decision:6", "the legacy fences a council run shares record their flags there (Consequences).", "controller.quarantine_run"),
    "adr-unsealed-decision": B("adr0029:Decision:6", "the `decisions` row has no seal; the hash of its record, in the run's `decision.recorded` event, binds it.)",
                               "council.stored_record"),
    "adr-council-routes": B("adr0029:Decision:7", "`GET /api/runs/{run_id}/decision` and `GET /api/runs/{run_id}/board` give a council run's decision and Board,", "council_views.decision"),
    "adr-council-routes-503": B("adr0029:Decision:7", "and answer 503 when what they read after the run and its meeting does not decode or fails a check made in reading it "
                                                       "(`api/council_views.py`).", "council_views.board"),
    "adr-report-routes-409": B("adr0029:Decision:7", "`GET /api/runs/{run_id}/report` and `GET /api/runs/{run_id}/reports/{version}` answer 409 `council_report` for a "
                                                     "council run the caller owns.", "events.current_report"),
    "adr-readiness": B("adr0029:Decision:7", "The run view reports a council decision's readiness as ADR 0018 states for a legacy report's, with the decision's "
                                             "`decision_valid_through` and the timezone its report version records, the Frame's (`api/events.py` "
                                             "`_report_readiness`),", "events._report_readiness"),
    "adr-readiness-form": B("adr0029:Decision:7", "and none for a report version whose readiness, valuation timezone or `decision_valid_through` `api/events.py` "
                                                  "`council_validity` refuses.", "events.council_validity"),
    # ADR 0029, Consequences
    "adr-legacy-beside": B("adr0029:Consequences:1", "A legacy meeting run beside a council meeting in the same database runs its legacy stages and publishes its own report "
                                                     "(`test_quick_e2e.py` `test_a_legacy_meeting_in_the_same_database_runs_its_own_pipeline_and_report`).", "controller.advance_run"),
    "adr-legacy-limits-active": B("adr0029:Consequences:2", "A council run is still bounded by its legacy limits until rd-28 replaces them: the reconciler "
                                                            "finalizes it once its configuration's `limits.active_seconds` is spent,", "service.reconcile_once"),
    "adr-legacy-limits-calls": B("adr0029:Consequences:2", "and `orchestration/budget.py` `authorize_operation` authorizes each of its calls, keeping the "
                                                           "reserves of the legacy finish.", "budget.authorize_operation"),
    "fences-flags": B("adr0029:Consequences:3", "The quarantine, the fence of unreadable saved state and a clock regression at a receipt each record their flag in "
                                                "a council run's configuration (`report_publication_blocked`, `saved_state_unavailable` and "
                                                "`active_clock_invalid`).", "controller.quarantine_run"),
    # ADR 0029, Known limits
    "adr-no-inputs": B("adr0029:Known limits:1", "A council meeting takes no reused items or parent run yet: preflight blocks such a draft and Start refuses it "
                                                 "(`api/preflight.py` `council_input_error`).", "preflight.council_input_error"),
    "adr-takes-files": B("adr0029:Known limits:1", "it takes files.)", "council_store.run_documents"),
    "adr-model-length": B("adr0029:Known limits:2", "Preflight blocks, and Start refuses, a configuration that names a seat's model with more than the 120 "
                                                    "characters the seats table holds, though an operator file takes 128 (`council_seat_unsupported`).",
                          "preflight.council_input_error"),
    "adr-legacy-layout": B("adr0029:Known limits:3", "A live council meeting sends each vendor the legacy request layout (`providers/http.py` "
                                                     "`HTTPProvider._council_payload`);", "http.HTTPProvider._council_payload"),
    "adr-simulated": B("adr0029:Known limits:4", "The simulated advisers rank DEFER first and rate each option on each criterion unknown, so a simulated council "
                                                 "meeting with no adapter given recommends no option;", "council_steps.simulated_advisers"),
    "adr-preflight-view": B("adr0029:Known limits:5", "A council preflight shows the legacy limits and research fields of the configuration it freezes, and not "
                                                      "the spec's limits.", "preflight.council_configuration"),
    "adr-finish-hold": B("adr0029:Known limits:6", "A council run keeps the legacy finish hold, reserved at admission, until rd-28's meeting hold replaces it.",
                         "council.finalize"),
    "adr-finish-release": B("adr0029:Known limits:6", "The executor releases its unused money when it publishes the run's decision or ends the run with none, "
                                                      "but for a ledger that does not verify:", "council._stop"),
    "adr-finish-ledger": B("adr0029:Known limits:6", "finalize then releases no hold,", "council.finalize"),
    "adr-finish-reconciler": B("adr0029:Known limits:6", "and leaves the finish hold to the reconciler's release of unused authorization (`dispatcher/service.py` "
                                                         "`reconcile_once`), which keeps it held when the hold itself does not verify (`orchestration/budget.py` "
                                                         "`checked_finish_hold`) or the run's saved state is flagged unreadable.", "service.reconcile_once"),
    "adr-not-sent-again": B("adr0029:Known limits:7", "A council opening that fails is not sent again, even when its failure shows it was never sent (an open "
                                                      "circuit, or the task-time check just before sending);", "tasks._fail_council_opening"),
    "adr-cancelled": B("adr0029:Known limits:8", "A cancelled council meeting publishes no decision;", "council.finalize"),
    "adr-exports": B("adr0029:Known limits:9", "A council report has no export yet: the legacy reader that an export and a read of a calculation use refuses it, as 409 "
                                               "`report_invalid` (`api/artifacts.py` `create_export` and `read_calculation`);", "artifacts.create_export"),
    "adr-attestations": B("adr0029:Known limits:9", "an owner's attestations on a finished council meeting are taken.)", "assessments.attest_inputs"),
    "adr-no-usage": B("adr0029:Known limits:10", "A council report version records no usage or cost yet, unlike a legacy report's `usage`.", "council._publish"),
    "adr-follow-up": B("adr0029:Known limits:11", "A legacy follow-up of a council meeting compares neither recommendation nor readiness with it: its report says "
                                                  "the prior report is unavailable, because `orchestration/controller.py` `_parent_context` reads a parent's "
                                                  "report with the legacy reader, which refuses a council report version.", "controller._parent_context"),
    # ADR 0029, Not chosen
    "adr-c1": B("adr0029:Not chosen:1", "The executor writes them at C1, in the transaction that decides (T3), so an error there stops only that run and leaves "
                                        "the receipts committed before it (`test_quick_e2e.py` "
                                        "`test_an_exception_in_decide_stops_only_its_own_run_and_keeps_its_contributions`).", "council._decide"),
    # README.md and docs/OPERATIONS.md
    "doc-readme": B("readme", "and Council-Quick, the first council meeting that runs, behind `ROUND_ROBIN_COUNCIL=1`: three sealed openings, by the simulated "
                              "advisers in a simulated meeting or the configured HTTP adapters in a live one, and a decision computed and published from them,",
                    "tasks.council_claim"),
    "doc-readme-clerk": B("readme", "with minutes that a clerk chooses from the record's own sentences", "council._minutes"),
    "doc-operations-setting": B("operations:setting", "| `ROUND_ROBIN_COUNCIL` | `0`; only `1` lets preflight and Start take protocol `council-v1` at depth "
                                                      "`quick`, the Council-Quick meeting", "configuration.Settings"),
    "doc-operations-tables": B("operations:tables", "in which a council meeting stores its rows", "council_store.record_frame"),
    "doc-operations-protocol-refused": B("operations:protocol", "A council meeting pins that version too and is refused at its next step "
                                                                "(`discussion_policy_incompatible`) when the running code lacks it,", "admission.check_eligible"),
    "doc-operations-protocol-runs": B("operations:protocol", "but it runs the stages and quorum of the protocol spec it pins and opens no obligations;",
                                      "council.advance"),
    "doc-operations-protocol-ends": B("operations:protocol", "so refused, it ends as `orchestration/council.py` `finalize` ends a council run", "council.finalize"),
    "doc-operations-effort": B("operations:effort", "The requests of a council's openings and clerk take their effort and cap from their pinned stages instead, in "
                                                    "council-quick-v2 low and 16,000 tokens for an opening and low and 8,000 for the clerk, which `stage_efforts` "
                                                    "does not change", "council_steps.minutes_request"),
    # The amendments of ADRs 0007 to 0028
    "doc-adr0007": B("adr0007", "a council opening is not a stage of `STAGE_REQUESTS`; its request takes the effort and output cap of its pinned stage, "
                                "and a timeout of at most that stage's time ceiling.)", "council_steps.opening_request"),
    "doc-adr0012-read": B("adr0012:read", "when a council decision is made, the decision rule it names and its status are checked against the decision rule and "
                                          "quorum of the spec its run pinned, not by `RuntimeDecisionReport`, and its report version is read as published.)",
                          "council._decide"),
    "doc-adr0012-ledger": B("adr0012:ledger", "(a council run keeps no discussion ledger and re-derives none:", "admission.check_eligible"),
    "doc-adr0013": B("adr0013", "a council run pins this version too and admission checks it, but it executes the protocol spec it pins "
                                "([ADR 0028](0028-each-council-run-pins-an-immutable-protocol-spec-and-council-state-lives-in-constrained-tables.md)) through "
                                "`orchestration/council.py` and keeps no discussion ledger.)", "admission.check_eligible"),
    "doc-adr0018": B("adr0018", "the run view applies the same check to a council decision, with its `decision_valid_through` and the Frame's timezone, which "
                                "is the brief's.)", "events._report_readiness"),
    "doc-adr0024-scope": B("adr0024:scope", "a Council-Quick meeting now calls them.)", "council._decide"),
    "doc-adr0024-consequence": B("adr0024:consequence", "a Council-Quick meeting now calls these packages.)", "council._decide"),
    "doc-adr0025": B("adr0025", "a Council-Quick meeting now calls them.)", "council._record_opening"),
    "doc-adr0026": B("adr0026", "a Council-Quick meeting now calls them.)", "council_steps.kept_opening"),
    "doc-adr0027": B("adr0027", "a Council-Quick meeting now calls them.)", "council_steps.simulated_advisers"),
    "doc-adr0028": B("adr0028", "a Council-Quick meeting now does both.)", "council_store.record_frame"),
}
#: The texts of DOCUMENTS that state no behaviour: headings, references, history, reasons and the items that later work owns.
DOCUMENT_TITLES = [
    *((key, DOCUMENTS[key]) for key in ("adr0029:Context:1", "adr0029:Decision:1", *(f"adr0029:Earlier records:{index}" for index in range(1, 8)),
                                        "adr0029:Not chosen:2")),
    *(("adr0029:Decision:" + str(index), heading) for index, heading in enumerate(("**Which runs.**", "**The spec.**", "**One call per seat.**",
                                                                                   "**The contract.**", "**State.**", "**Reads.**"), 2)),
    ("adr0029:Known limits:3", "rd-11 builds the gateway adapters."), ("adr0029:Known limits:4", "rd-19 makes the scripted seats the simulated default."),
    ("adr0029:Known limits:7", "IMPROVEMENT_PLAN 4.6's one retry of such a call is rd-11's."), ("adr0029:Known limits:8", "the labelled partial memo is rd-25's."),
    ("adr0029:Known limits:9", "rd-34 builds the council's exports."), ("adr0029:Known limits:9", AMENDED_0031), ("adr0029:Known limits:1", AMENDED_0032),
    ("adr0029:Not chosen:1", "**Writing cells and quotes in the receipt (T2).**"),
    ("readme", "([ADR 0029](docs/adr/0029-council-quick-is-the-first-runnable-council.md)"), ("adr0029:Decision:6", AMENDED_0030),
    *((key, OPERATIONS_LINK) for key in ("operations:setting", "operations:tables", "operations:protocol", "operations:effort")),
    *((key, AMENDED) for key in ("adr0007", "adr0012:read", "adr0013", "adr0018", "adr0024:scope", "adr0024:consequence", "adr0025", "adr0026", "adr0027",
                                 "adr0028")),
    ("adr0012:ledger", "[ADR 0029](0029-council-quick-is-the-first-runnable-council.md))"),
]


def test_each_behaviour_is_quoted_from_its_text_and_pinned_and_each_word_of_those_texts_is_in_a_behaviour_or_a_title():
    from importlib import import_module
    code = {prefix: import_module(name) for prefix, name in CODE.items()}
    assert problems({**BEHAVIOURS, **DOCUMENT_BEHAVIOURS}, TITLES + DOCUMENT_TITLES, {**MODULES, **code}, TEST_MODULES,
                    only={**ONLY, **{prefix: set() for prefix in code}}, documents=DOCUMENTS) == []


def test_each_sentence_this_item_adds_to_the_docs_is_a_text_the_table_reads():
    # Each DOCS text is in its file once; each link to ADR 0029 in docs/ and README.md, outside ADR 0029, lies in a DOCS
    # text of its file; and the table reads each section of ADR 0029 that holds text.
    assert quoted_texts(ROOT, DOCS)[1] == []
    outside = []
    for path in [*sorted((ROOT / "docs").rglob("*.md")), ROOT / "README.md"]:
        if path == ADR_0029 or LINK not in path.read_text(encoding="utf-8"):
            continue
        text = " ".join(path.read_text(encoding="utf-8").split())
        spans = [(text.index(" ".join(words.split())), text.index(" ".join(words.split())) + len(" ".join(words.split())))
                 for file, words in DOCS.values() if ROOT / file == path]
        start = text.find(LINK)
        while start >= 0:
            if not any(begin <= start and start + len(LINK) <= end for begin, end in spans):
                outside.append(f"{path.relative_to(ROOT)}: {text[max(0, start - 120):start]!r}")
            start = text.find(LINK, start + 1)
    assert outside == []
    headings = [line[3:].strip() for line in ADR_0029.read_text(encoding="utf-8").splitlines() if line.startswith("## ")]
    assert headings == list(SECTIONS) and {key.split(":")[1] for key in markdown_texts(ADR_0029, "adr0029", SECTIONS)} == set(SECTIONS)


def test_the_document_readers_key_each_text_by_its_place_and_report_words_not_found_once(tmp_path):
    page = tmp_path / "page.md"
    page.write_text("# Title\n\n- Status: kept out.\n\n## One\n\nA first\nparagraph.\n\n- An item\n  that wraps.\n- Another.\n\n## Two\n\nRead too.\n"
                    "\n## Three\n\nNot read.\n", encoding="utf-8")
    assert markdown_texts(page, "page", ("One", "Two")) == {"page:One:1": "A first paragraph.", "page:One:2": "An item that wraps.", "page:One:3": "Another.",
                                                             "page:Two:1": "Read too."}
    found, wrong = quoted_texts(tmp_path, {"once": ("page.md", "Read  too."), "never": ("page.md", "Absent."), "twice": ("page.md", "An")})
    assert found["once"] == "Read too." and wrong == ["never: its words occur 0 times in page.md", "twice: its words occur 2 times in page.md"]
    assert problems({}, [], {}, [], documents={"page:Two:1": "Read too."}) == ["page:Two:1: words in no behaviour or title: Read too"]


def test_the_table_rules_read_a_module_only_names_at_its_named_texts_and_report_a_named_text_it_lacks():
    found = problems({}, [], {"tasks": tasks_module}, [], only={"tasks": {"tasks.SKIPPED_STAGES", "tasks.no_such_text"}})
    assert found[0] == "tasks.no_such_text: only names it, but it has no text" and len(found) == 2
    assert found[1].startswith("tasks.SKIPPED_STAGES: words in no behaviour or title: The stages whose calls")
    assert len(problems({}, [], {"tasks": tasks_module}, [])) > 2


def test_each_legacy_module_of_the_table_is_read_only_at_the_council_texts_only_names():
    assert set(ONLY) == set(MODULES) - {"council", "council_store", "council_steps", "council_views"}
    assert {item.where.partition(".")[0] for item in BEHAVIOURS.values()} == set(MODULES)
    assert {item.where for item in BEHAVIOURS.values() if item.where.partition(".")[0] in ONLY} == set().union(*ONLY.values())


def test_each_council_text_of_a_legacy_module_is_one_the_table_reads():
    """Each docstring and ``#:`` text that mentions the Council, in each module whose code this item changes other than its
    four council modules, is one that ONLY names, so the table rules read it."""
    import re
    from round_robin import app as app_module, configuration as configuration_module
    from round_robin.api import assessments as assessments_module
    from round_robin.deliberation import quotes as quotes_module
    from round_robin.orchestration import controller as controller_module
    from round_robin.schemas import views as views_module
    legacy = {**{prefix: MODULES[prefix] for prefix in ONLY}, "controller": controller_module, "assessments": assessments_module,
              "configuration": configuration_module, "quotes": quotes_module, "app": app_module, "views": views_module}
    council_texts = {key for module in legacy.values() for key, text in texts(module).items() if re.search("council", text, re.I)}
    assert council_texts - set().union(*ONLY.values()) == set()
    # The scan reads these modules' texts: it finds the council texts the table holds.
    assert {"events.council_validity", "events._report_readiness", "tasks.council_claim", "preflight.council_input_error"} <= council_texts


# --- arrangement ----------------------------------------------------------------------------------------------------------


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def loaded(factory, run_id: str) -> tuple[Run, CouncilRunState]:
    with factory() as session:
        run = session.get(Run, run_id)
        return run, CouncilRunState.load(session, run)


def run_events(factory, run_id: str) -> list[tuple[str, dict]]:
    with factory() as session:
        return [(item.event_type, item.payload) for item in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))]


# --- orchestration/council.py ---------------------------------------------------------------------------------------------


@pins("council-handoff", "advance-admits", "advance-action", "advance-steps", "frame-spawn", "opening-stage", "record-frame", "run-state", "state-rest",
      "adr-handoff")
def test_the_first_advance_frames_the_meeting_and_spawns_one_opening_per_seat(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    run, state = loaded(factory, run_id)
    assert run.status == "running" and run.stage == "opening" and state.framed and not state.decided
    assert [(step.stage, step.round, step.role_slot_id, step.provider, step.status, step.contract_version) for step in state.steps] == \
           [("opening", 1, letter, vendor, "pending", "rr_opening_v1") for letter, vendor in zip("ABC", PROVIDERS)]
    from round_robin.deliberation.packets import opening_packet
    assert {step.packet_sha256 for step in state.steps} == {opening_packet(state.frame, state.pack, NEUTRAL).packet_sha256}
    with factory() as session:
        seats = list(session.scalars(select(CouncilSeat).where(CouncilSeat.run_id == run_id).order_by(CouncilSeat.seat_id)))
        intents = session.scalar(select(func.count()).select_from(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "execute"))
    assert [(seat.seat_id, seat.vendor, seat.assignment_seed, seat.duty, seat.lens_id) for seat in seats] == \
           [(letter, vendor, 0, "seat", "neutral") for letter, vendor in zip("ABC", PROVIDERS)]
    assert intents == 3
    # A second advance spawns nothing more: the meeting waits for its openings.
    advanced(factory, run_id)
    assert len(loaded(factory, run_id)[1].steps) == 3
    # Another meeting is not admitted while this one runs, so its advance frames nothing.
    other = seed(factory, council_run_configuration(), suffix="other")
    advanced(factory, other)
    run, state = loaded(factory, other)
    assert run.status == "queued" and not state.framed and state.steps == ()


def test_a_frame_rolled_back_with_its_transaction_leaves_no_spec_row(app):
    # Under pysqlite a savepoint opened as a transaction's first write commits at its release. The executor's transitions lock
    # the run through lock_work_run, whose policy-bucket insert (database/services.py lock_policies) writes first, so the spec
    # row that the frame stores (record_spec) rolls back with the transition.
    from round_robin.database.council_models import ProtocolSpecRow
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.orchestration.controller import advance_run
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    with factory() as session:
        assert session.get(ProtocolSpecRow, QUICK.spec_id) is None
    with factory() as session:
        session.begin()
        advance_run(session, lock_work_run(session, run_id))
        session.flush()
        assert session.get(ProtocolSpecRow, QUICK.spec_id) is not None and session.get(Run, run_id).stage == "opening"
        session.rollback()
    with factory() as session:
        assert session.get(ProtocolSpecRow, QUICK.spec_id) is None
        assert session.scalar(select(func.count()).select_from(Step).where(Step.run_id == run_id)) == 0
    advanced(factory, run_id)
    assert loaded(factory, run_id)[1].framed


@pins("wait-action", "settled", "advance-steps")
def test_a_waiting_meeting_queues_an_execution_again_only_for_a_pending_opening_with_no_intention_left(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    with factory.begin() as session:
        lost = session.scalar(select(Step).where(Step.run_id == run_id, Step.role_slot_id == "A"))
        for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "execute")):
            item.status = "done" if item.step_id == lost.id else item.status
        claimed = session.scalar(select(Step).where(Step.run_id == run_id, Step.role_slot_id == "B"))
        claimed.status = "claimed"
        for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.step_id == claimed.id)):
            item.status = "done"
    advanced(factory, run_id)
    with factory() as session:
        pending = {step.role_slot_id: session.scalar(select(func.count()).select_from(Outbox).where(Outbox.step_id == step.id, Outbox.status == "pending"))
                   for step in session.scalars(select(Step).where(Step.run_id == run_id))}
    assert pending == {"A": 1, "B": 0, "C": 1}
    assert council.SETTLED == frozenset({"succeeded", "failed", "skipped"})
    # A clerk's step that waits is queued again only when its intention is lost, and a second advance adds no second clerk.
    with factory.begin() as session:
        session.get(Run, run_id).status = "failed"
    asked = seed(factory, {**council_run_configuration(), **WITH_CLERK.pin}, suffix="asked")
    clerk, found = to_clerk(factory, asked, registry(scripts("BBA"))), []
    for lost in (False, True):
        if lost:
            with factory.begin() as session:
                session.scalar(select(Outbox).where(Outbox.step_id == clerk, Outbox.status == "pending")).status = "done"
        advanced(factory, asked)
        with factory() as session:
            found.append((list(session.scalars(select(Step.id).where(Step.run_id == asked, Step.stage == "minutes"))),
                          list(session.scalars(select(Outbox.status).where(Outbox.step_id == clerk).order_by(Outbox.status)))))
    assert found == [([clerk], ["pending"]), ([clerk], ["done", "pending"])]


@pins("frame-refused", "refusal-none", "refusal-stage", "refusal-pause", "refusal-repair", "refusal-cap", "refusal-ceiling", "refusal-type", "adr-refusal",
      "adr-one-call", "adr-finish-release")
def test_refusal_names_each_value_this_executor_does_not_apply_and_a_refused_spec_stops_its_run(app, monkeypatch):
    from round_robin.deliberation import spec as spec_module
    document = json.loads(QUICK.document)

    def spec(**stage):
        return ProtocolSpec(json.dumps({**document, "spec_id": "council-quick-v903", "stages": [{**document["stages"][0], **stage}]},
                                       sort_keys=True, separators=(",", ":")))

    assert council.refusal(QUICK) is None
    # council-quick-v1 states one call per seat and no repair or failover.
    opening = QUICK.stage("opening")
    assert (len(QUICK.seats), opening.calls, opening.repairs, opening.failovers) == (3, 3, 0, 0)
    assert council.refusal(spec(repairs=1)) == council.refusal(spec(failovers=1)) == "repairs and failovers"
    assert council.refusal(spec(max_output_tokens=24_576)) is None
    assert council.refusal(spec(max_output_tokens=24_577)) == "an output cap or a time ceiling above the worker's"
    assert council.refusal(spec(ceiling_seconds=240)) is None and council.refusal(spec(ceiling_seconds=241)) == "an output cap or a time ceiling above the worker's"
    owner = ProtocolSpec(json.dumps({**document, "spec_id": "council-quick-v904", "gates": {"quorum": 2, "owner_pauses": 1}}, sort_keys=True, separators=(",", ":")))
    assert council.refusal(owner) == "owner pauses"
    # A minutes stage is applied, with a repair or without one, and refused with a failover or a cap or ceiling above the worker's.
    minutes = json.loads(WITH_CLERK.document)["stages"][1]

    def clerked(**stage):
        return ProtocolSpec(spec_document({**document, "spec_id": "council-quick-v905", "stages": [document["stages"][0], {**minutes, **stage}]}))

    assert council.refusal(WITH_CLERK) is None and WITH_CLERK.stage("minutes").repairs == 1 and council.refusal(clerked(repairs=0)) is None
    assert council.refusal(clerked(failovers=1)) == "repairs and failovers"
    assert council.refusal(clerked(max_output_tokens=24_577)) == council.refusal(clerked(ceiling_seconds=241)) == "an output cap or a time ceiling above the worker's"
    # No spec holds another stage yet (deliberation/spec.py STAGES), so this one is made without the constructors that refuse it.
    unknown = object.__new__(ProtocolSpec)
    for item in dataclasses.fields(ProtocolSpec):
        object.__setattr__(unknown, item.name, getattr(QUICK, item.name))
    object.__setattr__(unknown, "stages", (opening, SimpleNamespace(stage="exchange")))
    assert council.refusal(unknown) == "the exchange stage"
    for value in (None, QUICK.document, dataclasses.replace, object.__new__(ProtocolSpec).__class__, type("Sub", (ProtocolSpec,), {})(QUICK.document)):
        with pytest.raises(CouncilStateError):
            council.refusal(value)
    # A refused spec stops its run before any step, failed with protocol_spec_unsupported, its finish hold released.
    refused = spec(repairs=1)
    monkeypatch.setattr(spec_module, "SPECS", spec_module.registry_with(spec_module.SPECS, refused))
    factory = app.state.session_factory
    run_id = seed(factory, {**council_run_configuration(), **refused.pin})
    advanced(factory, run_id)
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason, session.get(BudgetOperation, f"finish_{run_id}").status) == ("failed", "protocol_spec_unsupported", "released")
    assert steps(factory, run_id) == {}
    assert run_events(factory, run_id)[-1] == ("run.stopped", {"status": "failed", "stop_reason": "protocol_spec_unsupported"})


@pins("next-action-frame", "next-action-wait", "next-action-decide", "next-action-minutes", "next-action-publish", "next-action-type")
def test_next_action_takes_the_first_action_its_state_needs(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    with factory() as session:
        state = CouncilRunState.load(session, session.get(Run, run_id))
    assert council.next_action(state) == "frame"
    settled = SimpleNamespace(status="succeeded")
    for status in ("pending", "claimed", "authorized"):
        assert council.next_action(dataclasses.replace(state, framed=True, steps=(settled, SimpleNamespace(status=status)))) == "wait", status
    # An opening that has not settled, at each place among settled ones, makes the meeting wait.
    for status in ("pending", "claimed", "authorized"):
        for where in range(3):
            row = [settled] * 3
            row[where] = SimpleNamespace(status=status)
            assert council.next_action(dataclasses.replace(state, framed=True, steps=tuple(row))) == "wait", (status, where)
    framed = dataclasses.replace(state, framed=True, steps=(settled, SimpleNamespace(status="skipped"), SimpleNamespace(status="failed")))
    assert council.next_action(framed) == "decide"
    assert council.next_action(dataclasses.replace(framed, decided=True)) == "publish"
    assert council.next_action(dataclasses.replace(state, framed=True, decided=True)) == "publish"
    # With a clerk's steps: wait while one has not settled, minutes after one answer not kept, and publish after a second one,
    # after any other end, and where the stage has no repair.
    asked = dataclasses.replace(framed, decided=True, spec=WITH_CLERK)
    document = json.loads(WITH_CLERK.document)
    no_repair = ProtocolSpec(spec_document({**document, "spec_id": "council-quick-v906", "stages": [document["stages"][0], {**document["stages"][1], "repairs": 0}]}))
    not_kept, timed_out = SimpleNamespace(status="failed", error_code="answer_not_kept"), SimpleNamespace(status="failed", error_code="timeout")
    rows = {"waiting": ((SimpleNamespace(status="pending", error_code=None),), "wait"), "its repair waiting": ((not_kept, SimpleNamespace(status="authorized", error_code=None)), "wait"),
            "not kept": ((not_kept,), "minutes"), "not kept twice": ((not_kept, not_kept), "publish"), "timed out": ((timed_out,), "publish"),
            "not kept, then timed out": ((not_kept, timed_out), "publish"), "kept": ((SimpleNamespace(status="succeeded", error_code=None),), "publish"),
            "skipped": ((SimpleNamespace(status="skipped", error_code="answer_not_kept"),), "publish")}
    assert {name: council.next_action(dataclasses.replace(asked, minutes=minutes)) for name, (minutes, _) in rows.items()} == {name: action for name, (_, action) in rows.items()}
    assert council.next_action(dataclasses.replace(asked, spec=no_repair, minutes=(not_kept,))) == "publish"
    for value in (None, SimpleNamespace(**{item.name: getattr(state, item.name) for item in dataclasses.fields(state)})):
        with pytest.raises(CouncilStateError):
            council.next_action(value)


@pins("cell-verified", "cell-party", "cell-calculation", "cell-unverified", "cell-marked", "decide-verify")
def test_a_cells_evidence_and_party_follow_its_quotes_its_calculations_and_its_salvage(app):
    from round_robin.deliberation.schemas import Cell, Quote
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    _, state = loaded(factory, run_id)
    fact = "Fictional scenario: both purchased systems meet the stated workflow need."
    lines = state.pack.item("E1").text.splitlines()[0]

    def cell(*quotes, calculations=(), criterion="K3"):
        return Cell(option="O1", criterion=criterion, quotes=tuple(Quote(evidence=handle, text=text) for handle, text in quotes), calculations=calculations,
                    reason="The quoted terms meet this criterion.", verdict="pass", decisive=False)

    rival_line = state.pack.item("E2").text.splitlines()[0]
    found = council._cell_evidence(state, cell(("E2", rival_line), ("E7", fact)), False)
    assert found[:3] == ("verified", "owner", ("E2", "E7", "passage_offer_b"))
    assert council._cell_evidence(state, cell(("E2", rival_line)), False)[:2] == ("verified", "O2")
    assert council._cell_evidence(state, cell(("E1", lines)), False)[:2] == ("verified", "O1")
    # Of two verified quotes whose items may each bind O1, the party is the first's.
    assert council._cell_evidence(state, cell(("E1", lines), ("E7", fact)), False)[:2] == ("verified", "O1")
    assert council._cell_evidence(state, cell(("E7", fact), ("E1", lines)), False)[:2] == ("verified", "owner")
    # Of verified quotes none of whose items may bind O1 (E2 is O2's quote lines, E3 O3's), the party is the first's; with
    # the owner's fact between them, the owner's, whichever place the item that may bind takes.
    third = state.pack.item("E3").text.splitlines()[0]
    parties = [council._cell_evidence(state, cell(*quotes), False)[:2] for quotes in ((("E2", rival_line), ("E3", third)), (("E3", third), ("E2", rival_line)),
                                                                                      (("E2", rival_line), ("E7", fact), ("E3", third)))]
    assert parties == [("verified", "O2"), ("verified", "O3"), ("verified", "owner")]
    # What makes a verdict count, over every combination (docs/adr/0030): marked by salvage or not; no quote, one that fails or one
    # that is found; no calculation, the option's (C1) or the rival's (C2); on a must-have (K3) or a preference (K4). Of the 18
    # that salvage did not mark, eight count: the six with a found quote, and on the preference the two that quote nothing and
    # name a calculation. Each other row is unverified and keeps every handle it gave.
    assert "K3" in state.frame.must_haves and "K4" not in state.frame.must_haves
    given = {"none": (), "fails": (("E7", "A sentence the item does not hold."),), "found": (("E7", fact),)}
    rows = list(itertools.product((False, True), given, ((), ("C1",), ("C2",)), ("K3", "K4")))
    counts = {**{(False, "found", named, criterion): ("verified", "owner", ("E7",)) for named in ((), ("C1",), ("C2",)) for criterion in ("K3", "K4")},
              (False, "none", ("C1",), "K4"): ("calculation", "neutral", ("C1",)), (False, "none", ("C2",), "K4"): ("calculation", "neutral", ("C2",))}
    assert len(rows) == 36 and len(counts) == 8
    assert {row: council._cell_evidence(state, cell(*given[row[1]], calculations=row[2], criterion=row[3]), row[0])[:3] for row in rows} == {
        row: counts.get(row, ("unverified", "unbound", (*row[2], *(handle for handle, _ in given[row[1]])))) for row in rows}
    outcomes = [outcome for _, outcome in council._cell_evidence(state, cell(("E7", fact), ("E7", "short")), False)[3]]
    assert outcomes == ["verified", "too_short"]
    # A verified cell keeps the handles of the items its verified quotes are in, and not those of a quote that does not verify.
    mixed = council._cell_evidence(state, cell(("E1", lines), ("E2", "A sentence the item does not hold.")), False)
    assert mixed[:3] == ("verified", "O1", council._cell_evidence(state, cell(("E1", lines)), False)[2]) and "E2" not in mixed[2]
    # A claim whose number only a cited calculation states verifies with that calculation's text and not another's: Option
    # B's lowest possible cost is C2's (1,840.00 USD), not C1's; citing both, it verifies; citing none, it does not. A quote that
    # fails for its number alone counts as little as any other that fails, on the budget (K1) and on a preference (K4) alike.
    def costed(calculations, criterion):
        return Cell(option="O2", criterion=criterion, quotes=(Quote(evidence="E7", text=fact),), calculations=calculations,
                    reason="Option B's lowest possible cost is 1,840.00 USD.", verdict="pass", decisive=False)

    for criterion in ("K1", "K4"):
        assert [council._cell_evidence(state, costed(calculations, criterion), False)[:3] for calculations in (("C2",), ("C1",), ("C1", "C2"), ())] == [
            ("verified", "owner", ("E7",)), ("unverified", "unbound", ("C1", "E7")), ("verified", "owner", ("E7",)), ("unverified", "unbound", ("E7",))], criterion


@pins("publish-store", "publish-end", "publish-completed", "publish-limited", "publish-failed", "kind", "finalize-decides", "finalize-release",
      "finalize-unpinned", "finalize-skips", "request-calls", "board-checks-seal", "adr-finish-release")
def test_publication_stores_a_sealed_report_of_its_kind_and_the_runs_status_follows_its_voters(app):
    factory = app.state.session_factory
    outcomes = {}
    for suffix, faults in (("all", {}), ("one", {"C": "refusal"}), ("two", {"A": "refusal", "B": "refusal"}), ("none", {"A": "refusal", "B": "refusal", "C": "refusal"})):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        drain(factory, registry(scripts("BBA"), faults=faults))
        with factory() as session:
            run = session.get(Run, run_id)
            row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
            outcomes[suffix] = (run.status, run.stop_reason, run.stage, row.content["kind"], row.content_seal is not None)
    assert council.KIND == "council-decision-v1"
    assert outcomes == {"all": ("completed", "protocol_complete", "finished", council.KIND, True),
                        "one": ("completed_with_limitations", "openings_incomplete", "finished", council.KIND, True),
                        "two": ("completed_with_limitations", "insufficient_openings", "finished", council.KIND, True),
                        "none": ("failed", "insufficient_openings", "finished", council.KIND, True)}
    # A forced end (here the active deadline, which the reconciler finalizes) decides from the openings that succeeded.
    run_id = seed(factory, council_run_configuration(), suffix="forced")
    advanced(factory, run_id)
    with factory.begin() as session:
        council.finalize(session, session.get(Run, run_id), reason="active_deadline_exceeded")
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("failed", "active_deadline_exceeded")
        assert {step.status for step in session.scalars(select(Step).where(Step.run_id == run_id))} == {"skipped"}
        assert session.get(BudgetOperation, f"finish_{run_id}").status == "released"
        assert session.get(CouncilDecision, (run_id, 1)).status == "insufficient_openings"


@pins("board-compile-rows", "board-compile-openings", "board-checks-packet", "board-checks-seal", "board-type", "board-view", "board-view-type",
      "state-error")
def test_the_board_is_compiled_from_the_stored_rows_after_each_openings_packet_and_seal_are_checked(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        run = session.get(Run, run_id)
        state = CouncilRunState.load(session, run)
        board = council.compile_board(session, state)
        view = council.board_view(session, state)
        decided = session.get(CouncilDecision, (run_id, 1))
    assert [seat.position.ranking[0] for seat in board.seats] == ["O2", "O2", "O1"]
    assert {(cell.seat, cell.option, cell.criterion) for cell in board.cells} >= {("A", "O3", "K3"), ("C", "O1", "K3")}
    assert view["board_sha256"] == view["decision_board_sha256"] == decided.board_sha256 and view["decided"] is True
    assert view["board"]["seats"][0]["position"]["statement"] == board.seats[0].position.statement and view["quotes"]
    with factory() as session:
        cases = {step.role_slot_id: json.loads(step.result_json["contribution"])["case"] for step in session.scalars(select(Step).where(Step.run_id == run_id))}
    assert all(cases.values()) and {seat.letter: seat.position.statement for seat in board.seats} == cases
    for call in (council.compile_board, council.board_view):
        with pytest.raises(CouncilStateError):
            call(None, None)
    with factory.begin() as session:
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.role_slot_id == "A"))
        step.result_json = {**step.result_json, "attempt_id": "attempt_edited"}
    from round_robin.reports.integrity import IntegrityFailure
    with factory() as session, pytest.raises(IntegrityFailure):
        council.compile_board(session, CouncilRunState.load(session, session.get(Run, run_id)))
    with factory.begin() as session:
        session.scalar(select(Step).where(Step.run_id == run_id, Step.role_slot_id == "B")).packet_sha256 = "0" * 64
    with factory() as session, pytest.raises(CouncilStateError):
        council._opening_steps(session, CouncilRunState.load(session, session.get(Run, run_id)))


@pins("finalize-scope", "finalize-ledger", "finalize-release", "finalize-cancel", "finalize-unpinned", "finalize-status", "pinned", "adr-finish-hold",
      "adr-finish-ledger", "adr-finish-release")
def test_finalize_ends_each_kind_of_run_as_its_docstring_says(app):
    factory = app.state.session_factory
    holds = {}

    def ended(suffix, prepare=None, *, reason=None, status=None, admitted=True):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        if admitted:
            advanced(factory, run_id)
        with factory.begin() as session:
            run = session.get(Run, run_id)
            if prepare is not None:
                prepare(session, run)
            council.finalize(session, run, reason=reason, status=status)
        with factory() as session:
            run = session.get(Run, run_id)
            hold = session.get(BudgetOperation, f"finish_{run_id}")
            holds[suffix] = hold.status if hold is not None else None
            # Each step's status and code: an unsettled opening is skipped with the stop reason the run ends with.
            return (run.status, run.stop_reason, {(step.status, step.error_code) for step in session.scalars(select(Step).where(Step.run_id == run_id))},
                    run_events(factory, run_id)[-1])

    def cancel(session, run):
        run.status = "cancel_requested"

    def unpin(session, run):
        run.configuration = {**run.configuration, "spec_hash": "0" * 64}

    def break_ledger(session, run):
        # An operation of the run that no ledger rule reads as an amount; the finish hold itself stays valid.
        session.add(BudgetOperation(id=f"broken_{run.id}", run_id=run.id, owner_id=run.owner_id, kind="model", status="reserved", reserved_usd="nonsense",
                                    metadata_json={"model_call": True, "step_id": None}))

    assert ended("cancelled", cancel) == ("cancelled", "user_cancellation", {("skipped", "user_cancellation")},
                                          ("run.cancelled", {"status": "cancelled", "stop_reason": "user_cancellation"}))
    assert holds["cancelled"] == "released"
    assert ended("unpinned", unpin, reason="protocol_spec_incompatible") == ("failed", "protocol_spec_incompatible", {("skipped", "protocol_spec_incompatible")},
                                                                             ("run.stopped", {"status": "failed", "stop_reason": "protocol_spec_incompatible"}))
    assert ended("unframed", reason="admission_expired", admitted=False) == ("failed", "admission_expired", set(),
                                                                             ("run.stopped", {"status": "failed", "stop_reason": "admission_expired"}))
    assert ended("ledger", break_ledger)[:3] == ("failed", "ledger_integrity_failed", {("skipped", "ledger_integrity_failed")}) and holds["ledger"] == "held"
    assert ended("ledger_cancel", lambda session, run: (cancel(session, run), break_ledger(session, run)))[:3] == \
           ("cancelled", "ledger_integrity_failed", {("skipped", "ledger_integrity_failed")})
    assert ended("status", status="completed", reason="active_deadline_exceeded")[:3] == ("failed", "active_deadline_exceeded", {("skipped", "active_deadline_exceeded")})
    # A run that has ended, with each status a run ends with, or whose meeting is deleted, is left as it is.
    run_id = seed(factory, council_run_configuration(), suffix="ended")
    drain(factory, registry(scripts("BBA")))
    left = {}
    for status in ("completed", "completed_with_limitations", "failed", "cancelled"):
        with factory.begin() as session:
            run = session.get(Run, run_id)
            run.status = status
            before = (run.status, run.stop_reason, run.version, run.report_version, run.execution_fence)
            council.finalize(session, run, reason="active_deadline_exceeded")
            left[status] = (run.status, run.stop_reason, run.version, run.report_version, run.execution_fence) == before
    assert left == {"completed": True, "completed_with_limitations": True, "failed": True, "cancelled": True}
    run_id = seed(factory, council_run_configuration(), suffix="deleted")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        session.get(Meeting, run.meeting_id).deleted_at = utcnow()
        council.finalize(session, run, reason="active_deadline_exceeded")
        assert run.status == "queued"


@pins("advance-stop", "advance-denial", "advance-pause")
def test_advance_finalizes_a_stop_request_ends_a_denied_run_and_leaves_a_paused_one_waiting(app, monkeypatch):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration(), suffix="stop")
    advanced(factory, run_id)
    with factory.begin() as session:
        session.get(Run, run_id).status = "cancel_requested"
    advanced(factory, run_id)
    with factory() as session:
        assert (session.get(Run, run_id).status, session.get(Run, run_id).stop_reason) == ("cancelled", "user_cancellation")
    from round_robin.orchestration import admission

    def denied(reason):
        def check(session, run, **keywords):
            raise BudgetDenied(reason)
        return check

    for suffix, reason, expected in (("paused", "dispatch_paused", "queued"), ("durable", "durability_compromised", "queued"), ("denied", "meeting_deleted", "failed")):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        monkeypatch.setattr(council, "admit_run", denied(reason))
        advanced(factory, run_id)
        monkeypatch.undo()
        with factory() as session:
            run = session.get(Run, run_id)
            assert run.status == expected and (run.stop_reason == reason if expected == "failed" else run.stop_reason is None), suffix
    assert admission.PAUSES == frozenset({"dispatch_paused", "durability_compromised"})


# --- orchestration/council_store.py ----------------------------------------------------------------------------------------


@pins("is-council", "pin-key", "adr-council-run")
def test_a_council_run_is_one_whose_configuration_dict_holds_its_protocol_version():
    assert council_store.is_council({"protocol_version": None}) and council_store.is_council({"protocol_version": "x", "a": 1})
    for value in ({}, {"protocol": "council-v1"}, [("protocol_version", "council-v1")], None, "protocol_version", type("D", (dict,), {})(protocol_version=1)):
        assert council_store.is_council(value) is False
    assert council_store.PIN_KEY == "protocol_version"


@pins("checked-row-takes", "checked-row-refuses")
def test_checked_row_takes_a_built_row_of_its_type_and_refuses_anything_else(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    with factory() as session:
        saved = session.get(Run, run_id)
        made, step = Run(id="run_made"), Step(id="step_made")
        assert council_store.checked_row(saved, Run) is saved and council_store.checked_row(made, Run) is made
        assert council_store.checked_row(step, Step) is step
        for value, kind in ((object.__new__(Run), Run), (object.__new__(Step), Step), (step, Run), (saved, Step), (SimpleNamespace(id="run_x"), Run),
                            (None, Run), ("run_x", Run), (made, "Run")):
            with pytest.raises(CouncilStateError):
                council_store.checked_row(value, kind)


@pins("seat-plan", "seat-plan-letter", "seat-plan-card", "seat-plan-vendor", "seat-plan-model", "seat-plan-capacity", "seat-plan-exact", "state-error", "max-model")
def test_a_seat_plan_holds_a_letter_a_card_a_provider_a_model_and_its_capacity():
    text = type("Text", (str,), {})
    card = type("Card", (SeatCard,), {})(NEUTRAL.lens, NEUTRAL.version, NEUTRAL.text, NEUTRAL.findings)
    assert [SeatPlan(letter, NEUTRAL, "openai", "m", SIMULATED).letter for letter in "ABCDE"] == list("ABCDE")
    assert SeatPlan("E", NEUTRAL, "google", "m" * 120, SIMULATED).model == "m" * 120 and SeatPlan("A", NEUTRAL, "anthropic", "m", SIMULATED).vendor == "anthropic"
    letters = [character for character in string.printable if character not in "ABCDE"] + ["AB", "", "a", "F", "\u0391"]
    for fields in ([(letter, NEUTRAL, "openai", "m") for letter in letters]
                   + [(text("A"), NEUTRAL, "openai", "m"), ("A", None, "openai", "m"), ("A", card, "openai", "m"), ("A", NEUTRAL, "mistral", "m"),
                      ("A", NEUTRAL, text("openai"), "m"), ("A", NEUTRAL, "openai", None), ("A", NEUTRAL, "openai", ""), ("A", NEUTRAL, "openai", "m" * 121),
                      ("A", NEUTRAL, "openai", "m\x00"), ("A", NEUTRAL, "openai", "m\ud800"), ("A", NEUTRAL, "openai", text("m"))]):
        with pytest.raises(CouncilStateError):
            SeatPlan(*fields, SIMULATED)
    for capacity in (None, 400_000, {"context_window": 400_000}, SimpleNamespace(**vars(SIMULATED))):
        with pytest.raises(CouncilStateError):
            SeatPlan("A", NEUTRAL, "openai", "m", capacity)
    assert issubclass(CouncilStateError, ValueError) and council_store.MAX_MODEL == 120


@pins("valuation-date", "valuation-type")
def test_the_valuation_date_is_the_first_admissions_day_in_the_frames_timezone():
    frame, _ = frame_and_pack()
    assert frame.timezone == "America/Phoenix"
    created = datetime(2026, 12, 20, 6, 30, tzinfo=timezone.utc)
    assert council_store.valuation_date(Run(first_admitted_at=None, created_at=created), frame) == date(2026, 12, 19)
    admitted = Run(first_admitted_at=datetime(2026, 12, 21, 7, 30), created_at=created)
    assert council_store.valuation_date(admitted, frame) == date(2026, 12, 21)
    assert council_store.valuation_date(Run(first_admitted_at=datetime(2026, 12, 21, 6, 30, tzinfo=timezone.utc), created_at=created), frame) == date(2026, 12, 20)
    for run_value in (SimpleNamespace(first_admitted_at=None, created_at=created), object.__new__(Run), Step(id="step_x")):
        with pytest.raises(CouncilStateError):
            council_store.valuation_date(run_value, frame)
    for frame_value in (None, SimpleNamespace(timezone=frame.timezone)):
        with pytest.raises(CouncilStateError):
            council_store.valuation_date(admitted, frame_value)


@pins("frame-rows", "frame-rows-type", "stored-rows")
def test_the_frame_rows_hold_the_frame_and_the_stored_rows_come_in_their_order(app):
    frame, _ = frame_and_pack()
    rows = council_store.frame_rows("run_x", frame)
    assert [type(row).__tablename__ for row in rows] == ["frames"] + ["frame_options"] * 3 + ["frame_criteria"] * 5
    assert rows[1].option_id == "O1" and rows[1].ordinal == 1 and rows[4].limit_kind == "budget" and rows[4].limit_value == "2500"
    duck = SimpleNamespace(**{item.name: getattr(frame, item.name) for item in dataclasses.fields(frame)})
    for arguments in ((1, frame), (None, frame), ("run_x", None), ("run_x", duck), (type("Text", (str,), {})("run_x"), frame)):
        with pytest.raises(CouncilStateError):
            council_store.frame_rows(*arguments)
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        cells, positions, quotes = council_store.stored_rows(session, run_id)
    assert [(row.seat_id, row.option_id, row.criterion_id) for row in cells] == sorted((row.seat_id, row.option_id, row.criterion_id) for row in cells)
    assert [(row.seat_id, row.rank) for row in positions] == sorted((row.seat_id, row.rank) for row in positions)
    assert [row.id for row in quotes] == sorted(row.id for row in quotes) and len(quotes) > 1


@pins("run-state", "run-state-type", "simulated-run", "simulated-run-type", "pinned", "pinned-type", "state-frame", "state-pack", "seat-lookup",
      "one-reader-reads")
def test_the_run_state_holds_typed_fields_and_reads_the_configuration_through_its_own_methods(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    run, state = loaded(factory, run_id)
    assert state.spec == QUICK and state.frame == frame_and_pack(run.input_snapshot)[0] and type(state.pack) is EvidencePack and state.simulated
    assert (state.run_id, state.framed, state.decided, state.steps, state.minutes) == (run_id, False, False, (), ())
    assert state.seat("B").vendor == "anthropic" and [state.seat(letter).letter for letter in "ABC"] == ["A", "B", "C"]
    for letter in ("D", "", None, ["B"], type("Text", (str,), {})("B")):
        with pytest.raises(CouncilStateError):
            state.seat(letter)
    for name, value in (("run_id", 1), ("spec", None), ("frame", None), ("pack", ()), ("valuation_date", datetime.now()), ("simulated", 1), ("seats", [state.seats[0]]),
                        ("seats", ("A",)), ("steps", []), ("framed", None), ("decided", 0), ("minutes", [])):
        with pytest.raises(CouncilStateError):
            dataclasses.replace(state, **{name: value})
    # A seat that is not a SeatPlan, at each place, is refused.
    for where in range(3):
        seats = list(state.seats)
        seats[where] = seats[where].letter
        with pytest.raises(CouncilStateError):
            dataclasses.replace(state, seats=tuple(seats))
    assert CouncilRunState.simulated_run(Run(configuration={})) and CouncilRunState.simulated_run(Run(configuration={"mode": "simulated"}))
    assert not CouncilRunState.simulated_run(Run(configuration={"mode": "live"})) and not CouncilRunState.simulated_run(Run(configuration={"mode": "paused"}))
    from round_robin.deliberation.agenda import build_pack
    assert state.valuation_date == council_store.valuation_date(run, state.frame) and state.pack == build_pack(state.frame, (), valuation_date=state.valuation_date)
    # A quote line held until mid-2026 makes the pack depend on its valuation date: it is valued on the run's.
    dated = brief()
    dated["options"][0]["cost_components"][0]["quote_valid_until"] = "2026-06-30"
    _, held = loaded(factory, seed(factory, council_run_configuration(), payload=dated, suffix="dated"))
    assert held.pack == build_pack(held.frame, (), valuation_date=held.valuation_date) != build_pack(held.frame, (), valuation_date=date(2026, 1, 1))
    assert CouncilRunState.pinned(Run(configuration=dict(QUICK.pin)))
    assert not CouncilRunState.pinned(Run(configuration={**QUICK.pin, "spec_id": "council-quick-v999"})) and not CouncilRunState.pinned(Run(configuration=["x"]))
    for call in (CouncilRunState.simulated_run, CouncilRunState.pinned):
        for value in (SimpleNamespace(configuration={}), object.__new__(Run), Step(id="step_x")):
            with pytest.raises(CouncilStateError):
                call(value)
    for configuration in (None, ["mode"], "simulated"):
        with pytest.raises(CouncilStateError):
            CouncilRunState.simulated_run(Run(configuration=configuration))


@pins("load-seats", "load-refuses-pin", "load-refuses-brief", "load-refuses-row", "load-refuses-seats", "load-refuses-frame", "seat-plans",
      "seat-plans-model", "seat-plans-card")
def test_load_seats_each_seat_on_its_provider_and_refuses_a_state_that_does_not_fit(app, monkeypatch):
    factory = app.state.session_factory
    configuration = council_run_configuration()
    run_id = seed(factory, {**configuration, "models": {"openai": "model-o", "anthropic": "model-a", "google": "model-g"}})
    _, state = loaded(factory, run_id)
    assert [(seat.letter, seat.vendor, seat.model) for seat in state.seats] == [("A", "openai", "model-o"), ("B", "anthropic", "model-a"), ("C", "google", "model-g")]
    for suffix, change in (("pin", {"spec_hash": "0" * 64}), ("models", {"models": "none"}), ("model", {"models": {**configuration["models"], "anthropic": 7}})):
        changed = seed(factory, {**configuration, **change}, suffix=suffix)
        with factory() as session, pytest.raises(ValueError) as refused:
            CouncilRunState.load(session, session.get(Run, changed))
        assert (type(refused.value) is CouncilStateError) == (suffix != "pin"), suffix
    refused = seed(factory, configuration, payload=brief(hard_requirements=[{"id": "requirement_floor", "description": "At least USD 100.", "origin": "fictional",
                                                                              "metric": "total_cost", "operator": "gte", "threshold": "100"}]), suffix="frame")
    with factory() as session, pytest.raises(ValueError) as unframed:
        CouncilRunState.load(session, session.get(Run, refused))
    assert type(unframed.value) is not CouncilStateError
    with factory() as session:
        for value in (None, SimpleNamespace(**{name: getattr(session.get(Run, run_id), name) for name in ("id", "configuration", "input_snapshot")}),
                      object.__new__(Run)):
            with pytest.raises(CouncilStateError):
                CouncilRunState.load(session, value)
    from round_robin.deliberation.packets import SeatCard as Card
    monkeypatch.setattr(council_store, "CARDS", {("neutral", "neutral-v1"): Card("neutral", "neutral-v1", "Another text.", 6)})
    with factory() as session, pytest.raises(CouncilStateError):
        CouncilRunState.load(session, session.get(Run, run_id))
    monkeypatch.undo()
    advanced(factory, run_id)
    with factory.begin() as session:
        session.get(CouncilFrame, run_id).question = "Another question."
    with factory() as session, pytest.raises(CouncilStateError):
        CouncilRunState.load(session, session.get(Run, run_id))


@pins("seat-plans", "seat-plans-capacity", "seat-plans-type", "seat-plans-model", "seat-plans-card")
def test_seat_plans_seat_each_seat_on_its_provider_and_refuse_another_type_a_model_no_seat_takes_or_another_card(monkeypatch):
    from collections import OrderedDict
    configuration = council_run_configuration()
    models = {"openai": "model-o", "anthropic": "model-a", "google": "model-g"}
    seats = CouncilRunState.seat_plans(QUICK, {**configuration, "models": models})
    assert [(seat.letter, seat.card, seat.vendor, seat.model) for seat in seats] == [("A", NEUTRAL, "openai", "model-o"), ("B", NEUTRAL, "anthropic", "model-a"),
                                                                                        ("C", NEUTRAL, "google", "model-g")]
    assert CouncilRunState.seat_plans(QUICK, {**configuration, "models": {**models, "google": "g" * 120}})[2].model == "g" * 120
    # Each seat takes the capacity of its own vendor's model: a simulated run's the largest, and a funded live run's what it states.
    funded = live_configuration()
    for window, vendor in enumerate(PROVIDERS, 300_001):
        funded["capabilities"][vendor]["context_window_tokens"] = window
    assert [seat.capacity for seat in seats] == [SIMULATED] * 3
    assert [seat.capacity for seat in CouncilRunState.seat_plans(QUICK, funded)] == [CapacityModel(window, 16_384) for window in (300_001, 300_002, 300_003)]
    refused = {"a ProtocolSpec subclass": (type("Sub", (ProtocolSpec,), {})(QUICK.document), configuration), "a dict subclass": (QUICK, OrderedDict(configuration)),
               "a model of 121 characters": (QUICK, {**configuration, "models": {**models, "google": "g" * 121}}),
               "no models": (QUICK, {key: value for key, value in configuration.items() if key != "models"}),
               "a model that is not text": (QUICK, {**configuration, "models": {**models, "anthropic": 7}}),
               "a funded live model with no context window": (QUICK, {**funded, "capabilities": {**funded["capabilities"], "google": {"structured_text": True}}})}
    for label, (spec, given) in refused.items():
        with pytest.raises(CouncilStateError):
            CouncilRunState.seat_plans(spec, given)
    # A model table that is not exactly a dict names no model a SeatPlan takes.
    with pytest.raises(CouncilStateError):
        CouncilRunState.seat_plans(QUICK, {**configuration, "models": OrderedDict(models)})
    # A spec takes one to five seats: seat i (from 0) sits on PROVIDERS[i % 3], so D is on openai and E on anthropic.
    seat = json.loads(QUICK.document)["seats"][0]
    for count in (4, 5):
        spec = spec_variant(seats=[{**seat, "seat": letter} for letter in "ABCDE"[:count]], calls=count)
        assert [(plan.letter, plan.vendor, plan.model) for plan in CouncilRunState.seat_plans(spec, {**configuration, "models": models})] == \
               [(letter, vendor, models[vendor]) for letter, vendor in zip("ABCDE", ("openai", "anthropic", "google", "openai", "anthropic"))][:count]
    monkeypatch.setattr(council_store, "CARDS", {("neutral", "neutral-v1"): SeatCard("neutral", "neutral-v1", "Another text.", 6)})
    with pytest.raises(CouncilStateError):
        CouncilRunState.seat_plans(QUICK, configuration)


# --- orchestration/council_steps.py ---------------------------------------------------------------------------------------


@pins("request", "request-timeout", "request-packet", "request-contract", "request-calls", "request-floor", "request-clock", "request-type",
      "adr-request-limits", "doc-operations-effort", "doc-adr0007")
def test_an_openings_request_follows_its_pinned_stage_and_is_refused_as_its_docstring_says(app, monkeypatch):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    run, state = loaded(factory, run_id)
    step = state.steps[0]
    request = council_steps.opening_request(state, run, step, margin=25, floor=60)
    stage = QUICK.stage("opening")
    assert (request.max_output_tokens, request.reasoning_effort, request.card, request.role_slot, request.run_id, request.step_id, request.contract) == \
           (stage.max_output_tokens, stage.effort, NEUTRAL, "A", run_id, step.id, "rr_opening_v1")
    assert request.timeout_seconds == stage.ceiling_seconds
    # An opening is not a stage of STAGE_REQUESTS, and its request's effort and cap are its pinned stage's whatever per-stage
    # efforts the run's configuration freezes (stage_efforts and the stage_requests made from them).
    from round_robin.providers.base import STAGE_REQUESTS, stage_requests
    efforts = {name: "high" for name in STAGE_REQUESTS}
    configured = Run(id=run_id, active_seconds=0, active_started_at=None,
                     configuration={**run.configuration, "stage_efforts": efforts, "stage_requests": stage_requests(efforts)})
    sent = council_steps.opening_request(state, configured, step, margin=25, floor=60)
    assert "opening" not in STAGE_REQUESTS and (sent.reasoning_effort, sent.max_output_tokens) == (stage.effort, stage.max_output_tokens)
    # With no active time used, the margin that leaves 100 seconds sends 100, and the one that leaves exactly the floor sends
    # the floor; one second more is refused.
    still = Run(id=run_id, active_seconds=0, active_started_at=None)
    assert [council_steps.opening_request(state, still, step, margin=QUICK.active_seconds - left, floor=60).timeout_seconds for left in (100, 60)] == [100, 60]
    with pytest.raises(BudgetDenied, match="^deadline_infeasible$"):
        council_steps.opening_request(state, still, step, margin=QUICK.active_seconds - 59, floor=60)
    # A margin that is a float is subtracted as it is: half a second short of the floor is refused too.
    with pytest.raises(BudgetDenied, match="^deadline_infeasible$"):
        council_steps.opening_request(state, still, step, margin=QUICK.active_seconds - 59.5, floor=60)
    with pytest.raises(BudgetDenied, match="^clock_regression$"):
        council_steps.opening_request(state, Run(id=run_id, active_seconds=0, active_started_at=utcnow() + timedelta(hours=1)), step, margin=25, floor=60)
    with pytest.raises(BudgetDenied, match="^invalid_frozen_inputs$"):
        council_steps.opening_request(state, run, Step(id="step_x", role_slot_id="A", packet_sha256="0" * 64), margin=25, floor=60)
    from round_robin.deliberation import schemas
    monkeypatch.setattr(council_steps, "schema_bytes", lambda name: b"{}")
    with pytest.raises(BudgetDenied, match="^invalid_frozen_inputs$"):
        council_steps.opening_request(state, run, step, margin=25, floor=60)
    monkeypatch.undo()
    assert schemas.OPENING == "rr_opening_v1"
    spent = dataclasses.replace(state, steps=tuple(SimpleNamespace(calls=1, status="succeeded") for _ in range(3)))
    with pytest.raises(BudgetDenied, match="^step_call_limit$"):
        council_steps.opening_request(spent, run, step, margin=25, floor=60)
    assert council_steps.opening_request(dataclasses.replace(state, steps=tuple(SimpleNamespace(calls=1, status="succeeded") for _ in range(2))), run, step,
                                         margin=25, floor=60).timeout_seconds == stage.ceiling_seconds
    for arguments in ((None, run, step, 25, 60), (state, run, step, -1, 60), (state, run, step, 25, 0), (state, run, step, True, 60),
                      (state, run, step, 25, float("nan")), (state, run, step, 86_401, 60), (state, run, step, 25, 86_401), (state, step, step, 25, 60),
                      (state, run, run, 25, 60), (state, SimpleNamespace(**{name: getattr(run, name) for name in ("id", "active_seconds", "active_started_at")}), step,
                                                   25, 60), (state, run, SimpleNamespace(id=step.id, role_slot_id="A", packet_sha256=step.packet_sha256), 25, 60)):
        with pytest.raises(CouncilStateError):
            council_steps.opening_request(arguments[0], arguments[1], arguments[2], margin=arguments[3], floor=arguments[4])
    assert council_steps.opening_request(state, run, step, margin=0, floor=1).timeout_seconds == stage.ceiling_seconds
    assert council_steps.opening_request(state, still, step, margin=24.5, floor=60.5).timeout_seconds == stage.ceiling_seconds
    # The bounds take MAX_ACTIVE_SECONDS itself: such a margin or floor is one the call takes, and no timeout then fits.
    from round_robin.deliberation.spec import MAX_ACTIVE_SECONDS
    for margin, floor in ((MAX_ACTIVE_SECONDS, 60), (25, MAX_ACTIVE_SECONDS)):
        with pytest.raises(BudgetDenied, match="deadline_infeasible"):
            council_steps.opening_request(state, run, step, margin=margin, floor=floor)


NOW = datetime(2027, 3, 1, 12, 0, tzinfo=timezone.utc)


def spec_variant(**changes) -> ProtocolSpec:
    """council-quick-v1's document renamed council-quick-v905, with ``changes`` (a stage key changes its stage)."""
    document = json.loads(QUICK.document)
    stage_keys = set(document["stages"][0])
    stage = {**document["stages"][0], **{key: value for key, value in changes.items() if key in stage_keys}}
    return ProtocolSpec(spec_document({**document, "spec_id": "council-quick-v905", "stages": [stage],
                                       **{key: value for key, value in changes.items() if key not in stage_keys}}))


@pins("request-timeout", "request-floor", "adr-request-timeout")
def test_an_openings_timeout_is_the_least_of_its_ceiling_and_the_specs_active_time_left_over_the_time_spent(app, monkeypatch):
    # Each case runs on a fixed clock (orchestration/budget.py utcnow), so each timeout is exact. The oracle is the
    # docstring's: the least of the stage's time ceiling and the spec's active time left after the margin, and
    # deadline_infeasible when that is under the floor.
    from round_robin.orchestration import budget
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    _, state = loaded(factory, run_id)
    step = state.steps[0]
    monkeypatch.setattr(budget, "utcnow", lambda: NOW)

    def oracle(spec: ProtocolSpec, spent: float, margin: float, floor: float):
        left = spec.active_seconds - spent - margin
        return "deadline_infeasible" if left < floor else min(spec.stage("opening").ceiling_seconds, left)

    wrong, checked = [], 0
    for spec in (QUICK, spec_variant(active_seconds=120, ceiling_seconds=100), spec_variant(active_seconds=1200)):
        current = dataclasses.replace(state, spec=spec)
        for spent in (0, 0.5, 1, 30, 100, 150, 200, 214, 214.5, 215, 215.5, 216, 250, 299, 300, 301, 700, 1000):
            for margin, floor in ((25, 60), (0, 1), (10, 30.5)):
                # The time spent wholly before a pause (the run's active_seconds), wholly since its clock started, or split.
                for frozen in (spent, 0, spent / 2):
                    run = Run(id=run_id, active_seconds=frozen, active_started_at=None if frozen == spent else NOW - timedelta(seconds=spent - frozen))
                    try:
                        got = council_steps.opening_request(current, run, step, margin=margin, floor=floor).timeout_seconds
                    except BudgetDenied as denial:
                        got = str(denial)
                    checked += 1
                    if got != oracle(spec, spent, margin, floor):
                        wrong.append((spec.active_seconds, spent, frozen, margin, floor, got))
    assert wrong == [] and checked == 486


@pins("kept-empty", "kept-type", "kept-records")
def test_kept_opening_salvages_any_adapters_text_and_records_the_salvage():
    frame, pack = frame_and_pack()
    request = CouncilRequest("run_x", "step_x", "opening", "A", frame, pack, 16_000, 60)
    from round_robin.deliberation.simulator import ScriptedSeat
    text = ScriptedSeat("A", scripts("BBA")["A"], 0).opening(frame, pack, NEUTRAL)
    result = ProviderResult(None, Decimal("0"), {"input_tokens": 0}, True, "openai", "model", None, text)
    record, salvaged = council_steps.kept_opening(request, result)
    assert record["contract"] == "rr_opening_v1" and json.loads(record["contribution"])["ranking"][0] == "O2" and record["salvage"] == salvaged
    assert set(salvaged) == {"rules", "repair", "unsupported", "not_assessed", "tokens", "target"} and salvaged["target"] == request.scope.target
    for raw in (None, 7, b"{}"):
        empty, recorded = council_steps.kept_opening(request, dataclasses.replace(result, raw_text=raw))
        assert empty is None and recorded["rules"] == {"not_json": 1}
    assert council_steps.kept_opening(request, dataclasses.replace(result, raw_text="[1]"))[0] is None
    duck = SimpleNamespace(contract=request.contract, scope=request.scope)
    for arguments in ((None, result), (request, None), (request, SimpleNamespace(**vars(result))), (duck, result)):
        with pytest.raises(CouncilStateError):
            council_steps.kept_opening(*arguments)


@pins("deferring", "simulated-advisers", "simulated-advisers-defer", "adr-simulated")
def test_the_simulated_advisers_rank_defer_first_and_rate_each_cell_unknown_with_no_evidence():
    frame, pack = frame_and_pack()
    adapter = council_steps.simulated_advisers("anthropic")
    assert type(adapter) is ScriptedCouncilProvider and sorted(adapter.seats) == ["A", "B", "C", "D", "E"] and adapter.provider == "anthropic"
    assert council_steps.DEFERRING.ranking == (DEFER,) and council_steps.DEFERRING.readings == ()
    answers = {letter: json.loads(adapter.generate(CouncilRequest("run_x", "step_x", "opening", letter, frame, pack, 16_000, 60)).raw_text, parse_float=Decimal)
               for letter in "ABC"}
    for answer in answers.values():
        assert answer["ranking"][0] == DEFER and len(answer["cells"]) == 15
        assert {(cell["verdict"], len(cell["quotes"]), len(cell["calculations"])) for cell in answer["cells"]} == {("unknown", 0, 0)}
    # Each seat's lean is its own draw from its seed (0 for each seat): the first seat's is pinned.
    assert answers["A"]["p_best"] == [Decimal("0.7405"), Decimal("0.145"), Decimal("0.0687"), Decimal("0.0458")]


# --- api/council_views.py ------------------------------------------------------------------------------------------------


@pins("decision-route", "decision-route-checks", "board-route", "route-refusals-404", "council-reader-checks", "adr-council-routes", "adr-council-routes-503",
      "decision-rows")
def test_the_council_routes_read_a_verified_decision_and_board_and_refuse_the_rest(app):
    from round_robin.api.auth import require_owner
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        assert client.get(f"/api/runs/{run['id']}/decision").json()["error"]["code"] == "report_pending"
        early = client.get(f"/api/runs/{run['id']}/board").json()
        assert early["decided"] is False and early["decision_board_sha256"] is None
        drain(factory, registry(scripts("BBA")))
        decided = client.get(f"/api/runs/{run['id']}/decision").json()
        assert decided["kind"] == council.KIND and client.get(f"/api/runs/{run['id']}/board").json()["decision_board_sha256"] == decided["board_sha256"]
        legacy = start(client, council=False)
        for route in ("decision", "board"):
            assert client.get(f"/api/runs/{legacy['id']}/{route}").status_code == 404
            for missing in ("run_missing", "run_" + "x" * 300, "run_\u00e9\u4e2d"):
                assert client.get(f"/api/runs/{missing}/{route}").status_code == 404, (missing, route)
        app.dependency_overrides[require_owner] = lambda: "owner_other"
        assert client.get(f"/api/runs/{run['id']}/decision").status_code == 404 and client.get(f"/api/runs/{run['id']}/board").status_code == 404
        app.dependency_overrides.clear()
        with factory.begin() as session:
            session.scalar(select(Step).where(Step.run_id == run["id"], Step.role_slot_id == "A")).result_json = {"edited": True}
        assert client.get(f"/api/runs/{run['id']}/decision").status_code == 503
        assert client.get(f"/api/runs/{run['id']}/board").status_code == 503


# --- the hostile sweep ------------------------------------------------------------------------------------------------------


def calls(session, saved: Run, asked: tuple = (None, None, None)) -> dict:
    """Each call the sweep runs: each public call of the three orchestration modules, PreflightRequest, the preflight
    helpers and api/events.py council_validity, with valid arguments, the arguments the sweep replaces, and the errors it
    refuses with. ``saved`` is a council run's row in ``session``, and ``asked`` the state, the run's row and the clerk's
    waiting step of a meeting that asks its clerk."""
    frame, pack = frame_and_pack()
    clerks = clerk_request(frame, pack, *scripted(frame, pack, scripts("BBA")))
    request = CouncilRequest("run_x", "step_x", "opening", "A", frame, pack, 16_000, 60)
    result = ProviderResult(None, Decimal("0"), {}, True, "openai", "model", None, "{}")
    seats = tuple(SeatPlan(letter, NEUTRAL, vendor, "m", SIMULATED) for letter, vendor in zip("ABC", PROVIDERS))
    state = CouncilRunState("run_x", QUICK, frame, pack, date(2026, 12, 20), True, seats, (), False, False)
    run = Run(id="run_x", active_seconds=0, active_started_at=None, configuration={}, first_admitted_at=None, created_at=datetime(2026, 12, 20, tzinfo=timezone.utc))
    from round_robin.deliberation.packets import opening_packet
    step = Step(id="step_x", role_slot_id="A", packet_sha256=opening_packet(frame, pack, NEUTRAL).packet_sha256)
    state_fields = {item.name: getattr(state, item.name) for item in dataclasses.fields(CouncilRunState)}
    settings = Settings()
    from fastapi import HTTPException

    def preflight_request(protocol, depth):
        return PreflightRequest.model_validate({"command_id": str(uuid4()), "expected_draft_revision": 1, "protocol": protocol, "depth": depth})

    draft = SimpleNamespace(payload=brief(), parent_run_id=None)
    content = {"valuation_timezone": "America/Phoenix", "decision": {"readiness": "conditional", "decision_valid_through": "2027-01-20"}}
    return {
        "is_council": (council_store.is_council, {"configuration": {"protocol_version": "council-v1"}}, ("configuration",), ()),
        "checked_row": (council_store.checked_row, {"value": run, "kind": Run}, ("value", "kind"), (CouncilStateError,)),
        "SeatPlan": (SeatPlan, {"letter": "A", "card": NEUTRAL, "vendor": "openai", "model": "m", "capacity": SIMULATED}, ("letter", "card", "vendor", "model", "capacity"),
                     (CouncilStateError,)),
        "CouncilRunState": (CouncilRunState, state_fields, tuple(state_fields), (CouncilStateError,)),
        "simulated_run": (CouncilRunState.simulated_run, {"run": run}, ("run",), (CouncilStateError,)),
        "pinned": (CouncilRunState.pinned, {"run": run}, ("run",), (CouncilStateError,)),
        "seat_plans": (CouncilRunState.seat_plans, {"spec": QUICK, "configuration": council_run_configuration()}, ("spec", "configuration"),
                       (CouncilStateError,)),
        "load": (lambda run: CouncilRunState.load(session, run), {"run": saved}, ("run",), (CouncilStateError,)),
        "run_documents": (lambda manifest, selected: council_store.run_documents(session, manifest, selected, meeting_id="meeting_x", owner_id="owner_x"),
                          {"manifest": [], "selected": []}, ("manifest", "selected"), (CouncilStateError,)),
        "valuation_date": (council_store.valuation_date, {"run": run, "frame": frame}, ("run", "frame"), (CouncilStateError,)),
        "frame_rows": (council_store.frame_rows, {"run_id": "run_x", "frame": frame}, ("run_id", "frame"), (CouncilStateError,)),
        "refusal": (council.refusal, {"spec": QUICK}, ("spec",), (CouncilStateError,)),
        "next_action": (council.next_action, {"state": state}, ("state",), (CouncilStateError,)),
        "opening_request": (council_steps.opening_request, {"state": state, "run": run, "step": step, "margin": 25, "floor": 60},
                            ("state", "run", "step", "margin", "floor"), (CouncilStateError,)),
        "kept_opening": (council_steps.kept_opening, {"request": request, "result": result}, ("request", "result"), (CouncilStateError,)),
        "minutes_request": (lambda state, run, step, margin, floor: council_steps.minutes_request(session, state, run, step, margin=margin, floor=floor),
                            {"state": asked[0], "run": asked[1], "step": asked[2], "margin": 25, "floor": 60}, ("state", "run", "step", "margin", "floor"), (CouncilStateError,)),
        "kept_minutes": (council_steps.kept_minutes, {"request": clerks, "result": result}, ("request", "result"), (CouncilStateError,)),
        "clerk_vendor": (council_store.clerk_vendor, {"state": asked[0]}, ("state",), (CouncilStateError,)),
        "simulated_advisers": (council_steps.simulated_advisers, {"provider": "openai"}, ("provider",), (ValueError,)),
        "PreflightRequest": (preflight_request, {"protocol": "council-v1", "depth": "quick"}, ("protocol", "depth"), (ValidationError,)),
        "council_configuration": (lambda mode, depth: preflight_module.council_configuration(settings, mode, depth), {"mode": "simulated", "depth": "quick"},
                                  ("mode", "depth"), (SpecError,)),
        "configuration_for": (lambda mode, protocol, depth: preflight_module.configuration_for(settings, mode, protocol, depth),
                              {"mode": "simulated", "protocol": "council-v1", "depth": "quick"}, ("mode", "protocol", "depth"), (SpecError,)),
        "pinned_depth": (preflight_module.pinned_depth, {"configuration": council_run_configuration()}, ("configuration",), (HTTPException,)),
        "council_input_error": (lambda configuration: preflight_module.council_input_error(draft, [], configuration, ()), {"configuration": council_run_configuration()},
                                ("configuration",), ()),
        "council_validity": (events_module.council_validity, {"content": content}, ("content",), ()),
    }


@pins("refusing")
def test_refusing_raises_the_councils_error_in_place_of_any_other_and_keeps_its_own():
    with pytest.raises(CouncilStateError) as refused:
        council_store.refusing(lambda: 1 / 0)()
    assert type(refused.value.__cause__) is ZeroDivisionError
    own = CouncilStateError("its own")
    with pytest.raises(CouncilStateError) as kept:
        council_store.refusing(lambda: (_ for _ in ()).throw(own))()
    assert kept.value is own and council_store.refusing(lambda value: value + 1)(1) == 2


@pins("refusing", "council-configuration-refused", "configuration-for-refused", "pinned-depth-stale", "checked-row-refuses", "seat-plans-type",
      "council-validity-refused", "kept-minutes-type", "minutes-request-type", "clerk-vendor-type")
def test_each_public_call_refuses_each_hostile_value_with_its_own_error(app):
    hostile = hostile_values()
    assert {"an unbuilt Run", "an unbuilt Step"} <= set(hostile)
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    asked = seed(factory, {**council_run_configuration(), **WITH_CLERK.pin}, suffix="asked")
    with factory.begin() as session:
        # One meeting runs at a time (orchestration/admission.py): the other one waits while this one asks its clerk.
        session.get(Run, run_id).status = "awaiting_input"
    clerk = to_clerk(factory, asked, registry(scripts("BBA")))
    failures, checked = [], 0
    with factory() as session:
        meeting = (CouncilRunState.load(session, session.get(Run, asked)), session.get(Run, asked), session.get(Step, clerk))
        for name, (call, arguments, swept, errors) in calls(session, session.get(Run, run_id), meeting).items():
            call(**arguments)
            for argument in swept:
                for label, value in hostile.items():
                    checked += 1
                    try:
                        found = call(**{**arguments, argument: value})
                    except errors:
                        continue
                    except Exception as error:  # noqa: BLE001 - the sweep reports each other error
                        failures.append(f"{name}({argument}={label}): {type(error).__name__}")
                        continue
                    if name == "council_input_error" and found is not None and found[0] != "protocol_spec_unsupported":
                        failures.append(f"{name}({argument}={label}): {found[0]}")
                    if name == "council_validity" and found != (None, None, None):
                        failures.append(f"{name}({argument}={label}): {found!r}")
    assert failures == [] and checked > 3000


def test_the_sweep_covers_each_public_call_of_the_three_modules():
    public = {name for module in (council, council_store, council_steps) for name in module.__all__
              if callable(getattr(module, name)) and not inspect.isclass(getattr(module, name)) or name in ("SeatPlan", "CouncilRunState")}
    on_rows = {"advance": "test_quick_e2e.py and the advance test above", "finalize": "the finalize test above", "board_view": "the board test above",
               "compile_board": "the board test above", "stored_record": "test_decision_record.py's damage table",
               "clerk_repair": "test_clerk_contract.py's clerk table and repair test", "record_frame": "the first-advance test above", "stored_rows": "the frame rows test above",
               **dict.fromkeys(("decision_rows", "owner_attestations", "standing"), "test_owner_attestations.py"),
               "refusing": "each call it wraps above"}
    swept = set(calls(None, None))
    assert public <= swept | set(on_rows) and public & set(on_rows) == set(on_rows)
    assert swept - public == {"simulated_run", "pinned", "seat_plans", "load", "PreflightRequest", "council_configuration", "configuration_for",
                              "pinned_depth", "council_input_error", "council_validity"}


@pins("modes", "council-configuration-refused", "configuration-for-refused")
def test_the_preflight_modes_are_those_preflight_requests_take_and_the_helpers_refuse_any_other_mode_or_protocol():
    from typing import get_args
    assert preflight_module.MODES == ("simulated", "live") and set(get_args(PreflightRequest.model_fields["mode"].annotation)) == set(preflight_module.MODES)
    settings = Settings()
    text = type("Text", (str,), {})
    for mode in ("live", "simulated"):
        assert preflight_module.configuration_for(settings, mode, None, None)["mode"] == mode
        assert preflight_module.configuration_for(settings, mode, "council-v1", "quick")["protocol"] == "council-v1"
    for mode in ("paused", "", None, text("simulated"), "Simulated"):
        for call in (lambda: preflight_module.council_configuration(settings, mode, "quick"), lambda: preflight_module.configuration_for(settings, mode, None, None),
                     lambda: preflight_module.configuration_for(settings, mode, "council-v1", "quick")):
            with pytest.raises(SpecError):
                call()
    # Among the values, near misses of council-v1 (another version, a character less or more, another case, a space at either
    # end, and a fullwidth digit, which Unicode normalization (NFKC) would make its 1) and of quick (another case, a space at
    # either end).
    for protocol in ("council-v2", "council-v10", "council-v", "Council-V1", " council-v1", "council-v1 ", "council-v\uff11", "", "independent_review_provisional",
                     text("council-v1"), 1):
        with pytest.raises(SpecError):
            preflight_module.configuration_for(settings, "simulated", protocol, "quick")
    for depth in ("standard", "Quick", " quick", "quick ", None, text("quick")):
        with pytest.raises(SpecError):
            preflight_module.council_configuration(settings, "simulated", depth)


# --- the edges of the executor's paths -------------------------------------------------------------------------------------


@pins("frame-spawn", "frame-rows")
def test_framing_spawns_only_the_missing_openings(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    with factory() as session:
        run = session.get(Run, run_id)
        state = CouncilRunState.load(session, run)
    early = SimpleNamespace(role_slot_id="A", status="pending")
    with factory.begin() as session:
        from round_robin.orchestration.admission import admit_run
        run = session.get(Run, run_id)
        admit_run(session, run)
        council._frame(session, run, dataclasses.replace(state, steps=(early,)))
    with factory() as session:
        assert sorted(step.role_slot_id for step in session.scalars(select(Step).where(Step.run_id == run_id))) == ["B", "C"]
    assert run_events(factory, run_id)[-1] == ("stage.started", {"stage": "opening", "roles": ["B", "C"]})
    # With each set of openings already there (none, one or two of A, B and C), framing spawns the others alone. admit_run
    # admits no run while another runs (orchestration/admission.py), so each run ends before the next is framed.
    wrong = []
    for there in (found for size in range(3) for found in itertools.combinations("ABC", size)):
        with factory.begin() as session:
            session.get(Run, run_id).status = "failed"
        run_id = seed(factory, council_run_configuration(), suffix="there_" + ("".join(there) or "none"))
        _, state = loaded(factory, run_id)
        with factory.begin() as session:
            run = session.get(Run, run_id)
            admit_run(session, run)
            council._frame(session, run, dataclasses.replace(state, steps=tuple(SimpleNamespace(role_slot_id=letter, status="pending") for letter in there)))
        missing = [letter for letter in "ABC" if letter not in there]
        with factory() as session:
            spawned = sorted(step.role_slot_id for step in session.scalars(select(Step).where(Step.run_id == run_id)))
        if (spawned, run_events(factory, run_id)[-1]) != (missing, ("stage.started", {"stage": "opening", "roles": missing})):
            wrong.append((there, spawned))
    assert wrong == []
    from round_robin.domain.frame import Criterion, LeadTime
    frame, _ = frame_and_pack()
    timed = dataclasses.replace(frame, criteria=(*frame.criteria, Criterion("K6", "Delivered within 30 days", 6, True, LeadTime(30))))
    assert (council_store.frame_rows("run_x", timed)[-1].limit_kind, council_store.frame_rows("run_x", timed)[-1].limit_value) == ("lead_time", "30")


@pins("decide-verify", "decide-store", "finalize-decides", "publish-store", "board-compile-openings", "run-state", "kept", "kept-records", "state-rest",
      "doc-adr0025")
def test_a_findings_quotes_are_verified_and_stored_and_a_stored_decision_is_published_without_deciding_again(app, monkeypatch):
    from backend.tests.council.meeting_support import answers
    from round_robin.deliberation.simulator import ScriptedSeat
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    _, state = loaded(factory, run_id)
    frame, pack = state.frame, state.pack
    texts = {}
    for index, (letter, script) in enumerate(sorted(scripts("BBA").items())):
        answer = json.loads(ScriptedSeat(letter, script, index).opening(frame, pack, NEUTRAL))
        answer["findings"] = [{"options": ["O1"], "quotes": [{"evidence": "E7", "text": "both purchased systems meet the stated workflow need"},
                                                              {"evidence": "E7", "text": "A sentence the fact does not hold."}],
                               "calculations": [], "text": "Both systems meet the workflow need."}]
        # Each seat also states Option B's lowest possible cost, a number that only calculation C2 states: A cites C1 and C2
        # and B cites C2 and C3, and each one's quote verifies (by the second calculation and by the first); C cites C1 alone,
        # and its quote does not.
        answer["findings"].append({"options": ["O2"], "quotes": [{"evidence": "E7", "text": "both purchased systems meet the stated workflow need"}],
                                   "calculations": {"A": ["C1", "C2"], "B": ["C2", "C3"], "C": ["C1"]}[letter],
                                   "text": "Option B's lowest possible cost is 1,840.00 USD."})
        answer["unknowns"] = [{"options": [], "criteria": [], "text": "Whether staff need training.", "decisive": False}]
        texts[letter] = json.dumps(answer)
    # Seat C ranks nothing the decision holds: its opening is kept with no position, so it does not vote.
    texts["C"] = json.dumps({**json.loads(texts["C"]), "ranking": ["Something else entirely"], "p_best": []})
    drain(factory, answers(texts))
    with factory() as session:
        board = council.compile_board(session, CouncilRunState.load(session, session.get(Run, run_id)))
        assert [(item.raised_by, item.text) for item in board.unknowns] == [(letter, "Whether staff need training.") for letter in "ABC"]
        quotes = [(item.seat_id, item.outcome, item.id.rpartition("-")[0].rpartition("-")[2])
                  for item in session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run_id, CouncilQuote.option_id.is_(None)))]
        cell_quotes = [(item.seat_id, item.outcome, item.id.rpartition("-")[0].rpartition("-")[2][0])
                       for item in session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run_id, CouncilQuote.option_id.is_not(None)))]
        positions = {item.seat_id for item in session.scalars(select(CouncilPosition).where(CouncilPosition.run_id == run_id))}
        cells = {item.seat_id for item in session.scalars(select(CouncilCell).where(CouncilCell.run_id == run_id))}
        ids = {item.id for item in session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run_id))}
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("completed_with_limitations", "openings_incomplete")
    by = steps(factory, run_id)
    assert {f"{by[letter].id}-f0-q{place}" for letter in "ABC" for place in (0, 1)} <= ids
    assert sorted(quotes) == sorted([(letter, outcome, "f0") for letter in "ABC" for outcome in ("verified", "mismatch")]
                                    + [("A", "verified", "f1"), ("B", "verified", "f1"), ("C", "numbers_missing", "f1")])
    assert {letter for letter, _, _ in cell_quotes} == {"A", "B", "C"} and {outcome for _, outcome, _ in cell_quotes} == {"verified"}
    assert {kind for _, _, kind in cell_quotes} == {"c"}
    assert positions == {"A", "B"} and cells == {"A", "B", "C"} and by["C"].status == "succeeded"
    # A decision stored without its report version (a later publication) is published as it is, not decided again.
    def reopened(session):
        run = session.get(Run, run_id)
        session.query(ReportVersion).filter(ReportVersion.run_id == run_id).delete()
        run.status, run.stage, run.report_version, run.stop_reason = "running", "opening", 0, None
        session.get(BudgetOperation, f"finish_{run_id}").status = "held"
        return run

    with factory.begin() as session:
        reopened(session)
        record = session.get(CouncilDecision, (run_id, 1)).record_sha256
    monkeypatch.setattr(council, "decide", lambda *arguments, **keywords: pytest.fail("decided again"))
    advanced(factory, run_id)
    with factory() as session:
        run = session.get(Run, run_id)
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        assert run.status == "completed_with_limitations" and row.content["record_sha256"] == record
        assert session.get(BudgetOperation, f"finish_{run_id}").status == "released"
    with factory.begin() as session:
        council.finalize(session, reopened(session), reason="active_deadline_exceeded")
    with factory() as session:
        assert session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content["record_sha256"] == record


@pins("finalize-reason")
def test_a_run_whose_clock_ran_backwards_still_ends_with_its_decision(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.active_started_at = utcnow() + timedelta(hours=1)
        council.finalize(session, run, reason="clock_regression")
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason, run.active_started_at) == ("failed", "clock_regression", None)
