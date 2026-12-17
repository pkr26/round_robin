"""Wall-clock limits around a test's child Python process that imports the application are hang guards.

backend/tests/hang_guard.py explains why a short limit fails a healthy child in the official gate. This
check reads every Python module under backend/tests, except the offline-boundary-* directories that
test_offline_boundary.py creates and removes while it runs and any file or directory that disappears
before the check reads it, one function at a time, without the functions defined inside it. A function
starts an application child when its first argument to a call of a method or module function named run,
Popen, check_output, check_call or call is a list or tuple, written in place, that begins
`sys.executable, "-m", <module>` or `sys.executable, "-c", <code>`, and either the module is under
round_robin, backend, pytest, celery, alembic or uvicorn, or is not written as a string, or the code,
read as a string, an f-string's literal parts or a name assigned one in the function or the module,
contains round_robin or alembic. In such a function every int or float written as `timeout=` in a call
named run, check_output, check_call, call, communicate or wait, and every number written right after
`alarm(`, after the first argument of `setitimer(`, after `timeout=` or after `dump_traceback_later(` in
the child's code, must be at least HANG_GUARD_SECONDS. A module-level function that starts an
application child and passes one of its own parameters as such a `timeout=` is a launch helper, such as
tier0/test_tier0.py's tier0(). A function that calls a launch helper of its own module by name starts an
application child too, and the int or float default of the helper's parameter, and every int or float
that such a call passes for that parameter by keyword, must also be at least HANG_GUARD_SECONDS. Nothing
else is checked: for example a child it cannot read, such as a script file; a limit held in a variable,
other than a launch helper's parameter, or given by position; a deadline that a test polls or compares
itself; and a launch helper defined in another module.
"""

import ast
import functools
import os
import re
from pathlib import Path

import pytest

from backend.tests.hang_guard import HANG_GUARD_SECONDS

TESTS = Path(__file__).resolve().parent
LAUNCHES = {"run", "Popen", "check_output", "check_call", "call"}
LIMITED = {"run", "check_output", "check_call", "call", "communicate", "wait"}
APPLICATION_MODULES = {"round_robin", "backend", "pytest", "celery", "alembic", "uvicorn"}
CHILD_LIMIT = re.compile(r"(?:\balarm\(|\bsetitimer\([^,()]+,|\btimeout\s*=|\bdump_traceback_later\()\s*([0-9][0-9_]*(?:\.[0-9_]*)?)")
NESTED = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
# test_offline_boundary.py's test_boundary_is_active_during_test_module_collection creates such a directory in
# backend/tests for one child pytest run and then removes it, so a parallel run can list one that is gone before it is read.
TRANSIENT = "offline-boundary-"


def _own_nodes(function):
    """The nodes of a function's own body, without the bodies of functions or classes defined in it."""
    pending = [node for node in function.body if not isinstance(node, NESTED)]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(child for child in ast.iter_child_nodes(node) if not isinstance(child, NESTED))


def _text(node, scopes):
    """A string the child receives: a literal, the literal parts of an f-string, or a name assigned one."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value for part in node.values if isinstance(part, ast.Constant))
    if isinstance(node, ast.Name):
        for scope in scopes:
            for statement in scope:
                if isinstance(statement, ast.Assign) and any(isinstance(target, ast.Name) and target.id == node.id for target in statement.targets):
                    found = _text(statement.value, scopes)
                    if found is not None:
                        return found
    return None


def _application_child(call, scopes):
    """The child's code ('' for a module) when the call starts a Python child that imports the application, else None."""
    if not (isinstance(call.func, ast.Attribute) and call.func.attr in LAUNCHES and call.args):
        return None
    argv = call.args[0]
    if not isinstance(argv, (ast.List, ast.Tuple)) or len(argv.elts) < 3:
        return None
    interpreter, flag, target = argv.elts[:3]
    if not (isinstance(interpreter, ast.Attribute) and interpreter.attr == "executable"
            and isinstance(interpreter.value, ast.Name) and interpreter.value.id == "sys"):
        return None
    if isinstance(flag, ast.Constant) and flag.value == "-m":
        module = target.value if isinstance(target, ast.Constant) and isinstance(target.value, str) else None
        return "" if module is None or module.split(".")[0] in APPLICATION_MODULES else None
    if isinstance(flag, ast.Constant) and flag.value == "-c":
        code = _text(target, scopes) or ""
        return code if "round_robin" in code or "alembic" in code else None
    return None


def _children(function, tree):
    """The function's own nodes, and the code ('' for a module) of each application child that they start."""
    nodes = list(_own_nodes(function))
    scopes = [[node for node in nodes if isinstance(node, ast.Assign)], tree.body]
    return nodes, [code for code in (_application_child(node, scopes) for node in nodes if isinstance(node, ast.Call)) if code is not None]


def _called(call):
    """The name a call uses: a method's or module function's attribute, or a bare name; else None."""
    return call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id if isinstance(call.func, ast.Name) else None


def _short(node):
    """An int or float written in place, not a bool, below HANG_GUARD_SECONDS."""
    return (isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool)
            and node.value < HANG_GUARD_SECONDS)


