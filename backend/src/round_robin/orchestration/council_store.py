"""A council run's typed state (IMPROVEMENT_PLAN 3.3): what orchestration/council.py and its worker steps read, and the
rows they write.

CouncilRunState is the one reader of a council run's configuration in domain/, deliberation/, decision/ and
orchestration/council*.py: ``load`` reads the run's pin (deliberation/spec.py pinned_spec), the manifest of its files and,
through ``seat_plans``, its seats' models and what each can take (domain/capacity.py configured) there, ``simulated_run``
its mode and ``pinned`` its pin. The Frame is built from the run's frozen brief (domain/frame.py frame_from_brief), the
evidence pack from the Frame and the run's files (``run_documents``) on the run's valuation date (``valuation_date``), and
the rest from the council tables and the run's opening and clerk's steps. A ``session`` argument is a SQLAlchemy session.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from functools import wraps
import hashlib
from itertools import cycle
from zoneinfo import ZoneInfo

from sqlalchemy import inspect, select

from round_robin.database.council_models import (CouncilCell, CouncilDecision, CouncilFrame, CouncilFrameCriterion, CouncilFrameOption,
                                                 CouncilPosition, CouncilQuote, CouncilSeat)
from round_robin.database.models import Event, Run, Step, Upload
from round_robin.deliberation.agenda import Document, EvidencePack, build_pack, passages
from round_robin.deliberation.packets import SeatCard
from round_robin.deliberation.scripts import SEATS
from round_robin.deliberation.spec import CARDS, ProtocolSpec, card_sha256, pinned_spec, verify_spec
from round_robin.domain.capacity import CapacityModel, configured
from round_robin.domain.frame import Budget, Deadline, Frame, LeadTime, frame_from_brief, storable
from round_robin.providers.base import PROVIDERS
from round_robin.schemas.briefs import DraftBrief
from round_robin.schemas.discussion import ScopedAssessment

from .budget import aware
from .saved_state import read_saved_steps

__all__ = ["ATTESTED", "MINUTES", "OPENING", "CouncilRunState", "CouncilStateError", "SeatPlan", "checked_row", "clerk_vendor", "decision_rows", "frame_rows",
           "is_council", "owner_attestations", "record_frame", "refusing", "run_documents", "standing", "stored_rows", "valuation_date"]

#: The stages of the openings and of the clerk's minutes, as their steps name them.
OPENING, MINUTES = "opening", "minutes"
#: The journal event of an owner's attestation, which holds its receipt.
ATTESTED = "evidence.attestation_recorded"
#: The configuration key that makes a run a council run.
PIN_KEY = "protocol_version"
#: The longest model name a seat holds: the seats table's (database/council_models.py CouncilSeat.model).
MAX_MODEL = CouncilSeat.__table__.c.model.type.length
#: The errors that this module's reads of the council tables refuse as a stored value that does not decode
#: (CouncilStateError): ValueError, TypeError and RecursionError, as a read raises them for text that is not JSON in a JSON
#: column, a number in a date-and-time column on SQLite, and JSON nested deeper than Python's JSON reader reads.
UNDECODABLE = (ValueError, TypeError, RecursionError)


class CouncilStateError(ValueError):
    """A council run's stored state that does not fit its pin or its frozen brief, or an argument of a council module of
    another type than it takes."""


def refusing(call):
    """``call``, raising CouncilStateError, from the error, in place of any other Exception raised inside it."""
    @wraps(call)
    def refused(*arguments, **keywords):
        try:
            return call(*arguments, **keywords)
        except CouncilStateError:
            raise
        except Exception as error:  # noqa: BLE001 - a value whose own methods raise is refused like any other
            raise CouncilStateError(f"{call.__qualname__} refused its arguments: {type(error).__name__}") from error
    return refused


def checked_row(value: object, kind: type) -> object:
    """``value`` when it is of exactly the type ``kind`` and SQLAlchemy holds its instance state, as for a row loaded from
    the database or one made with ``kind(...)``; CouncilStateError otherwise."""
    if type(value) is not kind or inspect(value, raiseerr=False) is None:
        raise CouncilStateError("A council call takes a database row of the type it names")
    return value


def is_council(configuration: object) -> bool:
    """Whether ``configuration`` is a dict, of exactly that type, holding the key ``protocol_version``: a council run's."""
    return type(configuration) is dict and PIN_KEY in configuration


