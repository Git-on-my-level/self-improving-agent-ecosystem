#!/usr/bin/env python3
"""Publish loop ledgers to Agent Nexus as run receipts.

Reads this repo's event stream, an AVO-lite ledger, or lite ``LOOP_RECEIPT``
rows and prints one ``anx work receipt`` argv per run. A loop manifest becomes
``anx work cadence`` and, when asked, ``anx work goal``.

Dry-run is the default: each command is one JSON array on stdout and nothing
is executed. ``--apply`` runs those argv lists. Arguments are never joined
into a shell command.

See docs/anx.md for the mapping tables and idempotency rules.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import pathlib
import re
import subprocess
import sys
from typing import Any

SUMMARY_LIMIT = 280
METRIC_LIMIT = 16
RECEIPT_PREFIX = "LOOP_RECEIPT "
METRIC_REF_PREFIX = "metric:"
AMBIGUOUS_EFFECT_WARNING = (
    "warning: several effects have metric_after; pass --goal-effect to choose the goal metric"
)
OUTCOMES = ("acted", "measured", "no_op", "infra_error")
DECISIONS = ("kept", "reverted", "rejected")

EVENT_OUTCOMES: dict[str, tuple[str, str | None]] = {
    "observation_recorded": ("measured", None),
    "pack_intake_recorded": ("measured", None),
    "observer_failed": ("infra_error", None),
    "no_action": ("no_op", None),
    "candidate_rejected": ("measured", "rejected"),
    "candidate_failed": ("measured", "rejected"),
    "verification_failed": ("measured", "rejected"),
    "candidate_accepted": ("acted", "kept"),
    "evaluation_invalidated": ("measured", None),
    "candidate_superseded": ("no_op", None),
    "approval_granted": ("measured", None),
    "human_decision_recorded": ("measured", None),
    "autonomy_changed": ("measured", None),
    "promotion_reconciled": ("measured", None),
    "promotion_failed": ("infra_error", None),
    "artifact_promoted": ("acted", "kept"),
    "deployment_observed": ("measured", None),
    "outcome_evaluated": ("measured", None),
    "incident_resolved": ("acted", None),
    "regression_detected": ("measured", None),
    "candidate_quarantined": ("acted", None),
    "rollback_completed": ("acted", "reverted"),
    "loop_stalled": ("infra_error", None),
    "loop_resumed": ("no_op", None),
    "budget_exhausted": ("infra_error", None),
    "deadman_missed": ("infra_error", None),
    "state_repaired": ("acted", None),
}

INTERMEDIATE_EVENT_TYPES = frozenset({
    "candidate_started", "candidate_built", "candidate_scored",
    "approval_requested", "promotion_started", "rollback_started",
})

AVO_ACTIONS: dict[str, tuple[str, str | None]] = {
    "baseline": ("measured", None),
    "rebaseline": ("measured", None),
    "accept": ("acted", "kept"),
    "reject": ("measured", "rejected"),
    "error": ("measured", "rejected"),
}

INTERMEDIATE_AVO_ACTIONS = frozenset({"candidate", "verify", "budget"})
_AVO_PLACEHOLDER_DIFFS = frozenset({"", "none", "baseline", "rebaseline"})

_DURATION_RE = re.compile(r"^[1-9][0-9]*[smhd]$")
_ISO_TZ_FIX_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_TYPED_REF_RE = re.compile(r"^[a-z][a-z0-9_-]*:[A-Za-z0-9][A-Za-z0-9._~:/?#@!$&'()*+,;=%-]*$")
_ANX_METRIC_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,119}$")
_NAMED_CRON = {"@hourly": "1h", "@daily": "1d", "@midnight": "1d", "@weekly": "7d"}


class PublishError(Exception):
    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def parse_time(value: Any) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp to aware UTC. Naive values are UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = _ISO_TZ_FIX_RE.sub(r"\1:\2", value.strip())
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def has_zone(value: str) -> bool:
    text = value.strip()
    if text.endswith(("Z", "z")):
        return True
    parts = re.split(r"[Tt]", text, maxsplit=1)
    return len(parts) == 2 and re.search(r"[+-]\d{2}:?\d{2}$", parts[1]) is not None


def parse_since(value: str) -> dt.datetime:
    parsed = parse_time(value) if isinstance(value, str) and has_zone(value) else None
    if parsed is None:
        raise PublishError("--since must be RFC3339 with a timezone, for example 2026-01-01T00:00:00Z")
    return parsed


def format_rfc3339(value: Any) -> str | None:
    parsed = parse_time(value)
    if parsed is None:
        return None
    spec = "microseconds" if parsed.microsecond else "seconds"
    return parsed.isoformat(timespec=spec).replace("+00:00", "Z")


def is_finite_number(value: Any) -> bool:
    return not isinstance(value, bool) and (
        isinstance(value, int) or (isinstance(value, float) and math.isfinite(value))
    )


def format_number(value: Any) -> str:
    if not is_finite_number(value):
        raise PublishError(f"not a finite number: {value!r}")
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 2**53:
            return str(int(value))
        return format(value, ".12g")
    return str(value)


def valid_metric_name(name: Any) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and name == name.strip()
        and not any(c in name for c in "=\n\r\t")
    )


def summarize(*candidates: Any, fallback: str) -> str:
    text = next((" ".join(c.split()) for c in candidates if isinstance(c, str) and c.strip()), fallback)
    return text[:SUMMARY_LIMIT]


def keep_marker(text: str, marker: str) -> str:
    """Keep ``marker`` inside the summary limit, reserving room before truncation."""
    if marker in text:
        return text[:SUMMARY_LIMIT]
    suffix = f"; {marker}"
    room = SUMMARY_LIMIT - len(suffix)
    body = text[:room].rstrip() if room > 0 else ""
    return f"{body}{suffix}" if body else marker[:SUMMARY_LIMIT]


def metric_ref_name(ref: Any) -> str | None:
    if not isinstance(ref, str) or not ref.startswith(METRIC_REF_PREFIX):
        return None
    name = ref[len(METRIC_REF_PREFIX):]
    return name if _ANX_METRIC_NAME_RE.fullmatch(name) else None


def safe_ref(value: Any) -> str | None:
    """Keep https URLs and typed refs. Drop local paths and file URIs."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or any(char in text for char in "\n\r\t "):
        return None
    lower = text.lower()
    if lower.startswith(("https://", "http://")):
        return text
    if re.match(r"^[A-Za-z]:", text) or "\\" in text or "//" in text:
        return None
    if lower.startswith(("file:", "/", "~", "./", "../")):
        return None
    return text if _TYPED_REF_RE.fullmatch(text) else None


