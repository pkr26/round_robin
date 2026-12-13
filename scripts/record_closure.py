"""Record or check closure receipts for the findings register (docs/audits/2026-11-29/REGISTER.md, Closure receipts).

  python scripts/record_closure.py record <entry-id> [--probe CMD] [--probe-fails CMD] [--run CMD]
      Run a closed entry's strict test (and any audit probe or check given) on the staged inputs, and write
      docs/audits/2026-11-29/receipts/<entry-id>.json. Refuses rather than record anything it did not run.
  python scripts/record_closure.py check [--base REV] [--head REV]
      CI: every closure new in HEAD carries a receipt bound to HEAD's inputs, and every closed entry has one.

The logic lives in backend/tests/register/receipts.py, next to the register's pytest binding.
"""
from pathlib import Path
import sys

TESTS = Path(__file__).resolve().parents[1] / "backend" / "tests"
sys.path[:0] = [str(TESTS / "register"), str(TESTS)]
from receipts import main  # noqa: E402

raise SystemExit(main())
