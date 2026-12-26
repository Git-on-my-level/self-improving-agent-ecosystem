#!/usr/bin/env python3
"""Convert terminal AVO ledger entries into idempotent ecosystem events."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import sys
import tempfile


class BridgeError(Exception):
    pass


def _atomic_write(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _safe_run_dir(run_root: pathlib.Path, run_root_real: pathlib.Path, raw: object) -> pathlib.Path | None:
    if not raw:
        return None
    if not isinstance(raw, str) or "\\" in raw:
        raise BridgeError(f"invalid run_dir: {raw!r}")
    rel = pathlib.PurePosixPath(raw)
    if rel.is_absolute() or ".." in rel.parts:
        raise BridgeError(f"run_dir escapes ledger root: {raw!r}")
    target = run_root / rel
    if target.is_symlink() or (target.exists() and not target.resolve().is_relative_to(run_root_real)):
        raise BridgeError(f"run_dir escapes ledger root: {raw!r}")
    return target


def digest(path: pathlib.Path, run_root_real: pathlib.Path) -> str | None:
    if path.is_symlink():
        raise BridgeError(f"refusing symlink evidence: {path.name}")
    if not path.is_file():
        return None
    if not path.resolve().is_relative_to(run_root_real):
        raise BridgeError(f"evidence escapes ledger root: {path.name}")
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", type=pathlib.Path, required=True)
    ap.add_argument("--ecosystem", type=pathlib.Path, required=True, help="ecosystem.json")
    ap.add_argument("--loop", required=True)
    ap.add_argument("--evaluator-revision", required=True)
    ap.add_argument("--output", type=pathlib.Path)
    a = ap.parse_args()
    try:
        manifest = json.loads(a.ecosystem.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not isinstance(manifest.get("name"), str) or not manifest["name"]:
            raise BridgeError("ecosystem manifest must be a JSON object with a name")
        loops_raw = manifest.get("loops", [])
        loop = next((x for x in loops_raw if isinstance(x, dict) and x.get("id") == a.loop), None) if isinstance(loops_raw, list) else None
        if not loop:
            raise BridgeError(f"unknown loop: {a.loop}")
        driver_role = (loop.get("driver") or {}).get("role") if isinstance(loop.get("driver"), dict) else None
        if not isinstance(driver_role, str) or not driver_role:
            raise BridgeError(f"loop {a.loop} is missing driver.role")

        run_root = a.ledger.parent
        run_root_real = run_root.resolve()
        mapping = {"accept": "candidate_accepted", "reject": "candidate_rejected", "error": "candidate_failed"}
        events = []
        with a.ledger.open(encoding="utf-8") as handle:
            for line_number, raw in enumerate(handle, 1):
                if not raw.strip():
                    continue
                item = json.loads(raw)
                if not isinstance(item, dict):
                    raise BridgeError(f"{a.ledger.name}:{line_number}: ledger row must be a JSON object")
                action = item.get("action")
                if not isinstance(action, str) or action not in mapping:
                    continue
                tick = item.get("tick", 0)
                if isinstance(tick, bool) or not isinstance(tick, int):
                    raise BridgeError(f"{a.ledger.name}:{line_number}: tick must be an integer")
                if tick <= 0:
                    continue
                raw_diff = item.get("diff_hash")
                if raw_diff not in (None, "") and not isinstance(raw_diff, str):
                    raise BridgeError(f"{a.ledger.name}:{line_number}: diff_hash must be a string")
                diff = (raw_diff or "").strip() or "none"
                metrics = item.get("metrics")
                if metrics is None:
                    metrics = {}
                elif not isinstance(metrics, dict):
                    raise BridgeError(f"{a.ledger.name}:{line_number}: metrics must be an object")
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
                raw_note = item.get("note")
                reason = raw_note.strip() if isinstance(raw_note, str) and raw_note.strip() else action
                events.append({
                    "schema_version": 1,
                    "event_id": f"avo-{a.loop}-{tick}-{diff}",
                    "type": mapping[action],
                    "occurred_at": item.get("ts") or now(),
                    "ecosystem": manifest["name"],
                    "loop": a.loop,
                    "candidate_id": candidate,
                    "idempotency_key": f"avo:{a.loop}:{tick}:{diff}:{action}",
                    "actor": {
                        "role": driver_role,
                        "implementation": "avo-lite",
                        "model": item.get("agent_model") or None,
                        "provider": None,
                    },
                    "lineage": {
                        "base_revision": item.get("parent"),
                        "candidate_revision": candidate,
                        "accepted_revision": item.get("commit") if action == "accept" else None,
                        "promoted_revision": None,
                        "deployed_revision": None,
                        "evaluator_revision": a.evaluator_revision,
                        "artifact_digest": None,
                    },
                    "evidence": evidence,
                    "result": {
                        "status": "ok" if action == "accept" else ("failed" if action == "error" else "rejected"),
                        "reason": reason,
                        "correct": item.get("correct"),
                        "objective": item.get("objective"),
                        "metrics": metrics,
                    },
                    "authority": {"level": loop.get("authority", "propose"), "decision": "allowed", "approver": None},
                    "extensions": {"avo": {"tick": tick, "action": action, "diff_hash": diff, "verify": item.get("verify")}},
                })
        text = "".join(json.dumps(e, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n" for e in events)
        if a.output:
            _atomic_write(a.output, text)
        else:
            sys.stdout.write(text)
    except (BridgeError, OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