def bound_flag(name: str, value: str) -> str:
    """One argv token, so a value that looks like ``--timeout=...`` stays a value."""
    if "\n" in value or "\r" in value:
        raise PublishError(f"{name} must be a single line")
    return f"{name}={value}"


def positional_ref(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or any(char in value for char in "\n\r\t")
        or value.startswith("-")
    ):
        raise PublishError(f"{label} must be a single-line ref that does not start with '-'")
    return value


def numeric_metrics(raw: Any) -> dict[str, int | float]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PublishError("metrics must be an object")
    return {k: v for k, v in raw.items() if valid_metric_name(k) and is_finite_number(v)}


def bounded_metrics(
    metrics: dict[str, int | float] | None,
    goal_metric: str | None,
) -> list[tuple[str, int | float]]:
    """Goal metric first, then the rest by name. At most METRIC_LIMIT."""
    clean = {k: v for k, v in (metrics or {}).items() if valid_metric_name(k) and is_finite_number(v)}
    ordered = [(goal_metric, clean[goal_metric])] if goal_metric and goal_metric in clean else []
    ordered.extend((name, clean[name]) for name in sorted(clean) if name != goal_metric)
    return ordered[:METRIC_LIMIT]


def format_seconds(seconds: int) -> str:
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
        raise PublishError("progress_budget_seconds must be a positive integer or null")
    for unit_seconds, suffix in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds % unit_seconds == 0:
            return f"{seconds // unit_seconds}{suffix}"
    return f"{seconds}s"


def validate_duration(value: str, flag: str) -> str:
    if not isinstance(value, str) or not _DURATION_RE.fullmatch(value):
        raise PublishError(f"{flag} must be a positive integer followed by s, m, h, or d")
    return value


def _cron_step(field: str, limit: int) -> int | None:
    match = re.fullmatch(r"\*/([1-9][0-9]*)", field)
    if not match:
        return None
    number = int(match.group(1))
    return number if 1 <= number <= limit else None


def _cron_value(field: str, limit: int) -> bool:
    return bool(re.fullmatch(r"\d{1,2}", field)) and int(field) <= limit


