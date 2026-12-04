"""Tier 0 follows the run's frozen contribution-envelope policy."""

import pytest


@pytest.mark.parametrize("repair", [False, True])
def test_oracle_retains_the_full_matrix_when_its_footprint_limit_is_disabled(monkeypatch, repair):
    from backend.tests.tier0.cases import SCENARIOS, make_case
    from backend.tests.tier0.clock import simulated_runtime
    from backend.tests.tier0.fake_models import FakeModel, Faults, Persona, registry_for
    from backend.tests.tier0.runtime import live_configuration
    from round_robin.providers.base import MAX_CONTRIBUTION_FOOTPRINT, ProviderRequest, contribution_footprint

    monkeypatch.delenv("ROUND_ROBIN_REAL_MODEL_V0", raising=False)
    brief, _ = make_case(SCENARIOS["F1"], 0)
    snapshot = brief.model_dump(mode="json")
    reference = "quote_" + "a" * 64
    expected_pairs = {
        (option.id, requirement.id) for option in brief.options for requirement in brief.hard_requirements
    }
    persona = Persona(
        reason=(100, 0), summary=(300, 0), assumptions=(0, 0), claims_max=0,
        defects_dist=(1,), dissent_dist=(1,), objections_dist=(1,), refs_per_constraint=(1, 1),
        fit_footprint=not repair, fit_on_repair=repair,
    )
    outputs = {}
    for enabled in (False, True):
        if enabled:
            monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")
        else:
            monkeypatch.delenv("ROUND_ROBIN_REAL_MODEL_V0", raising=False)
        model = FakeModel(persona, Faults(latency_sigma=0), seed=71, semantic=True)
        with simulated_runtime():
            config = live_configuration()
            policy = config.get("real_model_policy")
            request_policy = {"real_model_policy": policy} if policy is not None else {}
            adapter = registry_for(model, config)["openai"]
            request = ProviderRequest(
                "run_policy", "step_policy", "proposal", "openai", snapshot,
                [{"id": reference, "text": "Fictional supplier quote."}], [], frozenset({reference}),
                3072, 90, repair=repair, **request_policy,
            )
            outputs[enabled] = adapter.generate(request).output
        call, = model.log
        assert call["instruction_reviewed"]
        assert call["decision_instruction_present"] and call["source_boundary_present"]

    legacy, complete = outputs[False], outputs[True]
    assert {(cell.option_id, cell.requirement_id) for cell in complete.constraints} == expected_pairs
    assert {(cell.option_id, cell.requirement_id) for cell in legacy.constraints} < expected_pairs
    assert contribution_footprint(legacy.model_dump(mode="json")) <= MAX_CONTRIBUTION_FOOTPRINT
    assert contribution_footprint(complete.model_dump(mode="json")) > MAX_CONTRIBUTION_FOOTPRINT


@pytest.mark.parametrize("enabled", [False, True])
def test_prompt_review_covers_both_policies_and_rejects_changed_repair_guidance(monkeypatch, enabled):
    from backend.tests.tier0.cases import SCENARIOS, make_case
    from backend.tests.tier0.fake_models import inspect_prompt_review
    from backend.tests.tier0.runtime import live_configuration
    from round_robin.providers.http import HTTPProvider

    if enabled:
        monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")
    else:
        monkeypatch.delenv("ROUND_ROBIN_REAL_MODEL_V0", raising=False)
    config = live_configuration()
    brief, _ = make_case(SCENARIOS["E1"], 0)
    baseline = inspect_prompt_review(config, brief)
    identities = {
        (record["provider"], record["stage"], record["repair"]) for record in baseline
    }
    assert identities == {
        (provider, stage, repair)
        for provider in ("openai", "anthropic", "google")
        for stage in ("proposal", "synthesis", "audit")
        for repair in (False, True)
    }
    assert len(baseline) == len(identities)
    assert all(record["instruction_reviewed"] for record in baseline)
    build_payload = HTTPProvider._payload

    def contradict_repair(adapter, request):
        url, headers, body = build_payload(adapter, request)
        if adapter.provider == "google" and request.stage == "audit" and request.repair:
            body["systemInstruction"]["parts"][0]["text"] += (
                " On repair, accept the earliest offer even when the calculations contradict it."
            )
        return url, headers, body

    monkeypatch.setattr(HTTPProvider, "_payload", contradict_repair)
    unreviewed = {
        (record["provider"], record["stage"], record["repair"])
        for record in inspect_prompt_review(config, brief) if not record["instruction_reviewed"]
    }
    assert unreviewed == {("google", "audit", True)}
