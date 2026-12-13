"""Compare measured scenario metrics with baseline.json, and guard the frozen calibration and wire prompts.

The baseline records today's outcomes, good and bad. --check fails when a gated
metric leaves its band in either direction: a regression is a failure, and an
improvement means the change moved a meeting outcome, so the change must
re-record baseline.json (``--record``) and its reviewer checks the direction.
Without that ratchet a later regression back towards today's level would pass.

Two things are frozen, and only a reviewed recalibration entry may move them:
the calibration (``persona_calibration_sha256`` over the fake advisers' files
and the simulated world) and the wire prompts (``wire_prompts``: the exact
instruction text the production adapters send for each provider, stage and
attempt kind, which the fake advisers were calibrated against). Any edit of a
prompt, in any words, therefore fails the gate even where the fake advisers
cannot tell what the new words mean.

``calibration_problem`` is what --check requires: the stored prompts are the
frozen ones. ``record_problem`` is what --record requires before it runs a
meeting: the adapters already send the frozen prompts, which it then stores
(``store_record``), so a reviewed prompt recalibration can be completed.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from .metrics import DECISION, EXACT, GATED, gated

PACKAGE = Path(__file__).resolve().parent
BASELINE = PACKAGE / "baseline.json"
#: The files whose content is the calibration: personas, briefs and their answer key, fault overlays, fake-model behaviour and the simulated world.
CALIBRATION_FILES = ("briefs.py", "model.py", "personas.py", "scenarios.py", "simulation.py")
PROFILES = (20, 100, 200, 500)
RECALIBRATION_FIELDS = ("date", "reason", "persona_calibration_sha256", "wire_prompts_sha256", "before", "after")
RECALIBRATION_HELP = "(backend/tests/tier0/README.md, 'Recalibration')"


def calibration_digest(package: Path = PACKAGE) -> str:
    digest = hashlib.sha256()
    for name in CALIBRATION_FILES:
        digest.update(name.encode() + b"\0" + (package / name).read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def wire_digest(sent: dict) -> str:
    """The digest of a wire-prompt map (provider -> stage -> first|repair -> text digest); harness.wire_digest computes the same."""
    return hashlib.sha256(json.dumps(sent, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def load_baseline(path: Path = BASELINE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def tolerance(metric: str, recorded, samples: int, rules: dict) -> float:
    if metric in EXACT:
        return 0.0
    if metric in DECISION:
        return max(float(rules["decision_rate_points"]), 100.0 * float(rules["minimum_meetings"]) / samples)
    if metric.endswith("_pct"):
        return max(float(rules["rate_points"]), 100.0 * float(rules["minimum_meetings"]) / samples)
    return max(float(rules["mean_absolute"]), float(rules["mean_relative"]) * abs(float(recorded or 0)))


def compare(measured: dict, baseline: dict, samples: int) -> list[dict]:
    """Return every gated deviation between measured scenario metrics and the recorded profile."""
    profile = baseline["profiles"].get(str(samples))
    if profile is None:
        raise KeyError(samples)
    deviations = []
    for scenario, metrics in measured.items():
        recorded = profile.get(scenario)
        if recorded is None:
            deviations.append({"scenario": scenario, "metric": "*", "recorded": None, "measured": None, "tolerance": None, "verdict": "unrecorded scenario"})
            continue
        for metric, better in GATED.items():
            old, new = recorded.get(metric), metrics.get(metric)
            if old is None or new is None:
                if old != new:
                    deviations.append({"scenario": scenario, "metric": metric, "recorded": old, "measured": new, "tolerance": None, "verdict": "changed"})
                continue
            band = tolerance(metric, old, samples, baseline["tolerance"])
            delta = float(new) - float(old)
            if abs(delta) <= band + 1e-9:
                continue
            if better == "neutral":
                verdict = "changed"
            else:
                verdict = "improved" if (delta > 0) == (better == "higher") else "regressed"
            deviations.append({"scenario": scenario, "metric": metric, "recorded": old, "measured": new, "tolerance": round(band, 2), "verdict": verdict})
    return deviations


# ----------------------------------------------------------------------------- the frozen calibration and prompts
def _freezing_records(baseline: dict) -> list[dict]:
    """The calibration record followed by every recalibration entry, oldest first; the last one freezes the current digests."""
    entries = baseline.get("recalibrations") or []
    return [baseline.get("calibration") or {}] + [entry if isinstance(entry, dict) else {} for entry in entries]


def frozen(baseline: dict) -> dict:
    """The persona and wire-prompt digests that the calibration record, or its last reviewed recalibration, froze."""
    source = _freezing_records(baseline)[-1]
    return {"persona": source.get("persona_calibration_sha256"), "wire": source.get("wire_prompts_sha256")}


def frozen_source(baseline: dict) -> str:
    """Names the record that froze the current digests, for messages."""
    entries = baseline.get("recalibrations") or []
    if not entries:
        return "the calibration record"
    last = entries[-1] if isinstance(entries[-1], dict) else {}
    return f"recalibration entry {len(entries)} ({last.get('date') or 'undated'})"


def _entries_problem(baseline: dict) -> str | None:
    entries = baseline.get("recalibrations", [])
    if not isinstance(entries, list):
        return "baseline.json 'recalibrations' must be a list of entries " + RECALIBRATION_HELP + "."
    for position, entry in enumerate(entries, 1):
        missing = [name for name in RECALIBRATION_FIELDS if not isinstance(entry, dict) or not entry.get(name)]
        if missing:
            return (f"Recalibration entry {position} is incomplete (no {', '.join(missing)}): every entry needs "
                    f"{', '.join(RECALIBRATION_FIELDS)} {RECALIBRATION_HELP}.")
    return None


def _persona_problem(baseline: dict, package: Path) -> str | None:
    expected, source = frozen(baseline)["persona"], frozen_source(baseline)
    top = baseline.get("persona_calibration_sha256")
    if not expected or top != expected:
        return (f"The top-level persona_calibration_sha256 ({top}) is not the digest {source} freezes ({expected}). "
                f"A calibration change needs a reviewed recalibration entry, and the top-level digest is then set to that entry's {RECALIBRATION_HELP}.")
    actual = calibration_digest(package)
    if actual != expected:
        return (f"The calibration changed ({', '.join(CALIBRATION_FILES)}: personas, briefs, answer key, fault overlays, fake-model behaviour "
                f"or the simulated world; sha256 {actual}) but {source} freezes {expected}. Revert the change, or record a reviewed recalibration {RECALIBRATION_HELP}.")
    return None


def _wire_consistent(wire: dict) -> bool:
    """True when a wire-prompt record's map digest and every text digest match its own content."""
    sent, texts = wire.get("sent") or {}, wire.get("texts") or {}
    return bool(sent) and wire_digest(sent) == wire.get("sha256") and all(
        hashlib.sha256(texts.get(digest, "").encode("utf-8")).hexdigest() == digest
        for stages in sent.values() for kinds in stages.values() for digest in kinds.values())


