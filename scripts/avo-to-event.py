#!/usr/bin/env python3
"""Convert terminal AVO ledger entries into idempotent ecosystem events."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import pathlib
import re
import stat
import sys
import tempfile

_ISO_TZ_FIX_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_ASCII_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")


class BridgeError(Exception):
    pass


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    target = path.resolve() if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        mode = stat.S_IMODE(target.stat().st_mode)
    else:
        umask = os.umask(0)
        os.umask(umask)
        mode = 0o666 & ~umask
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _safe_run_dir(run_root: pathlib.Path, run_root_real: pathlib.Path, raw_run_dir: object) -> pathlib.Path | None:
    if raw_run_dir is None or raw_run_dir == "":
        return None
    if not isinstance(raw_run_dir, str) or "\x00" in raw_run_dir or "\\" in raw_run_dir:
        raise BridgeError(f"invalid run_dir: {raw_run_dir!r}")
    rel = pathlib.PurePosixPath(raw_run_dir)
    if rel.is_absolute() or ".." in rel.parts:
        raise BridgeError(f"run_dir escapes ledger root: {raw_run_dir!r}")
    current = run_root
    for part in rel.parts:
        if part == ".":
            continue
        current = current / part
        if current.is_symlink():
            raise BridgeError(f"refusing symlink in run_dir: {raw_run_dir!r}")
    if current.exists() and not current.resolve().is_relative_to(run_root_real):
        raise BridgeError(f"run_dir escapes ledger root: {raw_run_dir!r}")
    return current


def digest(path: pathlib.Path, run_root_real: pathlib.Path) -> str | None:
    if path.is_symlink():
        raise BridgeError(f"refusing symlink evidence: {path.name}")
    if not path.is_file():
        return None
    if not path.resolve().is_relative_to(run_root_real):
        raise BridgeError(f"evidence escapes ledger root: {path.name}")
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _is_finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return True
    return math.isfinite(value)


def _validate_iso_timestamp(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BridgeError(f"{label}: ts must be a timezone-aware ISO-8601 string")
    text = value.strip()
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else _ISO_TZ_FIX_RE.sub(r"\1:\2", text)
    try:
        parsed = dt.datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            raise ValueError("missing timezone")
        parsed.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise BridgeError(f"{label}: invalid ts {value!r}: {exc}") from exc
    return text


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def main() -> int:
    _configure_utf8_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", type=pathlib.Path, required=True)
    ap.add_argument("--ecosystem", type=pathlib.Path, required=True, help="ecosystem.json")
    ap.add_argument("--loop", required=True)
    ap.add_argument("--evaluator-revision", required=True)
    ap.add_argument("--output", type=pathlib.Path)
    a = ap.parse_args()
    try:
        manifest = json.loads(a.ecosystem.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise BridgeError("ecosystem manifest must be a JSON object")
        eco_name = manifest.get("name")
        if not isinstance(eco_name, str) or not eco_name:
            raise BridgeError("ecosystem manifest missing name")
        loops_raw = manifest.get("loops", [])
        if not isinstance(loops_raw, list):
            raise BridgeError("ecosystem manifest loops must be a list")
        loop = next(
            (x for x in loops_raw if isinstance(x, dict) and x.get("id") == a.loop),
            None,
        )
        if not loop:
            raise BridgeError(f"unknown loop: {a.loop}")
        driver = loop.get("driver")
        if not isinstance(driver, dict) or not isinstance(driver.get("role"), str) or not driver["role"]:
            raise BridgeError(f"loop {a.loop} is missing driver.role")
        run_root = a.ledger.parent
        run_root_real = run_root.resolve()
        events = []
        mapping = {
            "accept": "candidate_accepted",
            "reject": "candidate_rejected",
            "error": "candidate_failed",
        }
        for line_number, raw in enumerate(_ASCII_LINE_SPLIT_RE.split(a.ledger.read_text(encoding="utf-8")), 1):
            if not raw.strip():
                continue
            label = f"{a.ledger.name}:{line_number}"
            try:
                item = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise BridgeError(f"{label}: invalid JSON: {exc}") from exc
            if not isinstance(item, dict):
                raise BridgeError(f"{label}: ledger row must be a JSON object")
            action = item.get("action")
            if not isinstance(action, str) or action not in mapping:
                continue
            raw_tick = item.get("tick", 0)
            if isinstance(raw_tick, bool) or not isinstance(raw_tick, int):
                raise BridgeError(f"{label}: tick must be an integer")
            if raw_tick <= 0:
                continue
            tick = raw_tick
            raw_diff = item.get("diff_hash")
            if raw_diff is None or raw_diff == "":
                diff = "none"
            elif isinstance(raw_diff, str) and raw_diff.strip() and not any(c in raw_diff for c in "\n\r\x00"):
                diff = raw_diff.strip()
            else:
                raise BridgeError(f"{label}: diff_hash must be a single-line string")
            raw_ts = item.get("ts")
            occurred_at = now() if raw_ts is None or raw_ts == "" else _validate_iso_timestamp(raw_ts, label)
            objective = item.get("objective")
            if objective is not None and not _is_finite_number(objective):
                raise BridgeError(f"{label}: objective must be a finite number or null")
            correct = item.get("correct")
            if correct is not None and not isinstance(correct, bool):
                raise BridgeError(f"{label}: correct must be a boolean or null")
            for opt_field in ("agent_model", "parent", "commit"):
                opt_val = item.get(opt_field)
                if opt_val is not None and not isinstance(opt_val, str):
                    raise BridgeError(f"{label}: {opt_field} must be a string or null")
            candidate = f"avo:{a.loop}:{tick}:{diff}"
            run_dir = _safe_run_dir(run_root, run_root_real, item.get("run_dir"))
            evidence = []
            if run_dir is not None:
                for rel in ("score.json", "verify.json", "diff.patch"):
                    target_file = run_dir / rel
                    d = digest(target_file, run_root_real)
                    if d:
                        evidence.append({
                            "uri": target_file.relative_to(run_root).as_posix(),
                            "digest": d,
                            "observed_at": None,
                        })
            metrics = item.get("metrics")
            if metrics is None:
                metrics = {}
            elif not isinstance(metrics, dict):
                raise BridgeError(f"{label}: metrics must be an object")
            accepted = item.get("commit") if action == "accept" else None
            status = "ok" if action == "accept" else ("failed" if action == "error" else "rejected")
            raw_note = item.get("note")
            reason = raw_note.strip() if isinstance(raw_note, str) and raw_note.strip() else (str(raw_note) if raw_note not in (None, "") else action)
            event = {
                "schema_version": 1,
                "event_id": f"avo-{a.loop}-{tick}-{diff}",
                "type": mapping[action],
                "occurred_at": occurred_at,
                "ecosystem": eco_name,
                "loop": a.loop,
                "candidate_id": candidate,
                "idempotency_key": f"avo:{a.loop}:{tick}:{diff}:{action}",
                "actor": {
                    "role": driver["role"],
                    "implementation": "avo-lite",
                    "model": item.get("agent_model") or None,
                    "provider": None,
                },
                "lineage": {
                    "base_revision": item.get("parent"),
                    "candidate_revision": candidate,
                    "accepted_revision": accepted,
                    "promoted_revision": None,
                    "deployed_revision": None,
                    "evaluator_revision": a.evaluator_revision,
                    "artifact_digest": None,
                },
                "evidence": evidence,
                "result": {
                    "status": status,
                    "reason": reason,
                    "correct": correct,
                    "objective": objective,
                    "metrics": metrics,
                },
                "authority": {"level": loop.get("authority", "propose"), "decision": "allowed", "approver": None},
                "extensions": {"avo": {"tick": tick, "action": action, "diff_hash": diff, "verify": item.get("verify")}},
            }
            events.append(event)
        text = "".join(json.dumps(e, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n" for e in events)
        if a.output:
            _atomic_write_text(a.output, text)
        else:
            sys.stdout.write(text)
    except (BridgeError, OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
