"""The native runtime adapter contributes to production coverage attestation."""
import hashlib
import json

from backend.tests.test_exhaustive_coverage_gate import (
    evidence as evidence,  # noqa: PLC0414
)
from scripts import coverage_gate as gate

RUNTIME = "scripts/native-renderer-runtime.mjs"
RUNNER = "scripts/native-renderer.mjs"


def capture_runtime(evidence, monkeypatch):
    root, _, python, frontend, native = evidence
    path = root / RUNTIME
    path.write_text("export const nativeDisabled = true;\n")
    monkeypatch.setattr(gate, "ROOT", root)
    manifest_path = root / "manifest.json"
    assert gate.main(["--manifest", str(manifest_path), "--capture"]) == 0
    return root, json.loads(manifest_path.read_text()), python, frontend, native


def test_manifest_capture_includes_native_runtime_as_production(evidence, monkeypatch):
    root, manifest, *_ = capture_runtime(evidence, monkeypatch)
    expected = hashlib.sha256((root / RUNTIME).read_bytes()).hexdigest()
    assert manifest["sources"].get(RUNTIME) == expected
    assert manifest["verification_inputs"].get(RUNTIME) == expected


def test_native_report_cannot_omit_current_runtime_adapter(evidence, monkeypatch):
    inputs = capture_runtime(evidence, monkeypatch)
    result = gate.evaluate(*inputs)
    assert not result["passed"], result
    assert any("native_renderer report must include every current production file" in message
               for message in result["failures"]), result
    assert result["source_manifest_verified"] and result["verification_inputs_verified"]


def test_runtime_coverage_is_counted_in_native_service_floor(evidence, monkeypatch):
    root, manifest, python, frontend, native = capture_runtime(evidence, monkeypatch)
    native["files"][RUNTIME] = {
        "sha256": hashlib.sha256((root / RUNTIME).read_bytes()).hexdigest(),
        "lines": {"covered": 1, "total": 1}, "branches": {"covered": 0, "total": 0},
    }
    complete = gate.evaluate(root, manifest, python, frontend, native)
    assert complete["passed"], complete
    assert set(complete["services"]["native_renderer"]["files"]) == {RUNNER, RUNTIME}
    assert "tooling" not in complete["services"]
    native["files"][RUNTIME]["lines"]["covered"] = 0
    missing = gate.evaluate(root, manifest, python, frontend, native)
    assert not missing["passed"], missing
    assert missing["services"]["native_renderer"]["lines"]["total"] == 2
    assert any("native_renderer lines must exceed 95% (1/2)" in message
               for message in missing["failures"]), missing
