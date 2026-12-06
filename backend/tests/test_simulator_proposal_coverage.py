"""Full simulated proposals retain honest scope and the live envelope limit."""

from dataclasses import replace

import pytest

from backend.tests.test_providers import packet
from round_robin.providers import simulated
from round_robin.providers.base import MAX_CONTRIBUTION_FOOTPRINT, ProviderFailure, contribution_footprint


@pytest.mark.parametrize("option_count,requirement_count", [(3, 3), (4, 5)])
def test_simulated_proposals_cover_current_scope_without_truncating_to_fit(monkeypatch, option_count, requirement_count):
    request = packet()
    brief = request.brief
    template = brief["options"][0]
    evidence = [
        {"id": "evidence_" + str(index) * 40, "text": "Entered quote; independent review is pending."}
        for index in range(option_count)
    ]
    brief["options"] = [
        {**template, "id": f"option_{index}", "role": "candidate",
         "cost_components": [{**template["cost_components"][0], "source_ref": item["id"]}]}
        for index, item in enumerate(evidence)
    ]
    brief["hard_requirements"] = [
        {**brief["hard_requirements"][1], "id": f"requirement_{index}"}
        for index in range(requirement_count)
    ]
    request = replace(request, brief=brief, evidence=evidence,
                      allowed_reference_ids=frozenset(item["id"] for item in evidence), max_output_tokens=3072)
    checked = []
    validate = simulated.validate_output

    def observe(output, current):
        checked.append(output)
        return validate(output, current)

    monkeypatch.setattr(simulated, "validate_output", observe)
    provider = simulated.SimulatedProvider("openai")
    if option_count == 3:
        result = provider.generate(request)
        assert result.simulated and result.cost_usd == 0 and result.output.recommendation_option_id is None
        assert contribution_footprint(result.output.model_dump(mode="json")) <= MAX_CONTRIBUTION_FOOTPRINT
    else:
        with pytest.raises(ProviderFailure) as error:
            provider.generate(request)
        assert error.value.code == "schema_invalid" and error.value.retryable
        assert {item["code"] for item in error.value.diagnostics} == {"contribution_context_envelope"}
        assert contribution_footprint(checked[0].model_dump(mode="json")) > MAX_CONTRIBUTION_FOOTPRINT
    assert len(checked) == 1
    constraints = checked[0].constraints
    assert {(cell.option_id, cell.requirement_id) for cell in constraints} == {
        (option["id"], requirement["id"])
        for option in brief["options"] for requirement in brief["hard_requirements"]
    }
    option_sources = {option["id"]: option["cost_components"][0]["source_ref"] for option in brief["options"]}
    assert all(cell.result == "unknown" and cell.basis_refs == [option_sources[cell.option_id]]
               for cell in constraints)
