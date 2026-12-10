from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

from pydantic import ValidationError
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import command, start
from backend.tests.test_orchestration import drain
from backend.tests.test_visual import visual_app
from round_robin.api import visual as routes
from round_robin.database.models import utcnow
from round_robin.database.visual_models import DesignOperation
from round_robin.operations.maintenance import maintenance
from round_robin.providers.simulated import SimulatedProvider
from round_robin.visual.renderers.diagram import Diagram, render_diagram
from round_robin.visual.renderers.interface import InterfaceAction, IsolatedRendererRequired
from backend.tests.legacy_native_route import permit_synthetic_native_route


ROOT = Path(__file__).resolve().parents[2]
PROVIDERS = ("openai", "anthropic", "google")
FAKE_BROWSER = r"""
export const errors = { TimeoutError: class TimeoutError extends Error {} };
export class NativeRendererQuarantined extends Error {};

export const chromium = {
  async launch() {
    let route;
    let closed = false;
    let reads = 0;
    const caseName = process.env.ROUND_ROBIN_SYNTHETIC_BROWSER_CASE;
    const page = {
      on() {},
      setDefaultTimeout() {},
      setDefaultNavigationTimeout() {},
      async setContent() {
        if (caseName !== "external-assets") return;
        for (let i = 0; i < 33; i++) {
          await route({
            request: () => ({ url: () => `https://assets.example.invalid/${i}`, resourceType: () => "image" }),
            abort: async () => {},
          });
        }
      },
      locator(selector) {
        return {
          async click() {},
          async fill() {},
          async textContent() {
            if (caseName === "formatted") return "\n  Saved  \n";
            if (caseName === "delayed") return reads++ === 0 ? "Saving" : "Saved";
            return "Saved";
          },
          async inputValue() { return "Saved"; },
          async isVisible() { return true; },
        };
      },
      async screenshot() {
        if (closed) throw new Error("Synthetic page has been closed");
        return Buffer.from("synthetic screenshot bytes");
      },
    };
    return {
      async newContext() {
        return {
          async route(pattern, callback) { route = callback; },
          async routeWebSocket() {},
          on() {},
          async newPage() { return page; },
          async close() { closed = true; },
        };
      },
      version() { return "synthetic-browser"; },
      async close() {},
    };
  },
};
"""


def _browser_result(tmp_path, monkeypatch, *, fixture, actions=()):
    if not (tmp_path / "native-renderer.mjs").exists():
        shutil.copyfile(ROOT / "scripts/native-renderer.mjs", tmp_path / "native-renderer.mjs")
        (tmp_path / "native-renderer-runtime.mjs").write_text(FAKE_BROWSER, encoding="utf-8")
        browser = tmp_path / "node_modules/playwright"
        browser.mkdir(parents=True)
        (browser / "package.json").write_text(
            json.dumps({"name": "playwright", "version": "1.0.0", "type": "module", "main": "index.js"}), encoding="utf-8",
        )
        (browser / "index.js").write_text(FAKE_BROWSER, encoding="utf-8")
    source = '<button id="save">Save</button><p id="result">Saved</p>'
    data = {
        "schema_version": "1.0", "source": source, "source_sha256": sha256(source.encode()).hexdigest(),
        "configuration_hash": "a" * 64, "viewport": {"width": 200, "height": 200},
        "timeout_ms": 2000, "actions": [item.model_dump(mode="json", exclude_none=True) for item in actions],
    }
    monkeypatch.setenv("ROUND_ROBIN_SYNTHETIC_BROWSER_CASE", fixture)
    result = subprocess.run(
        ["node", str(tmp_path / "native-renderer.mjs")], input=json.dumps(data), capture_output=True,
        text=True, cwd=tmp_path, timeout=5,
    )
    return result.returncode, json.loads(result.stdout), data


def _diagram(label="Only after approval", *, third_box=True):
    nodes = [
        {"id": "node_supplier", "label": "Supplier A", "x": 20, "y": 60, "width": 130},
        {"id": "node_delivery", "label": "Delivery", "x": 560, "y": 60, "width": 130},
    ]
    if third_box:
        nodes.append({"id": "node_loan", "label": "Bank loan", "x": 290, "y": 60, "width": 220})
    return {"width": 750, "height": 220, "nodes": nodes,
            "edges": [{"source": "node_supplier", "target": "node_delivery", "label": label}]}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-2")