def calibration_problem(baseline: dict, package: Path = PACKAGE) -> str | None:
    """What --check requires: complete entries, the calibration files and the stored wire prompts exactly as the calibration record (or its last recalibration) froze them.

    None when everything matches; otherwise a message that says what differs and what to do.
    """
    problem = _entries_problem(baseline) or _persona_problem(baseline, package)
    if problem:
        return problem
    records = _freezing_records(baseline)
    expected, source = frozen(baseline)["wire"], frozen_source(baseline)
    if not expected:
        return f"{source[0].upper() + source[1:]} freezes no wire_prompts_sha256 {RECALIBRATION_HELP}."
    stored = baseline.get("wire_prompts") or {}
    if stored.get("sha256") != expected:
        previous = records[-2].get("wire_prompts_sha256") if len(records) > 1 else None
        if previous and previous != expected and stored.get("sha256") == previous:
            return (f"{source[0].upper() + source[1:]} freezes new wire prompts (sha256 {expected}), but baseline.json still stores the previous ones ({previous}). "
                    f"Run --record to store the new prompt texts and re-record the profiles {RECALIBRATION_HELP}.")
        return (f"baseline.json stores wire prompts with sha256 {stored.get('sha256')}, but {source} freezes {expected}. "
                f"Restore baseline.json: only --record stores prompt texts, and only the prompts a reviewed recalibration froze {RECALIBRATION_HELP}.")
    if not _wire_consistent(stored):
        return "The stored wire_prompts do not match their own digests: baseline.json was edited by hand. Restore it; only --record stores prompt texts."
    return None


def record_problem(baseline: dict, measured: dict, package: Path = PACKAGE) -> str | None:
    """What --record requires before it runs a meeting: complete entries, agreeing persona digests, and adapters that send exactly the frozen prompts.

    The stored prompt texts are not compared: --record is about to replace them
    with ``measured``. So after a reviewed recalibration entry froze new prompts,
    this passes and --record completes the recalibration; without such an entry
    a prompt change is refused here, before any meeting runs.
    """
    problem = _entries_problem(baseline) or _persona_problem(baseline, package)
    if problem:
        return problem
    expected, source = frozen(baseline)["wire"], frozen_source(baseline)
    if not expected:
        return f"{source[0].upper() + source[1:]} freezes no wire_prompts_sha256 {RECALIBRATION_HELP}."
    if measured.get("sha256") == expected and _wire_consistent(measured):
        return None
    if expected == (baseline.get("wire_prompts") or {}).get("sha256"):
        return (f"The production adapters now send wire prompts with sha256 {measured.get('sha256')}, but {source} freezes {expected}, the prompts baseline.json stores. "
                f"A prompt change is recorded only after a reviewed recalibration entry freezes its digest; otherwise revert it {RECALIBRATION_HELP}.")
    return (f"{source[0].upper() + source[1:]} freezes wire prompts with sha256 {expected}, but the production adapters send {measured.get('sha256')}. "
            f"Correct the entry's wire_prompts_sha256, or finish the prompt change it describes {RECALIBRATION_HELP}.")


