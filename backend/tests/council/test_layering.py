"""The Council packages' layering and size budgets (IMPROVEMENT_PLAN 3.1, 3.6 and 6 A1.7; redesign note section 2 rule 4).

A standard-library AST walk stands in for import-linter, ruff's C901 and a line counter, so nothing new is needed offline:

- domain/, deliberation/ and decision/ import no sqlalchemy, fastapi, httpx, celery or round_robin.database, directly or
  through any first-party module they import (importing a module also runs its parent packages, so those count too);
- domain/ imports neither deliberation/ nor decision/;
- decision/readiness.py never reaches deliberation/, and imports from the product only the domain layer and the
  readiness core it re-exports (reports/readiness.py); deliberation/ may import it, and does;
- deliberation/ and ledger/ do not import each other, and gateway/ does not import deliberation.decide (ledger/ and
  gateway/ do not exist yet, so today these hold for every module there is);
- deliberation/ does not reach round_robin.providers, and no module there names the legacy footprint and packet-size
  limits (FOOTPRINT: contribution_footprint, MAX_CONTRIBUTION_FOOTPRINT, MAX_INITIAL_PACKET_BYTES and MAX_PACKET_BYTES) as
  a name, an attribute, an imported name or a string (IMPROVEMENT_PLAN 4.2: tokens, not bytes);
- no council code, the three packages, COUNCIL_MODULES and the functions of COUNCIL_FUNCTIONS, names one of those limits or
  what carries the standard meeting's caps of 24 passages and 2,000 characters a passage (LEGACY_CAPS; docs/adr/0032);
- every function in the three packages has cyclomatic complexity at most 15 and at most 60 lines, and every file there
  has at most 600 lines; so does each module of the Council-Quick executor (COUNCIL_MODULES), and each function that
  this item adds to a legacy module, with the run view it changes (COUNCIL_FUNCTIONS), each named one by one
  (rd-7-quick-executor).

The import rules are one table (RULES): the product test reads it, and hand-written trees at the real package paths
break each rule in each package it constrains and for each name it forbids (BROKEN), so a misspelt package or name in a
rule fails. The size and complexity budgets and the readiness module's direct imports are run on trees written to break
them too.
"""

from __future__ import annotations

import ast
from pathlib import Path
import textwrap

import pytest

import round_robin

ROOT = Path(round_robin.__file__).resolve().parents[1]
PACKAGES = ("domain", "deliberation", "decision")
#: The modules each package must hold (rd-2-decide-rule's scope, rd-3-evidence-quotes' agenda and quotes,
#: rd-4-stage-contracts' schemas, salvage, diagnostics and packets, rd-5-scripted-seats' scripts and simulator,
#: rd-6-council-tables-spec's spec, rd-8-record-minutes-replays' minutes, record and build, and rd-10-capacity-model's
#: capacity).
EXPECTED = {"domain": {"__init__", "calculator", "capacity", "frame", "money"},
            "deliberation": {"__init__", "agenda", "board", "decide", "diagnostics", "eliminate", "minutes", "packets", "quotes", "salvage", "schemas",
                             "scripts", "simulator", "spec", "vote"},
            "decision": {"__init__", "build", "readiness", "record"}}