def test_visual_renderers_native_2():
    label = "Only after approval"
    healthy = render_diagram(Diagram.model_validate(_diagram(label, third_box=False)))
    healthy_blank = render_diagram(Diagram.model_validate(_diagram("", third_box=False)))
    assert healthy.raster.canonical_hash != healthy_blank.raster.canonical_hash
    try:
        masked = render_diagram(Diagram.model_validate(_diagram(label)))
    except (ValidationError, ValueError) as error:
        assert any(term in str(error).lower() for term in ("overlap", "cross", "obscur", "route"))
        return
    blank = render_diagram(Diagram.model_validate(_diagram("")))
    if label.encode() in masked.svg and masked.raster.canonical_hash == blank.raster.canonical_hash:
        raise AuditBehaviorFailure("visual-renderers-native-2", "An unrelated node completely covered an edge label in the rendered PNG")
    assert masked.raster.canonical_hash != blank.raster.canonical_hash


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-4")
def test_visual_renderers_native_4():
    doc = _diagram("", third_box=False)
    assert render_diagram(Diagram.model_validate(doc)).raster.canonical_bytes
    doc["nodes"][0]["label"] = "Müller · €149"
    try:
        drawing = render_diagram(Diagram.model_validate(doc))
    except ValidationError as error:
        details = error.errors()
        if len(details) == 1 and details[0]["loc"] == ("nodes", 0, "label") and "unavailable in the renderer font" in details[0]["msg"].lower():
            raise AuditBehaviorFailure("visual-renderers-native-4", "The diagram font rejected an ordinary supplier name and price") from error
        raise
    assert "Müller · €149".encode() in drawing.svg and drawing.raster.canonical_bytes


def _native_interface(client, meeting):
    result = client.post(f"/api/meetings/{meeting['id']}/design-sessions", json=command(
        mode="improve", maximum_usd="0", recipients=[],
        brief={"purpose": "Compare two interface panels", "audience": "Reviewer", "domain": "native_interface",
               "width": 300, "height": 240},
    ))
    assert result.status_code == 201, result.text
    return result.json()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-5")
