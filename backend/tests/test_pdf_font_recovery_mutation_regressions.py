"""PDF output recovers from partial font registration in a fresh process.

reportlab keeps one font registry per process, and this test process may already have registered the
fonts, so each case registers and renders in a fresh child process. The child times its own work and
reports it. Its wall-clock limits are only hang guards (backend/tests/hang_guard.py): its own watchdog
and, about 30 s later, the parent's timeout. The parent reads the PDF back, which keeps pypdf's import, slow
under the gate's coverage, out of the child.
"""

import json
import os
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader
from round_robin.reports import exports

from backend.tests.hang_guard import HANG_GUARD_SECONDS

CHILD = r'''
import time
started, cpu_started = time.perf_counter(), time.process_time()
import faulthandler
import sys
# A hang guard, not a speed limit: after HANG_GUARD_SECONDS, print every thread's stack and exit.
faulthandler.dump_traceback_later(float(sys.argv[4]), exit=True)
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
import reportlab
from round_robin.reports import exports
imported = time.perf_counter()

case = sys.argv[1]
assert Path(exports.__file__).resolve().parents[2] == Path(sys.argv[2])
directory = Path(reportlab.__file__).parent / "fonts"
register = exports.pdfmetrics.registerFont
if case in {"regular", "both"}:
    register(exports.TTFont("RRVera", str(directory / "Vera.ttf")))
if case in {"bold", "both"}:
    register(exports.TTFont("RRVeraBold", str(directory / "VeraBd.ttf")))

calls = []
failure = [case == "failure"]
def observe(font):
    calls.append(font.fontName)
    if font.fontName == "RRVeraBold" and failure[0]:
        failure[0] = False
        raise OSError("synthetic temporary registration error")
    return register(font)
exports.pdfmetrics.registerFont = observe
if case == "failure":
    try:
        exports._register_font()
    except OSError:
        pass
    else:
        raise AssertionError("first attempt should expose the registration error")
    assert "RRVera" in exports.pdfmetrics.getRegisteredFontNames()
    assert "RRVeraBold" not in exports.pdfmetrics.getRegisteredFontNames()

if case == "concurrent":
    barrier = threading.Barrier(8)
    def register_after_barrier():
        barrier.wait()
        exports._register_font()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(register_after_barrier) for _ in range(8)]
        for future in futures:
            future.result()
else:
    exports._register_font()
exports._register_font()
assert {"RRVera", "RRVeraBold"} <= set(exports.pdfmetrics.getRegisteredFontNames())
assert calls.count("RRVera") == (0 if case in {"regular", "both"} else 1)
assert calls.count("RRVeraBold") == (0 if case in {"bold", "both"} else 2 if case == "failure" else 1)
content = exports.report_pdf({"id": "report_test", "version": 1, "event_cutoff": 1}, title="Café example", sources=[])
Path(sys.argv[3]).write_bytes(content)
faulthandler.cancel_dump_traceback_later()
print(json.dumps({"import_seconds": round(imported - started, 3), "work_seconds": round(time.perf_counter() - imported, 3),
                  "cpu_seconds": round(time.process_time() - cpu_started, 3)}))
'''


def _text(output):
    return output.decode(errors="replace") if isinstance(output, bytes) else output or ""


@pytest.mark.parametrize("scenario", ["fresh", "regular", "bold", "both", "failure", "concurrent"])
def test_registration_recovers_and_pdf_remains_readable(scenario, tmp_path):
    source = Path(exports.__file__).resolve().parents[2]
    pythonpath = os.pathsep.join(filter(None, (str(source), os.environ.get("PYTHONPATH", ""))))
    pdf = tmp_path / "report.pdf"
    started = time.monotonic()
    try:
        # This limit only backs up the child's own watchdog, which ends a hung child about 30 s earlier and prints its stacks.
        completed = subprocess.run([sys.executable, "-c", CHILD, scenario, str(source), str(pdf), str(HANG_GUARD_SECONDS)],
                                   env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": pythonpath},
                                   capture_output=True, text=True, timeout=HANG_GUARD_SECONDS + 30, check=False)
    except subprocess.TimeoutExpired as hung:
        pytest.fail(f"the {scenario} child hung for {time.monotonic() - started:.0f} s\n{_text(hung.stdout)}{_text(hung.stderr)}")
    waited = time.monotonic() - started
    assert completed.returncode == 0, completed.stdout + completed.stderr
    timing = json.loads(completed.stdout.splitlines()[-1])
    print(f"{scenario}: the child imported in {timing['import_seconds']} s, worked {timing['work_seconds']} s and used "
          f"{timing['cpu_seconds']} s of CPU; the parent waited {waited:.2f} s")
    content = pdf.read_bytes()
    assert content.startswith(b"%PDF-")
    text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(content)).pages)
    assert "Café example" in text and "Recommendation" in text
