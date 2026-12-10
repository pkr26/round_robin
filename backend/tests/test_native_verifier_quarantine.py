"""The quarantined native CLI profile refuses work before any child or service."""
import pytest

from backend.tests.test_deep_evidence_supervisors import (
    verifier as verifier,  # noqa: PLC0414
)
from scripts import verify


@pytest.mark.parametrize("services", [False, True])
@pytest.mark.parametrize("existing_output", [False, True])
def test_native_verification_profile_is_rejected_before_any_work(
    verifier, monkeypatch, capsys, services, existing_output
):
    output = verifier["output"]
    sentinel = "Existing output belongs to an earlier invocation.\n"
    if existing_output:
        output.write_text(sentinel)
    argv = ["verify", "--native", "--output", str(output)]
    if services:
        argv.append("--services")
    monkeypatch.setattr(verify.sys, "argv", argv)
    # The retained verifier fixture uses inert run/Popen/service/SQL doubles.
    # Therefore a parent failure cannot launch Docker, tests or actual services.
    with pytest.raises(SystemExit) as refused:
        verify.main()
    assert refused.value.code == 2
    assert "quarantin" in capsys.readouterr().err.lower()
    assert verifier["commands"] == []
    assert verifier["processes"] == []
    assert verifier["signals"] == []
    assert verifier["sql"] == []
    assert verifier["ready_calls"] == 0
    if existing_output:
        assert output.read_text() == sentinel
    else:
        assert not output.exists()