@dataclass(frozen=True)
class SeatPlan:
    """A seat of the run: its letter and lens card, from the spec, the vendor and model it sits on, and what a call of that
    model can take. CouncilStateError unless the letter is a seat's (A to E), the card a SeatCard, the vendor one of
    providers/base.py PROVIDERS, the model text of 1 to 120 characters with no NUL character or surrogate code point (the
    seats table's limit) and the capacity a CapacityModel, each of exactly its type."""

    letter: str
    card: SeatCard
    vendor: str
    model: str
    capacity: CapacityModel

    @refusing
    def __post_init__(self) -> None:
        if not (type(self.letter) is str and self.letter in SEATS and type(self.card) is SeatCard and type(self.vendor) is str
                and self.vendor in PROVIDERS and storable(self.model) and 1 <= len(self.model) <= MAX_MODEL and type(self.capacity) is CapacityModel):
            raise CouncilStateError("A seat plan holds a seat's letter, a SeatCard, a provider, a model name and a CapacityModel")


@refusing
def valuation_date(run, frame: Frame) -> date:
    """The day, in the Frame's timezone, of the run's first admission, or of its creation while it has none.
    CouncilStateError unless ``run`` is a Run row (``checked_row``) and ``frame`` a Frame."""
    if not isinstance(frame, Frame):
        raise CouncilStateError("valuation_date() takes a Frame")
    run = checked_row(run, Run)
    return aware(run.first_admitted_at or run.created_at).astimezone(ZoneInfo(frame.timezone)).date()


def _limit(criterion) -> tuple[str | None, str | None]:
    limit = criterion.limit
    if isinstance(limit, Budget):
        return "budget", limit.amount
    if isinstance(limit, Deadline):
        return "deadline", limit.on.isoformat()
    if isinstance(limit, LeadTime):
        return "lead_time", str(limit.days)
    return None, None


def _lines(option) -> dict:
    return {name: [line.model_dump(mode="json") for line in getattr(option, name)] for name in ("cost_lines", "tax_rates", "exchange_rates")}


@refusing
def frame_rows(run_id: str, frame: Frame) -> list:
    """The rows of ``frames``, ``frame_options`` and ``frame_criteria`` that hold ``frame`` for the run ``run_id``.
    CouncilStateError unless ``run_id`` is a str and ``frame`` a Frame."""
    if type(run_id) is not str or not isinstance(frame, Frame):
        raise CouncilStateError("frame_rows() takes a run ID and a Frame")
    facts = [{"id": item.id, "text": item.text, "origin": item.origin, "party": item.party, "source": item.source} for item in frame.facts]
    unknowns = [{"id": item.id, "text": item.text, "decisive": item.decisive, "option": item.option, "criterion": item.criterion} for item in frame.unknowns]
    rows = [CouncilFrame(run_id=run_id, kind=frame.kind, question=frame.question, timezone=frame.timezone, currency=frame.currency,
                         horizon_months=frame.horizon_months, facts=facts, unknowns=unknowns)]
    rows += [CouncilFrameOption(run_id=run_id, option_id=option.id, ordinal=index, label=option.label, role=option.role, quote_lines=_lines(option))
             for index, option in enumerate(frame.options, 1)]
    rows += [CouncilFrameCriterion(run_id=run_id, criterion_id=item.id, rank=item.rank, label=item.label, must_have=item.must_have,
                                   limit_kind=_limit(item)[0], limit_value=_limit(item)[1]) for item in frame.criteria]
    return rows


_FRAME_COLUMNS = {CouncilFrame: ("kind", "question", "timezone", "currency", "horizon_months", "facts", "unknowns"),
                  CouncilFrameOption: ("option_id", "ordinal", "label", "role", "quote_lines"),
                  CouncilFrameCriterion: ("criterion_id", "rank", "label", "must_have", "limit_kind", "limit_value")}


def _values(item) -> tuple:
    return tuple(getattr(item, name) for name in _FRAME_COLUMNS[type(item)])


def _decoded(read):
    try:
        return read()
    except UNDECODABLE:
        raise CouncilStateError("A council run's stored rows could not be decoded") from None


