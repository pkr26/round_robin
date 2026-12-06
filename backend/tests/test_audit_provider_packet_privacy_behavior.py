import json

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.providers.simulated import SimulatedProvider


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="providers-text-10")
def test_providers_text_10(factory):
    packets = []

    class Recorder(SimulatedProvider):
        def generate(self, request):
            if request.stage == "proposal":
                packets.append((self.provider, request.run_id, request.packet()))
            return super().generate(request)

    registry = {provider: Recorder(provider) for provider in ("openai", "anthropic", "google")}
    runs = [seed(factory, suffix="privacy_first"), seed(factory, suffix="privacy_second")]
    drain(factory, registry)
    assert len(packets) == 6 and {run_id for _, run_id, _ in packets} == set(runs)
    by_provider = {}
    for provider, run_id, packet in packets:
        assert packet["evidence"] and packet["allowed_reference_ids"]
        owner_ids = {item.get("owner_id") for item in packet["evidence"]}
        run_ids = {item.get("run_id") for item in packet["evidence"]}
        by_provider.setdefault(provider, []).append((owner_ids, run_ids))
        if owner_ids == {None} and run_ids == {None}:
            serialized = json.dumps(packet)
            assert "owner_test" not in serialized and run_id not in serialized
    if all(
        len(samples) == 2 and all(owners == {"owner_test"} for owners, _ in samples)
        and set().union(*(identities for _, identities in samples)) == set(runs)
        for samples in by_provider.values()
    ):
        raise AuditBehaviorFailure(
            "providers-text-10", "Every provider's proposal packet links two separate meetings to the same internal owner",
        )
    assert all(owners == identities == {None} for samples in by_provider.values() for owners, identities in samples)