def _helpers(tree):
    """{launch helper: (its parameter passed as timeout=, that parameter's default or None)} for the module's own helpers."""
    helpers = {}
    for function in tree.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nodes, codes = _children(function, tree)
        if not codes:
            continue
        arguments = function.args
        positional = arguments.posonlyargs + arguments.args
        defaults = {argument.arg: default for argument, default in zip(positional[len(positional) - len(arguments.defaults):], arguments.defaults)}
        defaults.update({argument.arg: default for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults) if default is not None})
        parameters = {argument.arg for argument in positional + arguments.kwonlyargs}
        for node in nodes:
            if isinstance(node, ast.Call) and _called(node) in LIMITED:
                for keyword in node.keywords:
                    if keyword.arg == "timeout" and isinstance(keyword.value, ast.Name) and keyword.value.id in parameters:
                        helpers[function] = (keyword.value.id, defaults.get(keyword.value.id))
    return helpers


def _scan(tree, name):
    """(name::function, its limits below HANG_GUARD_SECONDS) for each function that starts an application child, directly or through
    a launch helper of the module."""
    helpers = _helpers(tree)
    by_name = {function.name: limit for function, limit in helpers.items()}
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nodes, codes = _children(function, tree)
        through = [node for node in nodes if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in by_name]
        if not codes and not through:
            continue
        found = []
        if function in helpers and _short(helpers[function][1]):
            parameter, default = helpers[function]
            found.append((function.lineno, f"{name}:{function.lineno} {function.name}'s default {parameter}={default.value}"))
        for call in through:
            parameter = by_name[call.func.id][0]
            for keyword in call.keywords:
                if keyword.arg == parameter and _short(keyword.value):
                    found.append((call.lineno, f"{name}:{call.lineno} {call.func.id}({parameter}={keyword.value.value})"))
        for code in codes:
            for match in CHILD_LIMIT.finditer(code):
                if float(match.group(1).replace("_", "")) < HANG_GUARD_SECONDS:
                    found.append((function.lineno, f"{name}:{function.lineno} {function.name}'s child code: {match.group(0)}"))
        for node in nodes:
            if isinstance(node, ast.Call) and _called(node) in LIMITED:
                for keyword in node.keywords:
                    if keyword.arg == "timeout" and _short(keyword.value):
                        found.append((node.lineno, f"{name}:{node.lineno} {_called(node)}(timeout={keyword.value.value})"))
        # A helper named like a LIMITED call (run, wait...) whose parameter is timeout reports a caller's limit twice: keep one.
        yield f"{name}::{function.name}", list(dict.fromkeys(problem for _, problem in sorted(found, key=lambda item: item[0])))


def short_limits(source: str, name: str = "<source>") -> list[str]:
    """Every limit below HANG_GUARD_SECONDS around a child that imports the application, as 'name:line what'."""
    return [problem for _, problems in _scan(ast.parse(source), name) for problem in problems]


def _vanished(error):
    """os.walk's error handler: a directory that disappeared is skipped, and any other error fails the scan."""
    if not isinstance(error, FileNotFoundError):
        raise error


def scan_directory(root: Path):
    """_scan of every Python module under root, except the TRANSIENT directories and a file or directory that disappears."""
    found = []
    for directory, subdirectories, files in os.walk(root, onerror=_vanished):
        subdirectories[:] = sorted(name for name in subdirectories if name != "__pycache__" and not name.startswith(TRANSIENT))
        for file in sorted(name for name in files if name.endswith(".py")):
            path = Path(directory, file)
            try:
                source = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            found.extend(_scan(ast.parse(source), str(path.relative_to(root))))
    return found


@functools.cache
def _suite():
    """scan_directory of backend/tests, read once for both checks below."""
    return scan_directory(TESTS)


def test_no_test_bounds_an_application_child_by_less_than_the_hang_guard():
    found = [problem for _, problems in _suite() for problem in problems]
    assert not found, "Use HANG_GUARD_SECONDS (backend/tests/hang_guard.py) for these limits:\n" + "\n".join(found)


def test_the_check_sees_the_children_it_is_meant_to_check():
    """Not vacuous: it finds the application children of tests known to start them, directly or through a launch helper."""
    starting = {function for function, _ in _suite()}
    assert {
        "test_pdf_font_recovery_mutation_regressions.py::test_registration_recovers_and_pdf_remains_readable",
        "test_operator_config_fifo_regressions.py::test_operator_config_fifo_fails_closed_without_blocking",
        "test_durability_marker_reader_regressions.py::test_fifo_marker_keeps_gate_closed_without_blocking",
        "test_offline_boundary.py::test_boundary_is_active_during_test_module_collection",
        "test_migration_logging.py::test_migration_keeps_existing_application_logger_enabled",
        "tier0/test_tier0.py::test_workers_exit_when_their_parent_is_killed",
        "tier0/test_tier0.py::test_record_refuses_prompts_no_record_froze_before_any_meeting_runs",
        "tier0/test_tier0.py::test_the_gate_and_the_record_refuse_the_real_model_flag",
    } <= starting