def _stored_frame(session, run_id: str) -> list | None:
    head = _decoded(lambda: session.get(CouncilFrame, run_id))
    if head is None:
        return None
    options = _decoded(lambda: list(session.scalars(select(CouncilFrameOption).where(CouncilFrameOption.run_id == run_id)
                                                    .order_by(CouncilFrameOption.ordinal))))
    criteria = _decoded(lambda: list(session.scalars(select(CouncilFrameCriterion).where(CouncilFrameCriterion.run_id == run_id)
                                                     .order_by(CouncilFrameCriterion.rank))))
    return [head, *options, *criteria]


def _file(session, entry: dict, meeting_id: str, owner_id: str) -> tuple[str, str] | None:
    """The name and text of the file that ``entry`` of a manifest names, or None unless its row is one the run may read."""
    row = session.get(Upload, entry["id"])
    if row is None or row.status != "ready" or (row.meeting_id, row.owner_id) != (meeting_id, owner_id) or sorted(row.recipients) != sorted(PROVIDERS):
        return None
    text = row.canonical_text or ""
    return (row.filename, text) if row.sha256 == entry["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest() else None


def run_documents(session, manifest: object, selected: list[str], *, meeting_id: str, owner_id: str) -> tuple[Document, ...]:
    """The passages (deliberation/agenda.py ``passages``) of the files a run is given: those that ``selected``, the selection of
    its brief, names. ``manifest`` is what the run's preflight froze of them, and None stands for an empty one. CouncilStateError
    unless the manifest names exactly the selected files, in their order, and each is a ready upload of this meeting and owner,
    shared with each of PROVIDERS, whose text and row both hold the SHA-256 that the manifest gives. A database error is
    raised as it is."""
    entries = [] if manifest is None else manifest
    if type(entries) is not list or type(selected) is not list or not all(type(item) is dict and {"id", "sha256"} <= item.keys() for item in entries):
        raise CouncilStateError("run_documents() takes a manifest, a list of objects that each give a file's id and sha256, and a list of files")
    if [item["id"] for item in entries] != selected:
        raise CouncilStateError("The manifest of a council run does not name the files its brief selects")
    files = _decoded(lambda: [_file(session, item, meeting_id, owner_id) for item in entries])
    if None in files:
        raise CouncilStateError("A file that a council run was given is no longer the one its manifest names")
    return passages(files)


def _model(models: object, vendor: str) -> object:
    return models.get(vendor) if type(models) is dict else None


@dataclass(frozen=True)
class CouncilRunState:
    """A council run's state (see the module's docstring): its ID, spec, Frame, evidence pack, valuation date, whether it is
    simulated, its seats, its opening steps by letter, whether its frame rows and its decision are stored, and its clerk's
    steps by round. CouncilStateError when a field is not of exactly its type (the steps a tuple)."""

    run_id: str
    spec: ProtocolSpec
    frame: Frame
    pack: EvidencePack
    valuation_date: date
    simulated: bool
    seats: tuple[SeatPlan, ...]
    steps: tuple
    framed: bool
    decided: bool
    minutes: tuple = ()

    @refusing
    def __post_init__(self) -> None:
        kinds = ((self.run_id, str), (self.spec, ProtocolSpec), (self.frame, Frame), (self.pack, EvidencePack), (self.valuation_date, date),
                 (self.simulated, bool), (self.seats, tuple), (self.steps, tuple), (self.framed, bool), (self.decided, bool), (self.minutes, tuple))
        if not all(type(value) is kind for value, kind in kinds) or not all(type(seat) is SeatPlan for seat in self.seats):
            raise CouncilStateError("A council run's state holds its fields, each of exactly its type")

    @staticmethod
    def simulated_run(run) -> bool:
        """Whether the run's configuration sets its mode to simulated, or sets none. CouncilStateError unless ``run`` is a
        Run row (``checked_row``) whose configuration is a dict."""
        configuration = checked_row(run, Run).configuration
        if type(configuration) is not dict:
            raise CouncilStateError("A council run's configuration is a dict")
        return configuration.get("mode", "simulated") == "simulated"

    @staticmethod
    def pinned(run) -> bool:
        """Whether the run's configuration pins a released spec exactly (deliberation/spec.py verify_spec).
        CouncilStateError unless ``run`` is a Run row (``checked_row``)."""
        return verify_spec(checked_row(run, Run).configuration)

    @staticmethod
    @refusing
    def seat_plans(spec: ProtocolSpec, configuration: dict) -> tuple[SeatPlan, ...]:
        """The seats of ``spec`` under ``configuration``: seat i of the spec (from 0) sits on PROVIDERS[i % 3] with the
        model the configuration names for it, and the capacity it states for that model (domain/capacity.py configured).
        CouncilStateError unless ``spec`` is a ProtocolSpec and ``configuration`` a dict, each of exactly its type; when the
        configuration names no model or no capacity a SeatPlan takes for a seat; or when a seat's card does not hash to the
        spec's pin."""
        if type(spec) is not ProtocolSpec or type(configuration) is not dict:
            raise CouncilStateError("seat_plans() takes a ProtocolSpec and a dict")
        seats = tuple(SeatPlan(seat.seat, CARDS[(seat.lens, seat.lens_version)], vendor, _model(configuration.get("models"), vendor),
                               configured(configuration, vendor)) for seat, vendor in zip(spec.seats, cycle(PROVIDERS)))
        if any(card_sha256(plan.card) != seat.card_sha256 for plan, seat in zip(seats, spec.seats)):
            raise CouncilStateError("A seat's lens card is not the one its spec pins")
        return seats

    @classmethod
    def load(cls, session, run) -> CouncilRunState:
        """The state of ``run``, its seats those ``seat_plans`` gives for its spec under its configuration. A ValueError when
        the run's pin names no released spec (SpecError), its brief has no Frame or evidence pack, or (CouncilStateError)
        ``run`` is not a Run row (``checked_row``), ``run_documents`` refuses its files, ``seat_plans`` refuses its spec and
        configuration, its stored frame rows are not the Frame's, or one of its stored frame, option, criterion and decision
        rows does not decode (UNDECODABLE)."""
        configuration = checked_row(run, Run).configuration
        spec = pinned_spec(configuration)
        brief = DraftBrief.model_validate(run.input_snapshot)
        frame = frame_from_brief(brief)
        day = valuation_date(run, frame)
        documents = run_documents(session, configuration.get("input_manifest"), brief.selected_attachment_ids, meeting_id=run.meeting_id, owner_id=run.owner_id)
        seats = cls.seat_plans(spec, configuration)
        stored = _stored_frame(session, run.id)
        if stored is not None and [_values(item) for item in stored] != [_values(item) for item in frame_rows(run.id, frame)]:
            raise CouncilStateError("The council run's frame rows are not the Frame of its frozen brief")
        steps = read_saved_steps(session, select(Step).where(Step.run_id == run.id, Step.stage.in_((OPENING, MINUTES)))
                                 .order_by(Step.role_slot_id, Step.round))
        openings, minutes = (tuple(step for step in steps if step.stage == stage) for stage in (OPENING, MINUTES))
        decided = _decoded(lambda: session.get(CouncilDecision, (run.id, 1))) is not None
        return cls(run.id, spec, frame, build_pack(frame, documents, valuation_date=day), day, cls.simulated_run(run), seats, openings,
                   stored is not None, decided, minutes)

    def seat(self, letter: str) -> SeatPlan:
        """The seat with this letter; CouncilStateError when the run has none."""
        found = next((item for item in self.seats if type(letter) is str and item.letter == letter), None)
        if found is None:
            raise CouncilStateError("The council run has no seat with that letter")
        return found


@refusing
def clerk_vendor(state: CouncilRunState) -> str:
    """The vendor the clerk sits on, so that the vendors take turns from one run to the next: counting through PROVIDERS from
    the SHA-256 of the run's ID, the first one whose seat's opening succeeded. CouncilStateError unless ``state`` is a
    CouncilRunState in which one did."""
    if type(state) is not CouncilRunState:
        raise CouncilStateError("clerk_vendor() takes a CouncilRunState")
    start = int.from_bytes(hashlib.sha256(state.run_id.encode("utf-8")).digest()) % len(PROVIDERS)
    answered = {step.provider for step in state.steps if step.status == "succeeded"}
    found = next((vendor for vendor in (*PROVIDERS[start:], *PROVIDERS[:start]) if vendor in answered), None)
    if found is None:
        raise CouncilStateError("The council run has no opening that succeeded")
    return found


def record_frame(session, state: CouncilRunState) -> None:
    """Store the run's frame rows and its seats, each seat with assignment seed 0 and duty seat."""
    for item in frame_rows(state.run_id, state.frame):
        session.add(item)
        session.flush()
    for seat in state.seats:
        session.add(CouncilSeat(run_id=state.run_id, seat_id=seat.letter, lens_id=seat.card.lens, lens_version=seat.card.version, vendor=seat.vendor,
                                model=seat.model, assignment_seed=0, duty="seat"))
    session.flush()


def stored_rows(session, run_id: str) -> tuple[list, list, list]:
    """The run's cells by seat, round, option and criterion, its positions by seat, round and rank, and its quotes by ID;
    CouncilStateError when one of those stored rows does not decode (UNDECODABLE)."""
    cells = _decoded(lambda: list(session.scalars(select(CouncilCell).where(CouncilCell.run_id == run_id)
                                                  .order_by(CouncilCell.seat_id, CouncilCell.round, CouncilCell.option_id, CouncilCell.criterion_id))))
    positions = _decoded(lambda: list(session.scalars(select(CouncilPosition).where(CouncilPosition.run_id == run_id)
                                                      .order_by(CouncilPosition.seat_id, CouncilPosition.round, CouncilPosition.rank))))
    quotes = _decoded(lambda: list(session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run_id).order_by(CouncilQuote.id))))
    return cells, positions, quotes