def derive_every(cron: Any) -> str | None:
    """Derive a duration from a simple cron expression."""
    if not isinstance(cron, str):
        return None
    text = cron.split("#", 1)[0].strip()
    if not text:
        return None
    if text in _NAMED_CRON:
        return _NAMED_CRON[text]
    parts = text.split()
    if len(parts) != 5 or any("," in p or "-" in p or ("/" in p and not p.startswith("*/")) for p in parts):
        return None
    minute, hour, dom, month, dow = parts
    if month != "*" or dom != "*":
        return None
    if dow != "*":
        return "7d" if re.fullmatch(r"[0-7]", dow) and _cron_value(minute, 59) and _cron_value(hour, 23) else None
    if minute == "*" and hour == "*":
        return "1m"
    step = _cron_step(minute, 59)
    if step is not None and hour == "*":
        return f"{step}m"
    if _cron_value(minute, 59) and hour == "*":
        return "1h"
    hour_step = _cron_step(hour, 23)
    if hour_step is not None and _cron_value(minute, 59):
        return format_seconds(hour_step * 3600)
    if _cron_value(minute, 59) and _cron_value(hour, 23):
        return "1d"
    return None


def with_anx(anx: str, workspace: str | None, tail: list[str]) -> list[str]:
    if not isinstance(anx, str) or not anx.strip() or any(char in anx for char in "\n\r"):
        raise PublishError("--anx must be a single-line nonempty string")
    argv = [anx]
    if workspace:
        if workspace != workspace.strip() or any(char in workspace for char in "\n\r\t") or workspace.startswith("-"):
            raise PublishError("--workspace must be a single-line alias that does not start with '-'")
        argv.append(bound_flag("--workspace", workspace))
    argv.extend(tail)
    return argv


def receipt_tail(
    card: str,
    run_id: str,
    outcome: str,
    summary: str,
    *,
    metrics: dict[str, int | float] | None = None,
    goal_metric: str | None = None,
    candidate: str | None = None,
    decision: str | None = None,
    score_before: int | float | None = None,
    score_after: int | float | None = None,
    refs: list[str] | None = None,
    started_at: str | None = None,
) -> list[str]:
    if outcome not in OUTCOMES:
        raise PublishError(f"unknown outcome: {outcome}")
    if not run_id or any(char in run_id for char in "\n\r"):
        raise PublishError("run-id must be a single line")
    argv = [
        "work", "receipt", positional_ref(card, "card ref"),
        bound_flag("--run-id", run_id),
        bound_flag("--outcome", outcome),
        bound_flag("--summary", summary),
    ]
    for name, value in bounded_metrics(metrics, goal_metric):
        argv.append(bound_flag("--metric", f"{name}={format_number(value)}"))
    if decision is not None:
        if decision not in DECISIONS:
            raise PublishError(f"unknown decision: {decision}")
        if not candidate or any(char in candidate for char in "\n\r"):
            raise PublishError("experiment decision requires a single-line candidate")
        argv.extend((bound_flag("--candidate", candidate), bound_flag("--decision", decision)))
        if score_before is not None:
            argv.append(bound_flag("--score-before", format_number(score_before)))
        if score_after is not None:
            argv.append(bound_flag("--score-after", format_number(score_after)))
    for ref in refs or []:
        if ref.startswith("-"):
            raise PublishError("ref must not start with '-'")
        argv.append(bound_flag("--ref", ref))
    if started_at:
        argv.append(bound_flag("--started-at", started_at))
    return argv


def objective_of(event: dict[str, Any]) -> int | float | None:
    result = event.get("result")
    value = result.get("objective") if isinstance(result, dict) else None
    return value if is_finite_number(value) else None


def event_decision(event: dict[str, Any], mapped: str | None) -> str | None:
    if event.get("type") != "human_decision_recorded":
        return mapped
    result = event.get("result") if isinstance(event.get("result"), dict) else {}
    authority = event.get("authority") if isinstance(event.get("authority"), dict) else {}
    return "rejected" if result.get("status") == "rejected" or authority.get("decision") == "denied" else None


def sole_objective_carriers(events: list[dict[str, Any]]) -> set[str]:
    non_intermediate: set[str] = set()
    intermediate: set[str] = set()
    for event in events:
        candidate = event.get("candidate_id")
        if not isinstance(candidate, str) or not candidate or objective_of(event) is None:
            continue
        kind = event.get("type")
        if kind in INTERMEDIATE_EVENT_TYPES:
            intermediate.add(candidate)
        elif kind in EVENT_OUTCOMES:
            non_intermediate.add(candidate)
    return intermediate - non_intermediate