CHILD = "import signal\\nsignal.alarm(1)\\nfrom round_robin.reports import exports\\n"
TIER0 = "def tier0(*arguments, timeout=600):\n    return subprocess.run([sys.executable, '-m', 'backend.tests.tier0', *arguments], timeout=timeout)\n"


@pytest.mark.parametrize(("source", "expected"), [
    # A subprocess timeout around an application import: the defect behind the PDF font recovery flake.
    ("def test_x():\n    subprocess.run([sys.executable, '-c', 'from round_robin.reports import exports'], timeout=15)\n",
     ["<source>:2 run(timeout=15)"]),
    ("def test_x():\n    subprocess.run([sys.executable, '-c', 'from round_robin.reports import exports'], timeout=HANG_GUARD_SECONDS)\n", []),
    ("def test_x():\n    subprocess.run([sys.executable, '-c', 'from round_robin.reports import exports'], timeout=120)\n", []),
    # communicate() and wait() on a Popen, and a module run with -m.
    ("def test_x():\n    process = subprocess.Popen([sys.executable, '-m', 'pytest', '-q'])\n    process.communicate(timeout=5)\n    process.wait(timeout=2.5)\n",
     ["<source>:3 communicate(timeout=5)", "<source>:4 wait(timeout=2.5)"]),
    ("def test_x(module):\n    process = subprocess.Popen([sys.executable, '-m', module])\n    process.wait(timeout=8)\n", ["<source>:3 wait(timeout=8)"]),
    # Code held in a module-level name, with an alarm, a setitimer, a timeout= and a watchdog inside the child.
    (f"CODE = '{CHILD}'\ndef test_x():\n    subprocess.run([sys.executable, '-c', CODE], timeout=HANG_GUARD_SECONDS)\n",
     ["<source>:2 test_x's child code: alarm(1"]),
    ("def test_x():\n    code = 'import alembic, signal, threading\\nsignal.setitimer(signal.ITIMER_REAL, 1.5)\\nthreading.Barrier(2, timeout=5)\\n"
     "faulthandler.dump_traceback_later(30)'\n    subprocess.check_output([sys.executable, '-c', code])\n",
     ["<source>:1 test_x's child code: setitimer(signal.ITIMER_REAL, 1.5", "<source>:1 test_x's child code: timeout=5",
      "<source>:1 test_x's child code: dump_traceback_later(30"]),
    # Not checked: a standard-library child, a script file and a launch in a nested function.
    ("def test_x():\n    subprocess.run([sys.executable, '-c', 'import time'], timeout=1)\n", []),
    ("def test_x(script):\n    subprocess.run([sys.executable, str(script)], timeout=1)\n", []),
    ("def test_x():\n    def start():\n        return subprocess.Popen([sys.executable, '-m', 'celery'])\n    start().wait(timeout=3)\n", []),
    # A launch helper's timeout parameter: what a function of the same module passes for it by keyword, and its default.
    (TIER0 + "def test_x():\n    tier0('--record', timeout=90)\n    tier0('--check')\n    tier0('--check', timeout=HANG_GUARD_SECONDS)\n",
     ["<source>:4 tier0(timeout=90)"]),
    (TIER0.replace("600", "90"), ["<source>:1 tier0's default timeout=90"]),
    ("def start(limit=30):\n    return subprocess.run([sys.executable, '-c', 'import round_robin'], timeout=limit)\n",
     ["<source>:1 start's default limit=30"]),
    # Not a launch helper: a function around a standard-library child. Not read: a limit given to a helper by position.
    ("def start(limit=30):\n    return subprocess.run([sys.executable, '-c', 'import json'], timeout=limit)\ndef test_x():\n    start(limit=1)\n", []),
    ("def start(limit=HANG_GUARD_SECONDS):\n    return subprocess.run([sys.executable, '-c', 'import round_robin'], timeout=limit)\n"
     "def test_x():\n    start(1)\n", []),
])
def test_the_check_finds_short_limits_in_each_form(source, expected):
    assert short_limits(source) == expected


SHORT = "import subprocess, sys\ndef test_x():\n    subprocess.run([sys.executable, '-c', 'import round_robin'], timeout=1)\n"


def test_the_scan_skips_the_offline_boundary_directories_and_files_that_vanish(tmp_path):
    """A parallel run can scan while test_offline_boundary.py creates and removes backend/tests/offline-boundary-*/."""
    (tmp_path / "offline-boundary-abc").mkdir()
    for name in ("test_kept.py", "offline-boundary-abc/test_import_network.py"):
        (tmp_path / name).write_text(SHORT, encoding="utf-8")
    # A link to nothing reads like a file removed after the walk listed it.
    (tmp_path / "test_vanished.py").symlink_to(tmp_path / "removed.py")
    assert [problem for _, problems in scan_directory(tmp_path) for problem in problems] == ["test_kept.py:3 run(timeout=1)"]
    # A directory removed after the walk listed it is skipped too (os.walk hands _vanished its FileNotFoundError); any
    # other error still fails the scan.
    assert _vanished(FileNotFoundError("removed")) is None
    with pytest.raises(PermissionError):
        _vanished(PermissionError("denied"))