def decision_rows(session, run_id: str) -> tuple[CouncilDecision | None, list[str]]:
    """The run's newest stored decision, or None while it has none, and the record hash of each of its decisions by version;
    CouncilStateError when one of those stored values does not decode (UNDECODABLE)."""
    rows = _decoded(lambda: session.execute(select(CouncilDecision.version, CouncilDecision.record_sha256).where(CouncilDecision.run_id == run_id)
                                            .order_by(CouncilDecision.version)).all())
    newest = _decoded(lambda: session.get(CouncilDecision, (run_id, rows[-1].version))) if rows else None
    return newest, [row.record_sha256 for row in rows]


def owner_attestations(session, run_id: str) -> list[ScopedAssessment]:
    """The receipts of the run's attestations, in the order its journal holds them; CouncilStateError when one of those events
    does not decode, holds no receipt, or holds another run's."""
    payloads = _decoded(lambda: list(session.scalars(select(Event.payload).where(Event.run_id == run_id, Event.event_type == ATTESTED)
                                                     .order_by(Event.sequence))))
    try:
        receipts = [ScopedAssessment.model_validate(payload["assessment"]) for payload in payloads]
    except (KeyError, *UNDECODABLE):
        raise CouncilStateError("An attestation event of a council run holds no receipt") from None
    if any(receipt.run_id != run_id for receipt in receipts):
        raise CouncilStateError("An attestation event of a council run holds another run's receipt")
    return receipts


# The cell that a receipt, or a command that asks for one, is about: an option's costs are its budget.
def _cell(frame: Frame, attestation) -> tuple[str, str | None]:
    budget = frame.budget.id if frame.budget is not None else None
    return attestation.option_id, budget if attestation.target_type == "option_costs" else attestation.requirement_id


def standing(frame: Frame, receipts: list[ScopedAssessment]) -> dict[tuple[str, str], ScopedAssessment]:
    """The attestation that stands on each cell of ``frame``, in the Frame's order: the newest of ``receipts`` on that cell,
    unless it takes the verdict back (``unknown``). One of an option's costs is on its budget. CouncilStateError when a receipt
    names no cell of the Frame."""
    newest = {_cell(frame, receipt): receipt for receipt in receipts}
    cells = [(option, criterion) for option in frame.option_ids for criterion in frame.criterion_ids]
    if not newest.keys() <= set(cells):
        raise CouncilStateError("An attestation names no cell of the council run's Frame")
    return {cell: newest[cell] for cell in cells if cell in newest and newest[cell].result != "unknown"}