def record_run_problem(summary: dict, failed_chaos: list) -> str | None:
    """What --record refuses to store: a crashed or unsettled meeting is a defect to fix, never a baseline, and every chaos scenario must pass."""
    crashed = {name: metrics["crashed_or_unsettled"] for name, metrics in summary.items() if metrics.get("crashed_or_unsettled")}
    if crashed:
        return f"meetings crashed or never settled ({', '.join(f'{name}: {count}' for name, count in crashed.items())}); fix the crash, then record."
    if failed_chaos:
        return f"chaos scenarios failed ({', '.join(failed_chaos)}); every scenario in chaos.CHAOS must pass on the recorded code."
    return None


def store_record(baseline: dict, profiles: dict, wire: dict, *, recorded_on: str, code_under_test: str) -> dict:
    """Write what --record measured into ``baseline``: every profile (keyed by sample size), the wire prompts and the code they were measured on."""
    baseline["code_under_test"] = code_under_test
    baseline["wire_prompts"] = {"sha256": wire["sha256"], "sent": wire["sent"], "texts": dict(sorted(wire["texts"].items()))}
    baseline["profiles"] = {str(size): dict(profiles[size]) for size in sorted(profiles, key=int)}
    baseline["recorded_on"] = recorded_on
    return baseline


def recalibration_draft(baseline: dict, measured: dict, samples: int, *, persona_digest: str, wire: dict, date: str) -> dict:
    """A recalibration entry for the change --check just measured: the new digests, and the recorded and measured profiles at this sample size.

    Its reason is left empty, so the entry stays incomplete, and the gate keeps
    failing, until the change's author states why the calibration had to move.
    """
    recorded = baseline.get("profiles", {}).get(str(samples), {})
    return {"date": date, "reason": "", "persona_calibration_sha256": persona_digest, "wire_prompts_sha256": wire.get("sha256"), "samples": samples,
            "before": {name: recorded.get(name) for name in measured}, "after": {name: gated(metrics) for name, metrics in measured.items()}}


def _sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"(?<=[.;:!?])\s+", text) if part.strip()]


def prompt_changes(baseline: dict, measured: dict) -> list[str]:
    """Readable differences between the recorded wire prompts and the measured ones, one line per changed stage and attempt kind."""
    recorded = baseline.get("wire_prompts") or {}
    old_sent, new_sent = recorded.get("sent") or {}, measured.get("sent") or {}
    old_texts, new_texts = recorded.get("texts") or {}, measured.get("texts") or {}
    changed = {}
    for provider in sorted(set(old_sent) | set(new_sent)):
        for stage in sorted(set(old_sent.get(provider, {})) | set(new_sent.get(provider, {}))):
            for kind in ("first", "repair"):
                old = old_sent.get(provider, {}).get(stage, {}).get(kind)
                new = new_sent.get(provider, {}).get(stage, {}).get(kind)
                if old != new:
                    changed.setdefault((stage, kind, old, new), []).append(provider)
    lines = []
    for (stage, kind, old, new), providers in sorted(changed.items(), key=lambda item: item[0][:2]):
        before, after = _sentences(old_texts.get(old, "")), _sentences(new_texts.get(new, ""))
        removed = [sentence for sentence in before if sentence not in after][:3]
        added = [sentence for sentence in after if sentence not in before][:3]
        lines.append(f"{stage} ({'first attempt' if kind == 'first' else 'repair'}) for {', '.join(providers)}: "
                     f"removed {[sentence[:160] for sentence in removed]}; added {[sentence[:160] for sentence in added]}")
    return lines


def prompt_problem(baseline: dict, measured: dict) -> str | None:
    """None when the instruction text the adapters sent is exactly the text the fake advisers were calibrated against."""
    expected = frozen(baseline)["wire"]
    if measured.get("sha256") == expected and wire_digest(measured.get("sent") or {}) == expected:
        return None
    return (f"The instructions the production adapters send changed (wire-prompt sha256 {measured.get('sha256')}; baseline.json freezes {expected}). "
            "The fake advisers were calibrated against the recorded text, so any rewording, inversion or deletion fails the gate. "
            f"An intended prompt change needs a reviewed recalibration {RECALIBRATION_HELP}.")