def test_visual_renderers_native_5(visual_app, monkeypatch):
    app, client, meeting, _ = visual_app
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-renderer:local")
    design = _native_interface(client, meeting)
    calls = []

    def unavailable(source, **kwargs):
        calls.append(source)
        raise IsolatedRendererRequired("The synthetic renderer is not installed")

    monkeypatch.setattr(routes, "render_interface", unavailable)
    permit_synthetic_native_route(monkeypatch)
    result = client.post(f"/api/design-sessions/{design['id']}/native-interface", json=command(
        source="<p>Supplier comparison</p>", actions=[], expected_revision=design["revision"],
    ))
    updated = client.get(f"/api/design-sessions/{design['id']}").json()
    assert not updated["versions"]
    if result.status_code == 422 and result.json()["error"]["code"] == "native_render_failed" and updated["state"]["renderer_attempts"] == 1:
        assert calls == ["<p>Supplier comparison</p>"]
        raise AuditBehaviorFailure("visual-renderers-native-5", "An unavailable renderer consumed an allowance without rendering")
    assert updated["state"]["renderer_attempts"] == 0


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-6")
def test_visual_renderers_native_6(visual_app, monkeypatch):
    app, client, meeting, _ = visual_app
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_DIAGRAM_ENABLED", "1")
    fixture = _diagram("quoted price", third_box=False)
    design = client.post(f"/api/meetings/{meeting['id']}/design-sessions", json=command(
        mode="review_only", maximum_usd="0", recipients=[],
        brief={"purpose": "Compare the approved suppliers", "audience": "Reviewer", "domain": "structured_diagram",
               "width": fixture["width"], "height": fixture["height"]},
    ))
    assert design.status_code == 201
    accepted = design.json()
    artifact = client.post(f"/api/design-sessions/{accepted['id']}/native-diagram", json=command(
        expected_revision=accepted["revision"], diagram=fixture,
    ))
    assert artifact.status_code == 201 and artifact.json()["render_status"] == "ready"
    version, = artifact.json()["versions"]
    assert version["source_kind"] == "native_diagram"

    started = start(client, meeting)
    assert started.status_code == 202
    packets = []

    class RecordPacket(SimulatedProvider):
        def generate(self, request):
            packets.append(request.packet())
            return super().generate(request)

    drain(app.state.session_factory, {provider: RecordPacket(provider) for provider in PROVIDERS})
    assert {item["stage"] for item in packets} >= {"proposal", "synthesis", "audit"}
    report = client.get(f"/api/runs/{started.json()['id']}/report")
    assert report.status_code == 200
    source_id = version["id"]
    associated = any(source_id in json.dumps(item) for item in packets) or source_id in report.text
    if not associated:
        raise AuditBehaviorFailure("visual-renderers-native-6", "The owner-authored native artifact stayed outside the decision meeting")
    assert "quoted price" in json.dumps(packets) or "quoted price" in report.text


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-7")
def test_visual_renderers_native_7(tmp_path, monkeypatch):
    action = InterfaceAction.model_validate({
        "action": "click", "selector": "#save", "assertion": {"selector": "#result", "text": "Saved"},
    })
    _, control, _ = _browser_result(tmp_path, monkeypatch, fixture="control", actions=[action])
    assert control["checks"][0]["assertion"] == "passed"
    observed = []
    for case in ("formatted", "delayed"):
        code, result, _ = _browser_result(tmp_path, monkeypatch, fixture=case, actions=[action])
        assert code == 0 and result["screenshot_base64"]
        observed.append(result["checks"][0]["assertion"])
    if "failed" in observed:
        raise AuditBehaviorFailure("visual-renderers-native-7", "A declarative assertion failed on formatted or asynchronously updated text")
    assert observed == ["passed", "passed"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-8")
def test_visual_renderers_native_8(tmp_path, monkeypatch):
    code, control, _ = _browser_result(tmp_path, monkeypatch, fixture="control")
    assert code == 0 and control["screenshot_base64"] and not control["network_attempts"]
    code, observed, _ = _browser_result(tmp_path, monkeypatch, fixture="external-assets")
    if code == 1 and observed.get("error") == "render_failed":
        raise AuditBehaviorFailure("visual-renderers-native-8", "Blocked ordinary assets discarded the existing viewport screenshot")
    assert code == 0 and observed["screenshot_base64"]
    assert all(item["disposition"] == "blocked" for item in observed["network_attempts"])


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-9")
def test_visual_renderers_native_9(tmp_path, monkeypatch):
    unicode_value = "𠀀" * 1200
    action = InterfaceAction.model_validate({"action": "fill", "selector": "#product", "value": unicode_value})
    valid, result, _ = _browser_result(
        tmp_path, monkeypatch, fixture="unicode", actions=[InterfaceAction(action="fill", selector="#product", value="A" * 1200)],
    )
    assert valid == 0 and result["checks"][0]["status"] == "passed"
    code, rendered, data = _browser_result(tmp_path, monkeypatch, fixture="unicode", actions=[action])
    assert data["actions"][0]["value"] == unicode_value
    if code == 1 and rendered.get("error") == "render_failed":
        raise AuditBehaviorFailure("visual-renderers-native-9", "The runner rejects a Unicode fill accepted by the API's length contract")
    assert code == 0 and rendered["checks"][0]["status"] == "passed"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-10")
def test_visual_renderers_native_10(visual_app, monkeypatch):
    app, client, meeting, _ = visual_app
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-renderer:local")
    design = _native_interface(client, meeting)
    identity = uuid4()

    def interrupted(*args, **kwargs):
        raise RuntimeError("synthetic renderer interrupted before publication")

    monkeypatch.setattr(routes, "render_interface", interrupted)
    permit_synthetic_native_route(monkeypatch)
    with pytest.raises(RuntimeError, match="synthetic renderer interrupted"):
        client.post(f"/api/design-sessions/{design['id']}/native-interface", json={
            "command_id": str(identity), "expected_revision": design["revision"], "source": "<p>Comparison</p>", "actions": [],
        })
    factory = app.state.session_factory
    operation = f"visualrender_{identity.hex}"
    with factory.begin() as session:
        row = session.get(DesignOperation, operation)
        assert row.payload["status"] == "reserved"
        row.created_at = utcnow() - timedelta(minutes=12)
    result = maintenance(factory, app.state.settings.artifact_directory)
    assert result["provider_requests"] == 0
    with factory() as session:
        status = session.get(DesignOperation, operation).payload["status"]
    receipt = client.get(f"/api/commands/{identity}")
    assert receipt.status_code == 200
    render_status = receipt.json()["result"]["render_status"]
    if status == "reserved" and render_status == "pending":
        raise AuditBehaviorFailure("visual-renderers-native-10", "The production cleanup tick left an interrupted native render and hold unresolved")
    assert status == "released" and render_status in {"expired", "failed"}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-11")
def test_visual_renderers_native_11():
    qa_path = ROOT / "scripts/pdf-qa.Dockerfile"
    if qa_path.is_file():
        instructions = [line.split() for line in qa_path.read_text().splitlines() if line.strip() and not line.lstrip().startswith("#")]
        images = [tokens[1] for tokens in instructions if tokens[0] == "FROM"]
        users = [tokens[1] for tokens in instructions if tokens[0] == "USER"]
        assert images
        if images == ["debian:bookworm-slim"] and not users:
            raise AuditBehaviorFailure("visual-renderers-native-11", "The PDF QA image has a floating base and no unprivileged runtime user")
        assert all("@sha256:" in image for image in images) and users[-1] not in {"root", "0", "0:0"}
    native = (ROOT / "scripts/native-renderer.Dockerfile").read_text()
    if "apt-get upgrade -y" in native and "snapshot.ubuntu.com" not in native:
        raise AuditBehaviorFailure("visual-renderers-native-11", "The pinned renderer base is upgraded from unpinned package repositories")
    assert "apt-get upgrade -y" not in native or "snapshot.ubuntu.com" in native
