#!/usr/bin/env python3
"""Report loops whose last meaningful transition is older than their progress budget.

Exit status: 0 every budgeted loop is within budget, 1 at least one loop is
stale, 2 the manifest or event log could not be read. Run it outside the loop
it checks; a scheduler that fires is not evidence of progress.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re
import sys

# Transitions that represent real progress. Attempts, failures, and retries do not.
MEANINGFUL = {
    "candidate_accepted", "candidate_superseded", "artifact_promoted",
    "outcome_evaluated", "incident_resolved", "no_action",
}
NOT_PROGRESS = {"failed", "stale", "unobserved"}
_ISO_TZ_FIX_RE = re.compile(r"([+-]\d{2})(\d{2})$")


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def parse_time(value: str) -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid timestamp: {value!r}")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    else:
        text = _ISO_TZ_FIX_RE.sub(r"\1:\2", text)
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {value}")
    return parsed


def main() -> int:
    _configure_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("manifest", type=pathlib.Path, help="ecosystem.json")
    ap.add_argument("--events", type=pathlib.Path, help="events JSONL (default: manifest state.event_store)")
    ap.add_argument("--now", help="ISO-8601 reference time (default: current UTC)")
    ap.add_argument("--json", action="store_true", help="print one JSON object per loop")
    a = ap.parse_args()
    try:
        manifest = json.loads(a.manifest.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("manifest must be a JSON object")
        state = manifest.get("state", {})
        if not isinstance(state, dict):
            raise ValueError("manifest state must be an object")
        event_store = state.get("event_store", "events.jsonl")
        if a.events is None:
            if not isinstance(event_store, str) or not event_store.strip():
                raise ValueError("manifest state.event_store must be a nonempty string")
            events_path = a.manifest.parent / event_store
        else:
            events_path = a.events
        raw_loops = manifest.get("loops", [])
        if not isinstance(raw_loops, list):
            raise ValueError("manifest loops must be a list")
        loops: list[tuple[object, int | None]] = []
        for index, loop in enumerate(raw_loops):
            if not isinstance(loop, dict):
                raise ValueError(f"loops[{index}] must be an object")
            budget = loop.get("progress_budget_seconds")
            if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0):
                raise ValueError(f"loops[{index}].progress_budget_seconds must be a positive integer")
            loops.append((loop.get("id"), budget))
        now = parse_time(a.now) if a.now else dt.datetime.now(dt.timezone.utc)
        last: dict[str, dt.datetime] = {}
        for number, raw in enumerate(events_path.read_text(encoding="utf-8").splitlines(), 1):
            if not raw.strip():
                continue
            try:
                event = json.loads(raw)
                if not isinstance(event, dict):
                    raise ValueError("event must be a JSON object")
                if event.get("type") not in MEANINGFUL:
                    continue
                result = event.get("result")
                if result is not None and not isinstance(result, dict):
                    raise ValueError("result must be an object")
                if (result or {}).get("status") in NOT_PROGRESS:
                    continue
                at = parse_time(event["occurred_at"])
                loop_id = event.get("loop")
                if not isinstance(loop_id, str):
                    raise ValueError("loop must be a string")
                if loop_id not in last or at > last[loop_id]:
                    last[loop_id] = at
            except (ValueError, KeyError, TypeError) as exc:
                raise ValueError(f"{events_path.name}:{number}: {exc}") from exc
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    stale = False
    for loop_id, budget in loops:
        seen = last.get(loop_id) if isinstance(loop_id, str) else None
        age = None if seen is None else int((now - seen).total_seconds())
        if budget is None:
            status = "unbudgeted"
        else:
            status = "stale" if age is None or age > budget else "ok"
            stale = stale or status == "stale"
        if a.json:
            print(json.dumps({
                "loop": loop_id,
                "status": status,
                "age_seconds": age,
                "budget_seconds": budget,
                "last_progress": seen.isoformat() if seen else None,
            }))
        else:
            shown = "never" if age is None else f"{age}s ago"
            print(f"{status}: {loop_id} last progress {shown} (budget {budget if budget is not None else 'none'})")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
