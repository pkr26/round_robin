"""Register checks for the study runner (decision D5 retires it and ports its useful ideas).

Only these checks depend on the study runner and its test fixtures, so its
retirement touches this module alone: each entry then moves to
removed-with-subsystem, or to superseded-by-redesign when the ported idea has
its own acceptance test (REGISTER.md, "When a subsystem or a flag is removed").
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import hashlib
import json

import httpx

from audit_register import assert_corrected, finding
from round_robin.database.models import utcnow
from round_robin.fixtures import sample_brief, sample_evidence
from round_robin.providers.base import ProviderOutput, validate_output
from test_study_runner import funded_study, mock_registry  # noqa: F401  (fixture)


def study(tmp_path, *, brief=None, pricing=None, finish_role_usd="0.20", context_window=128000):
    """test_study_runner's funded_study fixture, with its brief, prices and finish reserve as parameters."""
    from test_provider_configuration import synthetic_configuration
    from test_study_runner import evidence_file
    from experiments.evaluation import load_dataset
    from experiments.study_runner import load_study_approval, private_write, set_spending_lock

    dataset = load_dataset()
    configuration = synthetic_configuration()
    for capability in configuration["capabilities"].values():
        capability["context_window_tokens"] = context_window
    for provider, prices in (pricing or {}).items():
        configuration["pricing"][provider].update(prices)
    snapshots = [{"id": passage.id, "text": passage.text, "sha256": passage.sha256, "source_title": passage.source_title, "locator": passage.locator,
                  "origin": "fictional", "checked_at": (utcnow() - timedelta(minutes=3)).isoformat(), "checked_by": "synthetic-test-author",
                  "check_basis": "Synthetic arithmetic and control fixture, not real supplier evidence."} for passage in sample_evidence()]
    body = (brief or sample_brief().model_dump(mode="json"))
    manifest = {"dataset_id": "synthetic-typed-study", "version": 1, "status": "frozen_human_reviewed", "frozen_at": (utcnow() - timedelta(minutes=2)).isoformat(),
                "frozen_by": "synthetic-test-author", "label": "Synthetic control fixture only; not actual discovery or funded results.",
                "repeated_task_ids": dataset["repeated_task_ids"], "double_review_task_ids": dataset["double_review_task_ids"],
                "tasks": [{"task_id": task["task_id"], "version": 1, "stratum": task["stratum"], "brief": {**json.loads(json.dumps(body)), "question": task["brief"]},
                           "acceptable_outcomes": ["Expose uncertain feasibility in this synthetic fixture."],
                           "critical_dependencies": ["Synthetic source support is not real-world verification."], "checked_snapshots": snapshots} for task in dataset["tasks"]]}
    interviews = [{"participant_id": f"synthetic-participant-{index}", "consent_reference": "synthetic-consent", "recent_decision": "Synthetic choice fixture",
                   "target_audience": True, "completed_unaided": True, "located_recommendation_or_no_choice": True, "located_caveat": True,
                   "located_exact_support": True, "located_next_action": True} for index in range(5)]
    approval = {"approval_id": "synthetic-approval", "authorized_by": "synthetic-test-operator", "authorized_at": (utcnow() - timedelta(minutes=1)).isoformat(),
                "expires_at": (utcnow() + timedelta(hours=1)).isoformat(), "batch_id": "synthetic-batch", "owner_id": "synthetic-owner",
                "deployment_id": "synthetic-deployment", "journal_directory": str(tmp_path / "authority"), "spending_policy_file": str(tmp_path / "spending-policy.json"),
                "manifest": evidence_file(tmp_path / "manifest.json", manifest), "provider_configuration": evidence_file(tmp_path / "providers.json", configuration),
                "discovery_record": evidence_file(tmp_path / "discovery.json", {"status": "completed_actual_participants", "fictional": False,
                                                                               "testing_notice": "Synthetic authorization-validator fixture; no actual people participated.", "interviews": interviews}),
                "baseline_selection_record": evidence_file(tmp_path / "baseline.json", {"status": "selected_on_separate_development_cases", "selected_provider": "openai",
                                                                                       "self_check_enabled": True, "development_task_ids": ["DEV-01", "DEV-02", "DEV-03"],
                                                                                       "selection_reason": "Synthetic fixture selection record; not a real baseline-quality finding.",
                                                                                       "evidence_output_hashes": [hashlib.sha256(f"synthetic-output-{index}".encode()).hexdigest() for index in range(3)]}),
                "reviewer_plan_record": evidence_file(tmp_path / "reviewers.json", {"status": "preregistered", "reviewer_ids": ["synthetic-rater-1", "synthetic-rater-2"],
                                                                                    "double_review_task_ids": manifest["double_review_task_ids"], "all_suspected_critical_defects_double_reviewed": True}),
                "baseline_provider": "openai", "synthesizer": "openai", "auditor": "google", "execution_order_seed": "synthetic-order-v1", "blinding_seed": "synthetic-blind-v1",
                "batch_requests": 1872, "batch_usd": "156", "trial_usd": "2", "finish_role_usd": finish_role_usd, "owner_daily_usd": "10", "owner_monthly_usd": "50",
                "deployment_daily_usd": "10", "deployment_monthly_usd": "50", "fixed_evidence_only": True, "all_three_provider_recipients_approved": True,
                "other_paid_execution_disabled": True}
    path = tmp_path / "approval.json"
    private_write(path, approval)
    parsed = load_study_approval(path)
    set_spending_lock(parsed[0], False)
    return parsed


