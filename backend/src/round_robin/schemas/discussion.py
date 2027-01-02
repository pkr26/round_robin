"""Attributed discussion obligations and scoped human assessments, not truth scores."""
from datetime import date
import re
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, ValidationInfo, field_validator

from .application import RunCommand
from .common import Contract, Hash, Id, ShortText

#: The option, the criterion and a passage of an attestation: the ID the brief or the run gave it (common.py Id), or its
#: handle on a Frame or in its evidence pack (domain/frame.py, deliberation/agenda.py).
OptionName = Annotated[str, Field(max_length=96, pattern=r"^(?:[a-z][a-z0-9_:-]{2,}|O[1-8])$")]
CriterionName = Annotated[str, Field(max_length=96, pattern=r"^(?:[a-z][a-z0-9_:-]{2,}|K(?:[1-9]|1[0-2]))$")]
PassageName = Annotated[str, Field(max_length=96, pattern=r"^(?:[a-z][a-z0-9_:-]{2,}|E(?:[1-9][0-9]?|1[0-4][0-9]|150))$")]
#: The most attestations one run keeps, each an immutable receipt.
MAX_ASSESSMENTS = 300


def _cited(references: list[str], info: ValidationInfo) -> list[str]:
    """An attestation cites at least one passage, but one on a Frame's option may cite none: there the owner's word is the
    evidence (docs/adr/0031)."""
    if not references and re.fullmatch("O[1-8]", info.data.get("option_id", "")) is None:
        raise ValueError("Cite at least one passage")
    return references


class ObjectionEvent(Contract):
    id: Id
    step_id: Id
    provider: str = Field(max_length=96)
    stage: str = Field(max_length=32)
    disposition: Literal["opened", "answered", "resolved", "withdrawn", "reopened"]
    response: ShortText
    reference_ids: list[Id] = Field(default_factory=list, max_length=40)
    input_hash: Hash


class DiscussionIssue(Contract):
    id: Id
    concern: ShortText
    severity: Literal["minor", "material", "critical"]
    target_reference_id: Id | None = None
    option_id: Id | None = None
    requirement_id: Id | None = None
    reference_ids: list[Id] = Field(default_factory=list, max_length=40)
    status: Literal["open", "answered_pending_review", "resolved", "withdrawn"] = "open"
    origin: Literal["structured", "critical_defect", "dissent"]
    source_step_id: Id
    source_provider: str = Field(max_length=96)
    source_stage: str = Field(max_length=32)
    events: list[ObjectionEvent] = Field(default_factory=list, max_length=48)


class ScopedAssessmentCommand(RunCommand):
    target_type: Literal["option_costs", "requirement"]
    option_id: OptionName
    requirement_id: CriterionName | None = None
    target_hash: Hash
    reference_ids: list[PassageName] = Field(max_length=24)
    result: Literal["supported", "pass", "fail", "unknown", "not_applicable"]
    attestation: str = Field(min_length=20, max_length=2000)
    valid_until: date | None = None

    cited = field_validator("reference_ids")(_cited)


class ScopedAssessment(Contract):
    id: Id
    target_type: Literal["option_costs", "requirement"]
    option_id: OptionName
    requirement_id: CriterionName | None = None
    target_hash: Hash
    reference_ids: list[PassageName] = Field(max_length=24)
    evidence_hashes: dict[PassageName, Hash] = Field(max_length=24)
    result: Literal["supported", "pass", "fail", "unknown", "not_applicable"]
    attestation: str = Field(min_length=20, max_length=2000)
    method: Literal["user_attestation"] = "user_attestation"
    scope: Literal["Exact supplied inputs attested by the owner; not independent supplier verification."] = "Exact supplied inputs attested by the owner; not independent supplier verification."
    actor_id: Id
    run_id: Id
    recorded_at: AwareDatetime
    valid_until: date | None = None
    supersedes_id: Id | None = None

    cited = field_validator("reference_ids")(_cited)


class AssessmentTargetView(Contract):
    target_type: Literal["option_costs", "requirement"]
    option_id: OptionName
    requirement_id: CriterionName | None = None
    target_hash: Hash
    label: str = Field(max_length=1200)
    #: At most the passages of an evidence pack (deliberation/agenda.py MAX_EVIDENCE); a receipt cites up to 24 of them.
    reference_ids: list[PassageName] = Field(default_factory=list, max_length=150)


class AssessmentPage(Contract):
    items: list[ScopedAssessment] = Field(default_factory=list, max_length=MAX_ASSESSMENTS)
    current_items: list[ScopedAssessment] = Field(default_factory=list, max_length=105)
    targets: list[AssessmentTargetView] = Field(default_factory=list, max_length=105)
    run_version: int = Field(ge=1)
    scope_notice: str = Field(max_length=1000)
    report_version: int | None = Field(default=None, ge=0)


class ReadinessDimensions(Contract):
    complete_comparison: bool
    checked_arithmetic: bool
    scoped_cost_support: bool
    requirements_assessed: bool
    distinct_review: bool
    material_objections_resolved: bool
    basis_scope: str = Field(max_length=500)


class CostSensitivity(Contract):
    option_id: Id
    requirement_id: Id
    threshold: str
    total: str
    margin: str
    unit: str
    scope: str = "Arithmetic using supplied costs; not a probability or forecast."


class DecisionInsights(Contract):
    failed_option_ids: list[Id] = Field(default_factory=list, max_length=5)
    #: Since comparable_cost_choices_v4 a requirement that does not apply to an option no longer blocks the cost ranking
    #: (reports/insights.py; calculation-readiness-8), so different_applicability comes only from a report published under
    #: an earlier policy, which is read as published. The product never published the former different_cost_basis: every
    #: option of a report is costed in the brief's currency over its horizon (orchestration/reporting.py comparison_data).
    cost_comparison_blocker: Literal["unresolved_options", "different_applicability", "all_options_failed"] | None = None
    tied_lowest_cost_option_ids: list[Id] = Field(default_factory=list, max_length=5)
    cost_frontier_option_ids: list[Id] = Field(default_factory=list, max_length=5)
    dominated_option_ids: list[Id] = Field(default_factory=list, max_length=5)
    unresolved_option_ids: list[Id] = Field(default_factory=list, max_length=5)
    sensitivity: list[CostSensitivity] = Field(default_factory=list, max_length=100)
    preference_order: list[Id] = Field(default_factory=list, max_length=10)
    limitations: list[ShortText] = Field(default_factory=list, max_length=10)
