"""DecisionBench stands on its own: no module imports a test module, and the suite never reaches the network."""

from __future__ import annotations

import ast
from pathlib import Path
import socket

import pytest

ROOT = Path(__file__).resolve().parents[2]
#: Where no module may import a test module: the benchmark (its tests included), the product, the repository's scripts
#: and the study runner. backend/tests is left out: its tests share helpers across test modules, which REGISTER.md allows
#: for the registered checks.
SCANNED = (ROOT / "evals", ROOT / "backend" / "src", ROOT / "scripts", ROOT / "experiments")


@pytest.fixture(autouse=True)
def default_network_profile(monkeypatch):
    """The boundary lets loopback through when ROUND_ROBIN_TEST_ALLOW_LOOPBACK=1 (the integration profile); these tests
    check the default profile, as backend/tests/test_offline_boundary.py does."""
    monkeypatch.delenv("ROUND_ROBIN_TEST_ALLOW_LOOPBACK", raising=False)


def imported_modules(path: Path) -> set[str]:
    """Every module a file imports, by dotted name: ``from a import b`` counts as ``a`` and ``a.b``, and a constant
    passed to ``import_module`` or ``__import__`` counts too."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            found.add(base)
            found |= {f"{base}.{alias.name}" if base and not base.endswith(".") else base + alias.name for alias in node.names}
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) in {"import_module", "__import__"}:
            found |= {argument.value for argument in node.args if isinstance(argument, ast.Constant) and isinstance(argument.value, str)}
    return found


def importers_of_test_modules(roots) -> dict[str, list[str]]:
    """{file: the test modules it imports} for every Python file under ``roots`` that imports one."""
    offenders = {}
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            bad = sorted(name for name in imported_modules(path) if name.rsplit(".", 1)[-1].startswith("test_"))
            if bad:
                offenders[path.relative_to(root).as_posix()] = bad
    return offenders


def test_no_module_imports_a_test_module():
    """The gap round's harness imported seed() and drain() from a test file; evals/driver.py now holds them."""
    assert sum(1 for root in SCANNED for _ in root.rglob("*.py")) > 100
    assert importers_of_test_modules(SCANNED) == {}


def test_the_scan_finds_every_way_of_importing_a_test_module(tmp_path):
    sources = {"plain.py": "import backend.tests.test_orchestration\n",
               "named.py": "from backend.tests.test_orchestration import drain\n",
               "module.py": "from backend.tests import test_orchestration\n",
               "relative.py": "from .test_helpers import seed\nfrom . import test_siblings\n",
               "dynamic.py": "import importlib\nimportlib.import_module('backend.tests.test_api')\n__import__('test_x')\n",
               "clean.py": "from evals import driver\nimport tests_support\nfrom backend.tests.hang_guard import X\nfrom . import helpers\n"}
    for name, text in sources.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    assert importers_of_test_modules([tmp_path]) == {
        "dynamic.py": ["backend.tests.test_api", "test_x"], "module.py": ["backend.tests.test_orchestration"],
        "named.py": ["backend.tests.test_orchestration"], "plain.py": ["backend.tests.test_orchestration"],
        "relative.py": [".test_helpers", ".test_siblings"]}


@pytest.mark.parametrize("host", ["example.com", "api.openai.com", "127.0.0.1"])
def test_the_suite_runs_behind_the_offline_boundary(host):
    with pytest.raises(RuntimeError, match="offline test network boundary"):
        socket.getaddrinfo(host, 443)
    with pytest.raises(RuntimeError, match="offline test network boundary"):
        socket.create_connection((host, 443), timeout=0.01)