def scripted_study_registry(configuration, script):
    """MockHTTP study advisers whose answer fields come from script(provider, packet)."""
    from round_robin.providers.http import HTTPProvider

    raw_configuration = {**configuration.model_dump(mode="json"), "mode": "live"}

    def adapter(provider):
        def send(request):
            body = json.loads(request.content)
            text = body["input"][0]["content"] if provider == "openai" else body["messages"][0]["content"] if provider == "anthropic" else body["contents"][0]["parts"][0]["text"]
            packet = json.loads(text)
            fields = {"summary": f"{packet['stage']} answer.", "recommendation_option_id": None, "reference_ids": packet["allowed_reference_ids"][:1],
                      "questions": [], "assumptions": [], "constraints": [], "audit_passed": True if packet["stage"] == "audit" else None,
                      "critical_defects": [], "dissent": [], **script(provider, packet)}
            result = ProviderOutput.model_validate(fields).model_dump_json()
            usage = {"input_tokens": 100, "output_tokens": 50}
            raw = ({"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": result}]}], "usage": usage} if provider == "openai"
                   else {"stop_reason": "end_turn", "content": [{"type": "text", "text": result}], "usage": usage} if provider == "anthropic"
                   else {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": result}]}}], "usageMetadata": {"promptTokenCount": 100, "totalTokenCount": 150}})
            return httpx.Response(200, headers={"x-request-id": f"synthetic-{provider}-request"}, json=raw)
        return HTTPProvider(provider, raw_configuration, transport=httpx.MockTransport(send), api_key="synthetic-transport-only-key")

    return {provider: adapter(provider) for provider in ("openai", "anthropic", "google")}


def run_trial(parsed, registry, workflow):
    from experiments.journal import Journal
    from experiments.study_runner import FundedStudyRunner

    approval, manifest, configuration = parsed
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration, provider_registry=registry, sleeper=lambda _: None)
        trial = next(row for row in runner.plan if row.workflow == workflow and row.primary)
        return runner.execute_trial(trial)


@finding("experiments-debate-runner-3")
def test_the_study_envelope_funds_its_planned_calls_at_current_prices(tmp_path):
    # Scenario C of the audit's probe: OpenAI at 5/30 USD per million tokens, the minimum legal output bound.
    rates = {"openai": ("5", "30"), "anthropic": ("2", "10"), "google": ("2", "12")}
    pricing = {provider: {"input_usd_per_million": i, "output_usd_per_million": o, "billable_output_bound_tokens": 4096} for provider, (i, o) in rates.items()}
    finish = max((Decimal(160000) * Decimal(i) + Decimal(4096) * Decimal(o)) / Decimal(1_000_000) for i, o in rates.values()).quantize(Decimal("0.01"), rounding="ROUND_UP")
    parsed = study(tmp_path, pricing=pricing, finish_role_usd=str(finish), context_window=200000)
    outcome = run_trial(parsed, scripted_study_registry(parsed[2], lambda provider, packet: {"recommendation_option_id": "option_a", "reference_ids": ["passage_offer_a"]}),
                        "independent_review")
    denied = sorted(record["id"] for record in outcome["stage_records"] if record["output"] is None and any(item.get("error_code") == "PolicyError" for item in record["failures"]))
    assert_corrected(not (outcome["request_count"] > 0 and denied),
                     f"The USD 2 trial cap minus two finish holds of {finish} starves the trial after it starts: {denied} denied, status {outcome['status']}")