def event_command(
    event: dict[str, Any],
    *,
    card: str,
    goal_metric: str | None,
    sole_carriers: set[str],
    where: str,
) -> list[str] | None:
    kind = event.get("type")
    if not isinstance(kind, str):
        raise PublishError(f"{where}: event type is missing")
    if kind not in EVENT_OUTCOMES and kind not in INTERMEDIATE_EVENT_TYPES:
        raise PublishError(f"{where}: unknown event type {kind}")
    event_id = event.get("event_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise PublishError(f"{where}: event_id is missing")
    intermediate = kind in INTERMEDIATE_EVENT_TYPES
    candidate_id = event.get("candidate_id")
    objective = objective_of(event)
    if intermediate:
        if not (isinstance(candidate_id, str) and candidate_id in sole_carriers and objective is not None):
            return None
        outcome, decision = "measured", None
    else:
        outcome, decision = EVENT_OUTCOMES[kind]
        decision = event_decision(event, decision)
    result = event.get("result")
    if result is None:
        result = {}
    if not isinstance(result, dict):
        raise PublishError(f"{where}: result must be an object")
    metrics = numeric_metrics(result.get("metrics"))
    if goal_metric and objective is not None:
        metrics[goal_metric] = objective
    candidate = None
    if decision is not None:
        candidate = candidate_id.strip() if isinstance(candidate_id, str) and candidate_id.strip() else f"event:{event_id.strip()}"
    refs = list(dict.fromkeys(
        ref for item in (event.get("evidence") or [])
        if isinstance(item, dict) and (ref := safe_ref(item.get("uri")))
    )) if isinstance(event.get("evidence"), list) else []
    return receipt_tail(
        card,
        event_id.strip(),
        outcome,
        summarize(result.get("reason"), fallback=kind),
        metrics=metrics,
        goal_metric=goal_metric,
        candidate=candidate,
        decision=decision,
        score_after=objective if decision is not None else None,
        refs=refs,
        started_at=format_rfc3339(event.get("occurred_at")),
    )


def _first_str(row: dict[str, Any], *fields: str) -> str | None:
    for field in fields:
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _avo_field(row: dict[str, Any], field: str, pred: Any) -> Any:
    if pred(row.get(field)):
        return row[field]
    score = row.get("score")
    if isinstance(score, dict) and pred(score.get(field)):
        return score[field]
    return None


def avo_metric_map(row: dict[str, Any]) -> dict[str, int | float]:
    found: dict[str, int | float] = {}
    score = row.get("score")
    if isinstance(score, dict) and isinstance(score.get("metrics"), dict):
        found.update(numeric_metrics(score["metrics"]))
    if isinstance(row.get("metrics"), dict):
        found.update(numeric_metrics(row["metrics"]))
    return found


def avo_patch_hash(row: dict[str, Any]) -> str | None:
    diff = row.get("diff_hash")
    return diff.strip() if isinstance(diff, str) and diff.strip() not in _AVO_PLACEHOLDER_DIFFS else None


def avo_source_identity(row: dict[str, Any]) -> str:
    """Stable attempt id. Never the placeholder ``none``."""
    found = avo_patch_hash(row) or _first_str(row, "base", "commit")
    if found:
        return found
    canonical = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def avo_loop_name(row: dict[str, Any], fallback: str | None) -> str:
    return _first_str(row, "loop") or (fallback.strip() if isinstance(fallback, str) and fallback.strip() else "avo")


def avo_tick(row: dict[str, Any], where: str | None = None) -> str:
    tick = row.get("tick")
    if tick is None:
        return "na"
    if isinstance(tick, bool) or not isinstance(tick, (int, float)) or (isinstance(tick, float) and not tick.is_integer()):
        if where is not None:
            raise PublishError(f"{where}: tick must be an integer")
        return "na"
    return str(int(tick))


def avo_candidate_key(row: dict[str, Any], *, loop: str | None) -> str | None:
    scope = avo_loop_name(row, loop)
    diff = avo_patch_hash(row)
    if diff:
        return f"{scope}:{avo_tick(row)}:{diff}"
    if isinstance(row.get("event"), str) and not isinstance(row.get("action"), str) and "tick" in row:
        return f"{scope}:tick:{avo_tick(row)}"
    ref = _first_str(row, "base", "commit")
    return f"{scope}:commit:{ref}" if ref else None


def sole_avo_objective_carriers(rows: list[dict[str, Any]], *, loop: str | None) -> set[str]:
    non_intermediate: set[str] = set()
    intermediate: set[str] = set()
    for row in rows:
        key = avo_candidate_key(row, loop=loop)
        if key is None or _avo_field(row, "objective", is_finite_number) is None:
            continue
        action = _first_str(row, "action", "event")
        if action in INTERMEDIATE_AVO_ACTIONS:
            intermediate.add(key)
        elif action in AVO_ACTIONS:
            non_intermediate.add(key)
    return intermediate - non_intermediate


def avo_command(
    row: dict[str, Any],
    *,
    card: str,
    goal_metric: str | None,
    loop: str | None,
    where: str,
    sole_carriers: set[str],
) -> list[str] | None:
    action = _first_str(row, "action", "event")
    correct = _avo_field(row, "correct", lambda v: isinstance(v, bool))
    objective = _avo_field(row, "objective", is_finite_number)
    if action in INTERMEDIATE_AVO_ACTIONS:
        key = avo_candidate_key(row, loop=loop)
        if key is None or key not in sole_carriers or objective is None:
            return None
        outcome, decision = "measured", None
    elif action not in AVO_ACTIONS:
        raise PublishError(f"{where}: unknown AVO action {action!r}")
    else:
        outcome, decision = AVO_ACTIONS[action]
        if action == "accept" and correct is False:
            outcome, decision = "measured", "rejected"
    loop_name = avo_loop_name(row, loop)
    tick = avo_tick(row, where)
    identity = avo_source_identity(row)
    if any(char in identity for char in "\n\r") or any(char in loop_name for char in "\n\r"):
        raise PublishError(f"{where}: loop id and commit must be single-line")
    metrics = avo_metric_map(row)
    if goal_metric and objective is not None:
        metrics[goal_metric] = objective
    delta = _avo_field(row, "delta", is_finite_number)
    score_before = score_after = candidate = None
    if decision is not None:
        candidate = _first_str(row, "base", "commit") or avo_patch_hash(row) or identity
        if action == "accept" and objective is not None:
            score_after = objective
            if delta is not None:
                candidate_before: int | float = (
                    objective - delta if isinstance(objective, int) and isinstance(delta, int)
                    else float(objective) - float(delta)
                )
                if is_finite_number(candidate_before):
                    score_before = candidate_before
    summary = summarize(row.get("reason"), row.get("note"), fallback=f"{action} tick {tick}")
    if action == "accept" and correct is False:
        summary = keep_marker(summary, "not kept: correct is false")
    return receipt_tail(
        card,
        f"avo:{loop_name}:{tick}:{identity}:{action}",
        outcome,
        summary,
        metrics=metrics,
        goal_metric=goal_metric,
        candidate=candidate,
        decision=decision,
        score_before=score_before,
        score_after=score_after,
        started_at=format_rfc3339(row.get("ts") if row.get("ts") is not None else row.get("occurred_at")),
    )


def loop_command(
    row: dict[str, Any],
    *,
    card: str,
    goal_metric: str | None,
    goal_effect: str | None,
    where: str,
) -> tuple[list[str], bool]:
    loop_id, run, outcome = row.get("loop"), row.get("run"), row.get("outcome")
    if not isinstance(loop_id, str) or not loop_id.strip():
        raise PublishError(f"{where}: loop receipt needs a loop id")
    if not isinstance(run, str) or parse_time(run) is None:
        raise PublishError(f"{where}: loop receipt run is missing or not ISO-8601")
    if outcome not in OUTCOMES:
        raise PublishError(f"{where}: outcome must be one of {', '.join(OUTCOMES)}")
    effects = row.get("effects")
    if effects is None:
        effects = []
    if not isinstance(effects, list):
        raise PublishError(f"{where}: effects must be a list")
    metrics = numeric_metrics(row.get("metrics"))
    explicit_metrics = set(metrics)
    refs: list[str] = []
    finite_count = 0
    sole_after = matched_after = None
    for effect in effects:
        if not isinstance(effect, dict):
            raise PublishError(f"{where}: each effect must be an object")
        ref = effect.get("ref")
        after = effect.get("metric_after")
        finite = after if is_finite_number(after) else None
        if finite is not None:
            finite_count += 1
            sole_after = finite
        if isinstance(ref, str) and ref.startswith(METRIC_REF_PREFIX):
            name = metric_ref_name(ref)
            reserved_goal = goal_metric is not None and name == goal_metric and name not in explicit_metrics
            if name is not None and finite is not None and name not in metrics and not reserved_goal:
                metrics[name] = finite
        elif (kept := safe_ref(ref)):
            refs.append(kept)
        if goal_effect is not None and ref == goal_effect and finite is not None:
            matched_after = finite
    ambiguous = False
    if goal_metric and goal_metric not in explicit_metrics:
        if goal_effect is not None:
            if matched_after is not None:
                metrics[goal_metric] = matched_after
        elif finite_count == 1 and sole_after is not None:
            metrics[goal_metric] = sole_after
        elif finite_count > 1:
            ambiguous = True
    command = receipt_tail(
        card,
        f"{loop_id.strip()}:{run.strip()}",
        outcome,
        summarize(row.get("error"), row.get("note"), row.get("reason"), fallback=f"{outcome} {loop_id.strip()}"),
        metrics=metrics,
        goal_metric=goal_metric,
        refs=list(dict.fromkeys(refs)),
        started_at=format_rfc3339(run),
    )
    return command, ambiguous


def classify(obj: dict[str, Any], hint: str | None) -> str | None:
    if hint == "receipt":
        return "receipt"
    kind = obj.get("type")
    if isinstance(kind, str) and (
        kind in EVENT_OUTCOMES or kind in INTERMEDIATE_EVENT_TYPES or "event_id" in obj
    ) and ("event_id" in obj or "schema_version" in obj or "idempotency_key" in obj):
        return "event"
    if obj.get("outcome") in OUTCOMES and "run" in obj:
        return "receipt"
    if _first_str(obj, "action", "event") and any(
        key in obj
        for key in ("tick", "objective", "diff_hash", "delta", "commit", "base", "note", "reason", "score", "metrics", "correct", "verdict")
    ):
        return "avo"
    return None


def load_rows(path: pathlib.Path, *, strict: bool) -> list[tuple[int, str, dict[str, Any]]]:
    try:
        with path.open(encoding="utf-8") as handle:
            lines = list(handle)
    except (OSError, UnicodeDecodeError) as exc:
        raise PublishError(f"cannot read {path}: {exc}") from exc
    rows: list[tuple[int, str, dict[str, Any]]] = []
    for lineno, line in enumerate(lines, 1):
        raw = line.strip()
        if not raw:
            continue
        where = f"{path}:{lineno}"
        hint = "receipt" if raw.startswith(RECEIPT_PREFIX) else None
        payload = raw[len(RECEIPT_PREFIX):].strip() if hint else raw
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError as exc:
            if strict:
                raise PublishError(f"{where}: invalid JSON ({exc.msg})") from exc
            print(f"warning: {where}: skipping malformed JSON ({exc.msg})", file=sys.stderr)
            continue
        if not isinstance(obj, dict):
            if strict:
                raise PublishError(f"{where}: expected a JSON object")
            print(f"warning: {where}: skipping malformed JSON (expected an object)", file=sys.stderr)
            continue
        kind = classify(obj, hint)
        if kind is None and strict:
            raise PublishError(f"{where}: unrecognized row")
        rows.append((lineno, kind or "unrecognized", obj))
    return rows


def row_timestamp(kind: str, obj: dict[str, Any]) -> dt.datetime | None:
    if kind == "event":
        return parse_time(obj.get("occurred_at"))
    if kind == "avo":
        return parse_time(obj.get("ts") if obj.get("ts") is not None else obj.get("occurred_at"))
    if kind == "unrecognized":
        for key in ("ts", "occurred_at", "run"):
            if (parsed := parse_time(obj.get(key))) is not None:
                return parsed
        return None
    return parse_time(obj.get("run"))


def build_receipt_commands(
    paths: list[pathlib.Path],
    *,
    card: str,
    goal_metric: str | None,
    since: dt.datetime | None,
    loop: str | None,
    anx: str,
    workspace: str | None,
    strict: bool = False,
    goal_effect: str | None = None,
) -> list[list[str]]:
    if goal_metric is not None and not valid_metric_name(goal_metric):
        raise PublishError("--goal-metric must be a single-line name without '='")
    if goal_effect is not None:
        if goal_metric is None:
            raise PublishError("--goal-effect requires --goal-metric")
        if not isinstance(goal_effect, str) or not goal_effect or goal_effect != goal_effect.strip() or any(c in goal_effect for c in "\n\r"):
            raise PublishError("--goal-effect must be a single-line effect ref")
    loaded = [(path, lineno, kind, obj) for path in paths for lineno, kind, obj in load_rows(path, strict=strict)]
    sole = sole_objective_carriers([obj for _, _, kind, obj in loaded if kind == "event"])
    avo_sole = sole_avo_objective_carriers([obj for _, _, kind, obj in loaded if kind == "avo"], loop=loop)
    commands: list[list[str]] = []
    undated = 0
    avo_without_metric = ambiguous_goal = False
    for path, lineno, kind, obj in loaded:
        where = f"{path}:{lineno}"
        stamped = row_timestamp(kind, obj)
        visible = since is None or stamped is None or stamped >= since
        if kind == "unrecognized":
            if visible:
                print(f"warning: {where}: skipping unrecognized row", file=sys.stderr)
            continue
        ambiguous = False
        if kind == "event":
            event_type = obj.get("type")
            if isinstance(event_type, str) and event_type not in EVENT_OUTCOMES and event_type not in INTERMEDIATE_EVENT_TYPES:
                if strict:
                    raise PublishError(f"{where}: unknown event type {event_type}")
                if visible:
                    print(f"warning: {where}: skipping unknown event type {event_type}", file=sys.stderr)
                continue
            tail = event_command(obj, card=card, goal_metric=goal_metric, sole_carriers=sole, where=where)
        elif kind == "avo":
            action = _first_str(obj, "action", "event")
            if action not in AVO_ACTIONS and action not in INTERMEDIATE_AVO_ACTIONS:
                if strict:
                    raise PublishError(f"{where}: unknown AVO action {action!r}")
                if visible:
                    print(f"warning: {where}: skipping unknown AVO action {action!r}", file=sys.stderr)
                continue
            tail = avo_command(obj, card=card, goal_metric=goal_metric, loop=loop, where=where, sole_carriers=avo_sole)
        else:
            tail, ambiguous = loop_command(obj, card=card, goal_metric=goal_metric, goal_effect=goal_effect, where=where)
        if tail is None:
            continue
        if since is not None:
            if stamped is None:
                undated += 1
            elif stamped < since:
                continue
        if kind == "avo" and goal_metric is None:
            avo_without_metric = True
        if kind == "receipt" and ambiguous:
            ambiguous_goal = True
        commands.append(with_anx(anx, workspace, tail))
    if since is not None and undated:
        noun = "row" if undated == 1 else "rows"
        print(f"warning: {undated} {noun} had no timestamp and was included despite --since" if undated == 1
              else f"warning: {undated} {noun} had no timestamp and were included despite --since", file=sys.stderr)
    if avo_without_metric:
        print("warning: AVO rows omit the hill-climb metric unless --goal-metric is set", file=sys.stderr)
    if ambiguous_goal:
        print(AMBIGUOUS_EFFECT_WARNING, file=sys.stderr)
    return commands


def load_manifest(path: pathlib.Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise PublishError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise PublishError(f"{path}: invalid JSON ({exc.msg})") from exc
    if not isinstance(data, dict):
        raise PublishError(f"{path}: manifest must be a JSON object")
    if isinstance(data.get("schema_version"), bool) or data.get("schema_version") != 1:
        raise PublishError(f"{path}: schema_version must be 1")
    if not isinstance(data.get("stop_rule"), str) or not data["stop_rule"].strip():
        raise PublishError(f"{path}: stop_rule must be a nonempty string")
    if "progress_budget_seconds" not in data:
        raise PublishError(f"{path}: progress_budget_seconds is missing")
    return data


def canonical_flag_number(value: str, flag: str) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if re.fullmatch(r"[+-]?[0-9]+", text):
        return str(int(text, 10))
    try:
        number = float(text)
    except ValueError as exc:
        raise PublishError(f"{flag} must be a finite number") from exc
    if not math.isfinite(number):
        raise PublishError(f"{flag} must be a finite number")
    return format_number(number)


def build_manifest_commands(
    path: pathlib.Path,
    *,
    card: str,
    every: str | None,
    goal_metric: str | None,
    direction: str | None,
    target: str | None,
    baseline: str | None,
    unit: str | None,
    anx: str,
    workspace: str | None,
) -> list[list[str]]:
    if (goal_metric is None) != (direction is None):
        raise PublishError("pass both --goal-metric and --direction to publish an ANX goal, or neither")
    if goal_metric is None and (target is not None or baseline is not None or unit is not None):
        raise PublishError("--target, --baseline, and --unit require --goal-metric and --direction")
    if goal_metric is not None and not valid_metric_name(goal_metric):
        raise PublishError("--goal-metric must be a single-line name without '='")
    if direction is not None and direction not in ("up", "down"):
        raise PublishError("--direction must be up or down")
    if unit is not None and (not isinstance(unit, str) or not unit.strip() or any(c in unit for c in "\n\r")):
        raise PublishError("--unit must be a single-line string")
    manifest = load_manifest(path)
    chosen = validate_duration(every, "--every") if every else derive_every(manifest.get("cron"))
    if not chosen:
        raise PublishError("cron is not a simple schedule; pass --every with a duration such as 30m, 1h, or 1d")
    card = positional_ref(card, "card ref")
    tail = ["work", "cadence", card, bound_flag("--every", chosen)]
    budget = manifest.get("progress_budget_seconds")
    if budget is not None:
        tail.append(bound_flag("--budget", format_seconds(budget)))
    tail.append(bound_flag("--stop-rule", manifest["stop_rule"]))
    commands = [with_anx(anx, workspace, tail)]
    if goal_metric and direction:
        goal = ["work", "goal", card, bound_flag("--metric", goal_metric), bound_flag("--direction", direction)]
        if target is not None:
            goal.append(bound_flag("--target", canonical_flag_number(target, "--target")))
        if baseline is not None:
            goal.append(bound_flag("--baseline", canonical_flag_number(baseline, "--baseline")))
        if unit is not None:
            goal.append(bound_flag("--unit", unit.strip()))
        commands.append(with_anx(anx, workspace, goal))
    return commands


def emit(commands: list[list[str]], *, apply: bool) -> int:
    if not apply:
        for command in commands:
            sys.stdout.write(json.dumps(command, ensure_ascii=False) + "\n")
        return 0
    for command in commands:
        try:
            completed = subprocess.run(command, check=False)
        except FileNotFoundError:
            print(f"anx binary not found: {command[0]}", file=sys.stderr)
            return 1
        except OSError as exc:
            print(f"cannot execute {command[0]}: {exc}", file=sys.stderr)
            return 1
        if completed.returncode < 0:
            signum = -completed.returncode
            print(f"anx command terminated by signal {signum}", file=sys.stderr)
            return 128 + signum
        if completed.returncode != 0:
            return completed.returncode
    return 0


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--anx", default="anx", help="ANX binary (default: anx)")
    common.add_argument("--workspace", help="pass-through workspace alias")
    common.add_argument("--apply", action="store_true", help="execute the argv lists; default prints JSON and runs nothing")
    parser = argparse.ArgumentParser(description="Publish loop ledgers to Agent Nexus. Dry-run unless --apply.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    receipts = sub.add_parser("receipts", parents=[common], help="publish run receipts from a ledger")
    receipts.add_argument("--card", required=True, help="ANX card ref, for example card:example")
    receipts.add_argument("--input", action="append", required=True, type=pathlib.Path, help="JSONL ledger; repeatable")
    receipts.add_argument("--goal-metric", help="metric name for AVO objectives and the selected receipt effect")
    receipts.add_argument("--goal-effect", help="effect ref whose metric_after supplies --goal-metric; exact match")
    receipts.add_argument("--since", help="include rows at or after this RFC3339 timestamp")
    receipts.add_argument("--loop", help="loop id used in AVO run ids when a row omits one")
    receipts.add_argument("--strict", action="store_true", help="fail on unknown action, unknown event type, or malformed JSON")

    manifest = sub.add_parser("manifest", parents=[common], help="publish cadence and an optional goal")
    manifest.add_argument("--card", required=True, help="ANX card ref, for example card:example")
    manifest.add_argument("--manifest", required=True, type=pathlib.Path)
    manifest.add_argument("--every", help="duration override (30m, 1h, 1d) when cron is not simple")
    manifest.add_argument("--goal-metric", help="with --direction, publish anx work goal")
    manifest.add_argument("--direction", choices=("up", "down"))
    manifest.add_argument("--target")
    manifest.add_argument("--baseline")
    manifest.add_argument("--unit")
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    try:
        for flag_name, val in (("--card", args.card), ("--anx", args.anx)):
            if not val.strip() or any(c in val for c in "\n\r"):
                raise PublishError(f"{flag_name} must be a single-line nonempty string")
        if args.workspace is not None and (not args.workspace.strip() or any(c in args.workspace for c in "\n\r")):
            raise PublishError("--workspace must be a single-line nonempty string")
        if args.cmd == "receipts":
            commands = build_receipt_commands(
                list(args.input),
                card=args.card,
                goal_metric=args.goal_metric,
                goal_effect=args.goal_effect,
                since=parse_since(args.since) if args.since else None,
                loop=args.loop,
                anx=args.anx,
                workspace=args.workspace,
                strict=args.strict,
            )
        else:
            commands = build_manifest_commands(
                args.manifest,
                card=args.card,
                every=args.every,
                goal_metric=args.goal_metric,
                direction=args.direction,
                target=args.target,
                baseline=args.baseline,
                unit=args.unit,
                anx=args.anx,
                workspace=args.workspace,
            )
        return emit(commands, apply=args.apply)
    except PublishError as exc:
        print(str(exc), file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