FORBIDDEN = ("sqlalchemy", "fastapi", "httpx", "celery", "round_robin.database")
MAX_COMPLEXITY, MAX_FUNCTION_LINES, MAX_FILE_LINES = 15, 60, 600
#: The product modules decision/readiness.py may import: the domain layer and the core it re-exports.
READINESS_ALLOWED = ("round_robin.domain", "round_robin.reports.readiness")
#: Each import rule: the packages it constrains and the names their modules may not reach, directly or through the
#: first-party modules they import. The product test and the broken-tree tests read this one table.
RULES = {
    "no-io-libraries": (PACKAGES, FORBIDDEN),
    "domain-imports-neither-deliberation-nor-decision": (("domain",), ("round_robin.deliberation", "round_robin.decision")),
    "decision-never-reaches-deliberation": (("decision",), ("round_robin.deliberation",)),
    "deliberation-does-not-import-ledger": (("deliberation",), ("round_robin.ledger",)),
    "ledger-does-not-import-deliberation": (("ledger",), ("round_robin.deliberation",)),
    "gateway-does-not-import-decide": (("gateway",), ("round_robin.deliberation.decide",)),
    "deliberation-does-not-import-providers": (("deliberation",), ("round_robin.providers",)),
}
#: The legacy byte limits on contributions and packets (providers/base.py), which the Council replaces with token budgets.
FOOTPRINT = ("contribution_footprint", "MAX_CONTRIBUTION_FOOTPRINT", "MAX_INITIAL_PACKET_BYTES", "MAX_PACKET_BYTES")
#: Those, and the functions and types through which the standard meeting applies its caps on evidence.
LEGACY_CAPS = (*FOOTPRINT, "packet_ceilings", "plan_input_evidence", "input_packet_error", "validated_evidence", "StoredEvidence", "EvidencePassage",
               "ProviderRequest")
#: The modules of the Council-Quick executor outside the three packages, and the functions added for it to legacy modules,
#: with run_view, by their path under round_robin/ and qualified name (rd-7-quick-executor, rd-9-owner-attestations;
#: IMPROVEMENT_PLAN 6 A1.7).
COUNCIL_MODULES = ("orchestration/council.py", "orchestration/council_store.py", "orchestration/council_steps.py", "orchestration/council_attestations.py",
                   "api/council_views.py")
COUNCIL_FUNCTIONS = {"worker/tasks.py": ("council_claim", "_council_adapter", "_opening_claim", "_clerk_claim", "council_receipt", "_fail_council_opening"),
                     "reports/read_adapters.py": ("read_council_report",),
                     "api/events.py": ("council_run", "council_validity", "_certified", "_report_readiness", "current_report_row", "run_view"),
                     "api/assessments.py": ("_readable_run", "_council_page", "_attest_council"),
                     "api/preflight.py": ("council_configuration", "configuration_for", "pinned_depth", "council_seat_error", "council_input_error",
                                          "council_preflight_error"),
                     "providers/http.py": ("HTTPProvider._council_payload", "HTTPProvider._body", "HTTPProvider._check_council_fit"),
                     "schemas/application.py": ("PreflightRequest.council_pair",)}


# --- the checker ------------------------------------------------------------------------------------------------------


def module_name(root: Path, path: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def module_file(root: Path, name: str) -> Path | None:
    base = root.joinpath(*name.split("."))
    return next((candidate for candidate in (base.with_suffix(".py"), base / "__init__.py") if candidate.is_file()), None)


def imports(path: Path, module: str) -> set[str]:
    """Every name an import statement in the file names, anywhere in it: absolute names, relative ones resolved against the
    module, and for ``from x import y`` both x and x.y (y may be a submodule)."""
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".")
            anchor = ".".join(parts[:len(parts) - node.level + 1]) if node.level else ""
            base = ".".join(part for part in (anchor, node.module or "") if part)
            found.add(base)
            found.update(f"{base}.{alias.name}" for alias in node.names)
    return found


def closure(root: Path, start: str) -> set[str]:
    """Every name that importing ``start`` imports, following first-party modules and the packages that hold them."""
    seen, names, pending = set(), set(), [start]
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        parts = name.split(".")
        pending.extend(".".join(parts[:index]) for index in range(1, len(parts)))
        path = module_file(root, name)
        for imported in imports(path, name) if path is not None else ():
            names.add(imported)
            if imported.split(".")[0] == "round_robin":
                pending.append(imported)
    return names | seen


def _under(name: str, prefix: str) -> bool:
    return name == prefix or name.startswith(prefix + ".")