@finding("experiments-debate-runner-4")
def test_the_study_grades_the_report_the_product_would_publish(tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from round_robin.orchestration.reporting import build_report

    brief = sample_brief().model_dump(mode="json")
    for option in brief["options"]:
        present = {component["kind"] for component in option["cost_components"]}
        for kind in ("upfront", "installation", "recurring", "maintenance", "tax_delivery"):
            if kind not in present:
                option["cost_components"].append({"id": f"cost_{option['id']}_{kind}", "label": f"{kind} (explicit zero)", "kind": kind, "amount": "0",
                                                  "currency": "USD", "quantity": "1", "frequency": "once", "status": "included", "unknown_reason": None,
                                                  "source_ref": option["cost_components"][0]["source_ref"], "unit": "item", "quote_valid_until": None})
    brief["hard_requirements"][0].update(threshold="1700", description="All-in cost must remain within USD 1,700 over the chosen horizon.")
    parsed = study(tmp_path, brief=brief)

    def script(provider, packet):
        return {"recommendation_option_id": "option_b", "reference_ids": ["passage_offer_b"],
                "summary": "Choose Option B for its lower recurring cost." if packet["stage"] == "synthesis" else f"{packet['stage']} answer."}

    outcome = run_trial(parsed, scripted_study_registry(parsed[2], script), "independent_review")
    public = json.loads(outcome["public_text"])
    manifest = parsed[1]
    run = SimpleNamespace(id="run_probe", owner_id="owner_probe", meeting_id="meeting_probe", input_snapshot=manifest.tasks[0].brief.model_dump(mode="json"),
                          configuration={"mode": "live", "evidence_prepared": True, "discussion_issues": []}, event_sequence=10, created_at=datetime.now(timezone.utc))
    steps = [SimpleNamespace(id=record["id"].replace("proposal_", "step_proposal_"), stage=record["stage"], provider=record["provider"], status="succeeded",
                             result_json={"output": record["output"]}, error_code=None) for record in outcome["stage_records"] if record["output"]]
    product = build_report(run, steps, status="completed", stop_reason="completed", report_id="report_probe", version=1,
                           usage={"simulated": False, "status": "reported", "actual_cost": "0.01", "conservative_exposure_usd": "0.01", "unknown_operation_ids": [], "request_count": len(steps)},
                           evidence=[{**snapshot.model_dump(mode="json"), "verification_status": "user_supplied"} for snapshot in manifest.tasks[0].checked_snapshots])
    graded = (public.get("recommendation") or {}).get("recommendation_option_id")
    shipped = (product.get("recommendation") or {}).get("option_id")
    assert outcome["status"] == "completed"
    assert_corrected(graded == shipped, f"The study grades a published {graded!r} that the product's report guards would replace with {shipped!r}")


@finding("SESSION-EVAL-03")
def test_blinded_study_artifacts_define_every_cited_prior_claim(funded_study):
    from dataclasses import replace as replace_result

    _, (approval, manifest, configuration) = funded_study
    registry, _ = mock_registry(configuration)
    marker = "UNIQUE_PRIOR_ASSUMPTION_MEANING"
    for adapter in registry.values():
        original = adapter.generate

        def generate(request, original=original):
            result = original(request)
            body = result.output.model_dump(mode="json")
            if request.stage == "proposal":
                body["claims"] = [{"alias": "new_claim_1", "proposition": marker, "kind": "assumption", "evidence_status": "not_checked", "reference_ids": []}]
            if request.stage in {"synthesis", "audit"}:
                body["reference_ids"] = [request.claims[0]["id"]]
            parsed = ProviderOutput.model_validate(body)
            validate_output(parsed, request)
            return replace_result(result, output=parsed, raw_text=parsed.model_dump_json())

        adapter.generate = generate
    outcome = run_trial((approval, manifest, configuration), registry, "independent_review")
    prior = outcome["stage_records"][0]["output"]["claims"][0]
    assert outcome["status"] == "completed" and prior["id"] in outcome["public_text"]
    assert_corrected(marker in outcome["public_text"], "The blinded reviewer artifact cites a prior claim id whose proposition it never includes")
