"""Native rendering stays quarantined at every public execution boundary."""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
from round_robin.api import visual
from round_robin.database.models import Command
from round_robin.database.visual_models import (
    DesignOperation,
    DesignSession,
    DesignVersion,
)
from round_robin.visual.renderers import interface
from sqlalchemy import select

from backend.tests.test_api import command, create
from backend.tests.test_hosted import hosted as hosted  # noqa: PLC0414
from backend.tests.test_hosted import session_client
from backend.tests.test_visual import visual_app as visual_app  # noqa: PLC0414


def _assert_native_api_closed(app, client, meeting, monkeypatch):
    monkeypatch.setenv("ROUND_ROBIN_VISUAL_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-enabled-image")
    calls = []

    def rendering_would_begin(*args, **kwargs):
        calls.append((args, kwargs))
        raise interface.IsolatedRendererRequired("Synthetic renderer is unavailable")

    monkeypatch.setattr(visual, "render_interface", rendering_would_begin)
    response = client.post(f"/api/meetings/{meeting['id']}/design-sessions", json=command(
        mode="review_only", maximum_usd="0", recipients=[],
        brief={"purpose": "Quarantine boundary", "audience": "Test reviewer",
               "domain": "native_interface", "width": 400, "height": 300},
    ))
    assert response.status_code == 201, response.text
    design = response.json()
    identity = uuid4()
    body = command(expected_revision=design["revision"], source="<script>throw 1</script>", actions=[])
    body["command_id"] = str(identity)
    with app.state.session_factory() as session:
        saved = session.get(DesignSession, design["id"])
        before = (saved.revision, dict(saved.state))
    endpoint = f"/api/design-sessions/{design['id']}/native-interface"
    for _ in range(2):
        denied = client.post(endpoint, json=body)
        assert denied.status_code == 404, denied.text
        assert denied.json()["error"]["code"] == "native_renderer_disabled"
    caps = client.get("/api/visual/capabilities")
    assert caps.status_code == 200, caps.text
    assert caps.json()["native_interface_enabled"] is False
    assert caps.json()["executable_interface_renderer"] == "disabled"
    assert calls == []
    with app.state.session_factory() as session:
        saved = session.get(DesignSession, design["id"])
        assert (saved.revision, saved.state) == before
        assert session.scalar(select(Command).where(Command.command_id == str(identity))) is None
        assert session.get(DesignOperation, "visualrender_" + identity.hex) is None
        assert session.scalar(select(DesignVersion).where(DesignVersion.session_id == design["id"])) is None


def test_local_native_api_cannot_be_enabled_or_replayed(visual_app, monkeypatch):
    app, client, meeting, _ = visual_app
    _assert_native_api_closed(app, client, meeting, monkeypatch)


def test_hosted_native_api_cannot_be_enabled_or_replayed(hosted, monkeypatch):
    client, _, csrf, _ = session_client(hosted)
    with client:
        client.headers["x-csrf-token"] = csrf
        _assert_native_api_closed(hosted, client, create(client), monkeypatch)


@pytest.mark.parametrize("environment_enabled", ["0", "1"])
def test_direct_python_render_cannot_launch_docker(monkeypatch, environment_enabled):
    monkeypatch.setenv("ROUND_ROBIN_VISUAL_ENABLED", environment_enabled)
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", environment_enabled)
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-enabled-image")
    launches = []

    def no_process(*args, **kwargs):
        launches.append(args[0])
        raise AssertionError("Native rendering attempted a subprocess")

    monkeypatch.setattr(interface.subprocess, "Popen", no_process)
    with pytest.raises(interface.IsolatedRendererRequired, match="quarantin"):
        interface.render_interface(
            "<button id='run'>Run</button>", (400, 300), [],
            configuration=interface.NativeRendererConfiguration(True, "synthetic-enabled-image"),
        )
    assert launches == []


def test_real_native_cli_refuses_valid_source_without_launching_browser(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[2]
    runner = tmp_path / "native-renderer.mjs"
    shutil.copyfile(root / "scripts/native-renderer.mjs", runner)
    adapter = root / "scripts/native-renderer-runtime.mjs"
    # Parent has no adapter; this keeps BEFORE a valid runner invocation rather
    # than a missing-new-module fixture failure.
    if adapter.exists():
        shutil.copyfile(adapter, tmp_path / adapter.name)
    package = tmp_path / "node_modules/playwright"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({
        "name": "playwright", "version": "1.0.0", "type": "module", "main": "index.js",
    }))
    marker = tmp_path / "browser-launch-attempted"
    (package / "index.js").write_text(
        "import {writeFileSync} from 'node:fs';\n"
        "export const errors = {TimeoutError: class TimeoutError extends Error {}};\n"
        "export const chromium = {async launch(){writeFileSync(process.env.NATIVE_QUARANTINE_TEST_MARKER,'attempted');throw new Error('Browser launch attempted');}};\n"
    )
    monkeypatch.setenv("NATIVE_QUARANTINE_TEST_MARKER", str(marker))
    monkeypatch.setenv("ROUND_ROBIN_VISUAL_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-enabled-image")
    source = "<button id='run'>Run</button>"
    packet = {"schema_version": "1.0", "source": source,
              "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
              "configuration_hash": "a" * 64, "viewport": {"width": 400, "height": 300},
              "actions": [], "timeout_ms": 2000}
    result = subprocess.run(["node", str(runner)], input=json.dumps(packet),
                            capture_output=True, text=True, timeout=5, cwd=tmp_path, check=False)
    assert result.returncode == 1
    assert json.loads(result.stdout) == {"schema_version": "1.0", "error": "native_renderer_disabled"}
    assert not marker.exists()
    assert not result.stderr