def modules(root: Path, package: str) -> dict[str, Path]:
    directory = root / "round_robin" / package
    return {module_name(root, path): path for path in sorted(directory.rglob("*.py"))} if directory.is_dir() else {}


def reaches(root: Path, packages: tuple[str, ...], targets: tuple[str, ...]) -> list[str]:
    """Each module of ``packages`` whose import closure holds a name under one of ``targets``, with those names."""
    found = []
    for package in packages:
        for name in modules(root, package):
            hits = sorted(item for item in closure(root, name) if any(_under(item, target) for target in targets))
            if hits:
                found.append(f"{name}: {', '.join(hits)}")
    return found


def direct(root: Path, module: str, allowed: tuple[str, ...]) -> list[str]:
    """The first-party names ``module`` imports itself that are not under one of ``allowed``."""
    path = module_file(root, module)
    return sorted(name for name in imports(path, module) if _under(name, "round_robin") and not any(_under(name, item) for item in allowed))


DECISIONS = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.Assert, ast.comprehension, ast.match_case)


def complexity(function: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """McCabe complexity, counted at least as strictly as ruff's C901: 1, plus 1 for each if, elif, conditional expression,
    loop, except clause, assert, match case, comprehension clause (each ``for`` and each ``if``), nested function and
    lambda, plus 1 for each extra operand of ``and`` or ``or``, plus 1 for a try or try* with an else. A nested function
    counts in its holder too."""
    score = 1
    for node in ast.walk(function):
        if node is function:
            continue
        score += isinstance(node, DECISIONS) + isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        if isinstance(node, ast.comprehension):
            score += len(node.ifs)
        elif isinstance(node, ast.BoolOp):
            score += len(node.values) - 1
        elif isinstance(node, (ast.Try, ast.TryStar)) and node.orelse:
            score += 1
    return score


def named(tree: ast.AST, wanted: tuple[str, ...]) -> list[str]:
    """Each place in ``tree`` that names one of ``wanted``, as its line and the word: a name, an attribute, an imported name (or
    its alias) or a string constant."""
    found = []
    for node in ast.walk(tree):
        words = {ast.Name: lambda item: [item.id], ast.Attribute: lambda item: [item.attr], ast.alias: lambda item: [item.name, item.asname],
                 ast.Constant: lambda item: [item.value] if isinstance(item.value, str) else []}.get(type(node), lambda item: [])(node)
        found.extend(f"{node.lineno if hasattr(node, 'lineno') else 0}: {word}" for word in words if word in wanted)
    return found


def footprint_uses(root: Path, package: str) -> list[str]:
    """Each place a module of ``package`` names one of FOOTPRINT (``named``)."""
    return [f"{name}:{use}" for name, path in modules(root, package).items() for use in named(ast.parse(path.read_text(encoding="utf-8")), FOOTPRINT)]


def cap_uses(root: Path) -> list[str]:
    """Each place the council's code names one of LEGACY_CAPS: a module of the three packages or of COUNCIL_MODULES, or a
    function of COUNCIL_FUNCTIONS."""
    found = [f"{name}:{use}" for package in PACKAGES for name, path in modules(root, package).items()
             for use in named(ast.parse(path.read_text(encoding="utf-8")), LEGACY_CAPS)]
    found += [f"{relative}:{use}" for relative in COUNCIL_MODULES for use in named(ast.parse((root / "round_robin" / relative).read_text(encoding="utf-8")), LEGACY_CAPS)]
    for relative, names in COUNCIL_FUNCTIONS.items():
        functions = defined(ast.parse((root / "round_robin" / relative).read_text(encoding="utf-8")))
        found += [f"{relative}:{name}:{use}" for name in names if name in functions for use in named(functions[name], LEGACY_CAPS)]
    return found


def budgets(root: Path, packages: tuple[str, ...]) -> list[str]:
    """Every function over the complexity or length budget and every file over the length budget, in ``packages``."""
    found = []
    for package in packages:
        for name, path in modules(root, package).items():
            source = path.read_text(encoding="utf-8")
            if len(source.splitlines()) > MAX_FILE_LINES:
                found.append(f"{name}: {len(source.splitlines())} lines")
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                lines, score = node.end_lineno - node.lineno + 1, complexity(node)
                if lines > MAX_FUNCTION_LINES or score > MAX_COMPLEXITY:
                    found.append(f"{name}.{node.name}: complexity {score}, {lines} lines")
    return found


def _over(name: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    lines, score = node.end_lineno - node.lineno + 1, complexity(node)
    return [f"{name}: complexity {score}, {lines} lines"] if lines > MAX_FUNCTION_LINES or score > MAX_COMPLEXITY else []


def defined(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """The module's functions and its classes' methods, by qualified name."""
    found = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = node
        elif isinstance(node, ast.ClassDef):
            found.update({f"{node.name}.{item.name}": item for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))})
    return found


def council_budgets(root: Path) -> list[str]:
    """Every function over the complexity or length budget, and every file over the length budget, of COUNCIL_MODULES, and
    every function of COUNCIL_FUNCTIONS over the budget or missing, under ``root``."""
    found = []
    for relative in COUNCIL_MODULES:
        source = (root / "round_robin" / relative).read_text(encoding="utf-8")
        if len(source.splitlines()) > MAX_FILE_LINES:
            found.append(f"{relative}: {len(source.splitlines())} lines")
        found += [problem for node in ast.walk(ast.parse(source)) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                  for problem in _over(f"{relative}:{node.name}", node)]
    for relative, names in COUNCIL_FUNCTIONS.items():
        functions = defined(ast.parse((root / "round_robin" / relative).read_text(encoding="utf-8")))
        found += [f"{relative}:{name}: missing" for name in names if name not in functions]
        found += [problem for name in names if name in functions for problem in _over(f"{relative}:{name}", functions[name])]
    return found


# --- the rules on the product -----------------------------------------------------------------------------------------


def test_the_council_packages_hold_their_modules():
    assert PACKAGES == tuple(EXPECTED)
    for package, expected in EXPECTED.items():
        present = {name.rpartition(".")[2] if not name.endswith(package) else "__init__" for name in modules(ROOT, package)}
        assert expected <= present, (package, sorted(present))


def test_every_import_rule_holds_on_the_product():
    for name, (packages, targets) in RULES.items():
        assert reaches(ROOT, packages, targets) == [], name


def test_the_walk_follows_the_harvested_core():
    # domain/calculator.py reaches research/ and schemas/, and through schemas/__init__.py the modules that package imports.
    found = closure(ROOT, "round_robin.domain.calculator")
    assert {"round_robin.research.calculator", "round_robin.schemas.briefs", "round_robin.schemas.preflight", "pydantic"} <= found


def test_decision_readiness_imports_only_the_domain_layer_and_its_core():
    assert direct(ROOT, "round_robin.decision.readiness", READINESS_ALLOWED) == []
    # deliberation/ may import decision.readiness, and decide.py does.
    assert "round_robin.decision.readiness" in imports(module_file(ROOT, "round_robin.deliberation.decide"), "round_robin.deliberation.decide")


def test_every_function_and_file_of_the_council_packages_fits_the_budgets():
    assert budgets(ROOT, PACKAGES) == []


def test_the_council_executors_modules_and_the_council_functions_of_legacy_modules_fit_the_budgets():
    assert council_budgets(ROOT) == []


def test_deliberation_never_names_the_legacy_footprint_or_packet_byte_limits():
    assert footprint_uses(ROOT, "deliberation") == []
    # The names are still the legacy limits' own, so a scan for them finds them where they live.
    assert {use.rpartition(": ")[2] for use in footprint_uses(ROOT, "providers")} >= set(FOOTPRINT)


def test_council_code_never_names_what_carries_the_standard_meetings_caps_on_evidence():
    assert cap_uses(ROOT) == []
    # Each name is still one of the standard meeting's, so the same scan finds it there.
    legacy = ("providers/base.py", "orchestration/controller.py", "api/preflight.py", "schemas/views.py", "schemas/evidence.py")
    found = {use.partition(": ")[2] for relative in legacy for use in named(ast.parse((ROOT / "round_robin" / relative).read_text(encoding="utf-8")), LEGACY_CAPS)}
    defined_there = {node.name for relative in legacy for node in ast.walk(ast.parse((ROOT / "round_robin" / relative).read_text(encoding="utf-8")))
                     if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    assert set(LEGACY_CAPS) <= found | defined_there


# --- the checker finds what it is for ---------------------------------------------------------------------------------


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
    return root


@pytest.mark.parametrize("files, targets, expected", [
    pytest.param({"round_robin/domain/frame.py": "import sqlalchemy\n"}, FORBIDDEN, ["round_robin.domain.frame: sqlalchemy"], id="direct"),
    pytest.param({"round_robin/domain/frame.py": "from round_robin.research import calculator\n",
                  "round_robin/research/calculator.py": "from ..database.models import Run\n"},
                 FORBIDDEN, ["round_robin.domain.frame: round_robin.database, round_robin.database.models, round_robin.database.models.Run"],
                 id="transitive-relative"),
    pytest.param({"round_robin/domain/frame.py": "from round_robin.schemas.briefs import Option\n",
                  "round_robin/schemas/__init__.py": "from .events import Event\n", "round_robin/schemas/briefs.py": "",
                  "round_robin/schemas/events.py": "def later():\n    import httpx.client\n"},
                 FORBIDDEN, ["round_robin.domain.frame: httpx.client"], id="through-a-parent-package"),
    pytest.param({"round_robin/domain/frame.py": "from .. import deliberation\n", "round_robin/deliberation/__init__.py": ""},
                 ("round_robin.deliberation",), ["round_robin.domain.frame: round_robin.deliberation"], id="domain-to-deliberation"),
    pytest.param({"round_robin/domain/frame.py": "import celery_tools\n"}, FORBIDDEN, [], id="a-prefix-is-not-a-package"),
])
def test_the_import_checker_finds_each_kind_of_import(tmp_path, files, targets, expected):
    root = write(tmp_path, files)
    assert reaches(root, ("domain",), targets) == expected


#: For each rule, a tree written to break it at the real package paths, in each package the rule constrains and for each
#: name it forbids, and what the checker must report.
BROKEN = [
    ("no-io-libraries", {"round_robin/domain/frame.py": "import sqlalchemy\n", "round_robin/deliberation/board.py": "from fastapi import status\n",
                         "round_robin/deliberation/decide.py": "import httpx\n",
                         "round_robin/decision/readiness.py": "import celery\nfrom round_robin.database import models\n"},
     ["round_robin.domain.frame: sqlalchemy", "round_robin.deliberation.board: fastapi, fastapi.status", "round_robin.deliberation.decide: httpx",
      "round_robin.decision.readiness: celery, round_robin.database, round_robin.database.models"]),
    ("domain-imports-neither-deliberation-nor-decision", {"round_robin/domain/frame.py": "from round_robin.decision import readiness\n",
                                                          "round_robin/domain/money.py": "import round_robin.deliberation\n"},
     ["round_robin.domain.frame: round_robin.decision, round_robin.decision.readiness", "round_robin.domain.money: round_robin.deliberation"]),
    ("decision-never-reaches-deliberation", {"round_robin/decision/readiness.py": "import round_robin.deliberation.board\n"},
     ["round_robin.decision.readiness: round_robin.deliberation, round_robin.deliberation.board"]),
    ("deliberation-does-not-import-ledger", {"round_robin/deliberation/decide.py": "from round_robin.ledger import holds\n"},
     ["round_robin.deliberation.decide: round_robin.ledger, round_robin.ledger.holds"]),
    ("ledger-does-not-import-deliberation", {"round_robin/ledger/holds.py": "import round_robin.deliberation.board\n"},
     ["round_robin.ledger.holds: round_robin.deliberation, round_robin.deliberation.board"]),
    ("gateway-does-not-import-decide", {"round_robin/gateway/executor.py": "from round_robin.deliberation.decide import decide\n"},
     ["round_robin.gateway.executor: round_robin.deliberation.decide, round_robin.deliberation.decide.decide"]),
    ("deliberation-does-not-import-providers", {"round_robin/deliberation/packets.py": "from round_robin.providers.base import ProviderRequest\n"},
     ["round_robin.deliberation.packets: round_robin.providers, round_robin.providers.base, round_robin.providers.base.ProviderRequest"]),
]


def test_every_import_rule_has_a_tree_written_to_break_it():
    assert [rule for rule, _, _ in BROKEN] == list(RULES)
    for rule, files, expected in BROKEN:
        packages, targets = RULES[rule]
        hits = [hit for line in expected for hit in line.partition(": ")[2].split(", ")]
        assert all(any(name.startswith(f"round_robin/{package}/") for name in files) for package in packages), rule
        assert all(any(_under(hit, target) for hit in hits) for target in targets), rule


@pytest.mark.parametrize("rule, files, expected", BROKEN, ids=[rule for rule, _, _ in BROKEN])
def test_each_import_rule_reports_a_tree_written_to_break_it(tmp_path, rule, files, expected):
    packages, targets = RULES[rule]
    assert reaches(write(tmp_path, files), packages, targets) == expected


def test_the_readiness_rules_catch_an_import_of_deliberation(tmp_path):
    root = write(tmp_path, {"round_robin/decision/readiness.py": "from round_robin.domain import frame\nfrom round_robin.orchestration import x\n",
                            "round_robin/domain/frame.py": "from round_robin.deliberation.board import Board\n",
                            "round_robin/deliberation/board.py": ""})
    assert direct(root, "round_robin.decision.readiness", READINESS_ALLOWED) == ["round_robin.orchestration", "round_robin.orchestration.x"]
    assert reaches(root, ("decision",), ("round_robin.deliberation",)) == [
        "round_robin.decision.readiness: round_robin.deliberation, round_robin.deliberation.board, round_robin.deliberation.board.Board"]


def test_the_complexity_count_is_at_least_as_strict_as_ruffs():
    source = textwrap.dedent("""
        def counted(a, b, c):          # 1
            if a and b or c:           # if 1, or 1, and 1
                pass
            elif a:                    # 1
                pass
            for x in a:                # 1
                while b:               # 1
                    break
            try:
                pass
            except ValueError:         # 1
                pass
            except KeyError:           # 1
                pass
            else:                      # 1
                pass
            y = [z for z in a if z if b]   # for 1, ifs 2
            w = a if b else c          # 1
            assert a                   # 1
            match a:
                case 1:                # 1
                    pass
            f = lambda: 0              # 1
            def inner():               # 1
                if a:                  # 1
                    pass
            return y, w, f, inner
    """)
    function = ast.parse(source).body[0]
    assert complexity(function) == 19
    assert complexity(function.body[-2]) == 2
    starred = ast.parse(textwrap.dedent("""
        def starred(a):                # 1
            try:
                pass
            except* ValueError:        # 1
                pass
            else:                      # 1
                pass
    """)).body[0]
    assert complexity(starred) == 3


def test_the_budget_checker_flags_long_complex_functions_and_long_files(tmp_path):
    branches = "\n".join(f"    if a == {index}:\n        return {index}" for index in range(15))
    long_body = "\n".join(f"    x{index} = {index}" for index in range(60))
    root = write(tmp_path, {"round_robin/deliberation/rules.py": f"def branchy(a):\n{branches}\n\n\ndef long():\n{long_body}\n",
                            "round_robin/deliberation/big.py": "\n" * 601})
    assert budgets(root, ("deliberation",)) == ["round_robin.deliberation.big: 601 lines", "round_robin.deliberation.rules.branchy: complexity 16, 31 lines",
                                                "round_robin.deliberation.rules.long: complexity 1, 61 lines"]


def test_the_council_budget_checker_flags_each_module_and_named_function_over_its_budget_or_missing(tmp_path):
    branches = "\n".join(f"    if a == {index}:\n        return {index}" for index in range(15))
    files = {f"round_robin/{relative}": "def fine():\n    return 1\n" for relative in (*COUNCIL_MODULES, *COUNCIL_FUNCTIONS)}
    files["round_robin/orchestration/council.py"] = council = f"def branchy(a):\n{branches}\n" + "\n" * 600
    files["round_robin/worker/tasks.py"] = f"def council_claim(a):\n{branches}\n\n\ndef council_receipt():\n    return 1\n\n\ndef unnamed(a):\n{branches}\n"
    files["round_robin/providers/http.py"] = f"class HTTPProvider:\n    def _body(self, a):\n{textwrap.indent(branches, '    ')}\n"
    root = write(tmp_path, files)
    found = council_budgets(root)
    assert len(council.splitlines()) > 600
    assert found[:2] == [f"orchestration/council.py: {len(council.splitlines())} lines", "orchestration/council.py:branchy: complexity 16, 31 lines"]
    assert "worker/tasks.py:council_claim: complexity 16, 31 lines" in found and "worker/tasks.py:_fail_council_opening: missing" in found
    assert "providers/http.py:HTTPProvider._body: complexity 16, 31 lines" in found and "providers/http.py:HTTPProvider._council_payload: missing" in found
    assert not [item for item in found if "unnamed" in item or "fine" in item or "council_receipt" in item]


@pytest.mark.parametrize("source, expected", [
    ("size = contribution_footprint(output)\n", ["round_robin.deliberation.packets:1: contribution_footprint"]),
    ("import base\nlimit = base.MAX_INITIAL_PACKET_BYTES\n", ["round_robin.deliberation.packets:2: MAX_INITIAL_PACKET_BYTES"]),
    ("from x import MAX_PACKET_BYTES as limit\n", ["round_robin.deliberation.packets:1: MAX_PACKET_BYTES"]),
    ("from x import size as MAX_CONTRIBUTION_FOOTPRINT\n", ["round_robin.deliberation.packets:1: MAX_CONTRIBUTION_FOOTPRINT"]),
    ("limit = getattr(base, 'MAX_INITIAL_PACKET_BYTES')\n", ["round_robin.deliberation.packets:1: MAX_INITIAL_PACKET_BYTES"]),
    ("footprint = 8000\n", []),
])
def test_the_footprint_scan_finds_each_form_of_use(tmp_path, source, expected):
    root = write(tmp_path, {"round_robin/deliberation/packets.py": source})
    assert footprint_uses(root, "deliberation") == expected


def test_the_scan_for_the_legacy_caps_reads_each_part_of_the_council_code_and_nothing_else_of_a_legacy_module(tmp_path):
    files = {f"round_robin/{relative}": "" for relative in (*COUNCIL_MODULES, *COUNCIL_FUNCTIONS)}
    files |= {"round_robin/domain/capacity.py": "from x import StoredEvidence\n", "round_robin/orchestration/council_store.py": "plan_input_evidence()\n",
              "round_robin/api/preflight.py": "def input_packet_error():\n    packet_ceilings()\n\n\ndef council_input_error():\n    return input_packet_error()\n"}
    assert cap_uses(write(tmp_path, files)) == ["round_robin.domain.capacity:1: StoredEvidence", "orchestration/council_store.py:1: plan_input_evidence",
                                                "api/preflight.py:council_input_error:6: input_packet_error"]
