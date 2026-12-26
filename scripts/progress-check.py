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
FUTURE_SKEW_SECONDS = 300
_ISO_TZ_FIX_RE = re.compile(r"([+-]\d{2})(\d{2})$")


def parse_time(value: str) -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"invalid timestamp: {value!r}")
    text = value.strip()
    text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else _ISO_TZ_FIX_RE.sub(r"\1:\2", text)
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {value}")
    return parsed.astimezone(dt.timezone.utc)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("manifest", type=pathlib.Path, help="ecosystem.json")
    ap.add_argument("--events", type=pathlib.Path, help="events JSONL (default: manifest state.event_store)")
    ap.add_argument("--now", help="ISO-8601 reference time (default: current UTC)")
    ap.add_argument("--json", action="store_true", help="print one JSON object per loop")
    a = ap.parse_args()
    try:
        manifest = json.loads(a.manifest.read_text(encoding="utf-8"))
        events_path = a.events or (a.manifest.parent / manifest.get("state", {}).get("event_store", "events.jsonl"))
        raw_loops = manifest.get("loops", [])
        if not isinstance(raw_loops, list):
            raise ValueError("manifest loops must be a list")
        loops: list[tuple[str, int | None]] = []
        for loop in raw_loops:
            loop_id = loop["id"]
            if not isinstance(loop_id, str) or not loop_id.strip():
                raise ValueError("loop id must be a nonempty string")
            budget = loop.get("progress_budget_seconds")
            if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0):
                raise ValueError(f"{loop_id}: progress_budget_seconds must be a positive integer")
            loops.append((loop_id, budget))
        now = parse_time(a.now) if a.now is not None else dt.datetime.now(dt.timezone.utc)
        last: dict[str, dt.datetime] = {}
        with events_path.open(encoding="utf-8") as handle:
            for number, raw in enumerate(handle, 1):
                if not raw.strip():
                    continue
                try:
                    event = json.loads(raw)
                    if event.get("type") not in MEANINGFUL:
                        continue
                    if (event.get("result") or {}).get("status") in NOT_PROGRESS:
                        continue
                    at = parse_time(event["occurred_at"])
                    if (now - at).total_seconds() < -FUTURE_SKEW_SECONDS:
                        continue
                    loop_id = event["loop"]
                    if loop_id not in last or at > last[loop_id]:
                        last[loop_id] = at
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    raise ValueError(f"{events_path.name}:{number}: {exc}") from exc
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    stale = False
    for loop_id, budget in loops:
        seen = last.get(loop_id)
        raw_age = None if seen is None else max(0.0, (now - seen).total_seconds())
        age = None if raw_age is None else int(raw_age)
        if budget is None:
            status = "unbudgeted"
        else:
            status = "stale" if raw_age is None or raw_age > budget else "ok"
            stale = stale or status == "stale"
        if a.json:
            print(json.dumps({
                "loop": loop_id, "status": status, "age_seconds": age,
                "budget_seconds": budget, "last_progress": seen.isoformat() if seen else None,
            }))
        else:
            shown = "never" if age is None else f"{age}s ago"
            print(f"{status}: {loop_id} last progress {shown} (budget {budget if budget is not None else 'none'})")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
