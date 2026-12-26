#!/usr/bin/env python3
"""Zero-dependency structural and invariant validator for the reference kit."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import pathlib
import re
import sys
from typing import Any


_ISO_TZ_FIX_RE = re.compile(r"([+-]\d{2})(\d{2})$")
EVENT_TYPES = {
    "observation_recorded", "observer_failed", "no_action",
    "candidate_started", "candidate_built", "candidate_scored",
    "candidate_rejected", "candidate_failed", "verification_failed", "candidate_accepted",
    "evaluation_invalidated", "candidate_superseded", "approval_requested",
    "approval_granted", "promotion_started", "promotion_reconciled",
    "promotion_failed", "artifact_promoted", "deployment_observed",
    "outcome_evaluated", "incident_resolved", "regression_detected",
    "candidate_quarantined", "rollback_started", "rollback_completed",
    "loop_stalled", "loop_resumed", "budget_exhausted", "deadman_missed",
    "state_repaired", "human_decision_recorded", "autonomy_changed",
    "pack_intake_recorded",
}
CANDIDATE_EVENTS = {
    name for name in EVENT_TYPES
    if name.startswith("candidate_") or name in {
        "verification_failed", "evaluation_invalidated", "approval_requested",
        "approval_granted", "promotion_started", "promotion_reconciled",
        "promotion_failed", "artifact_promoted", "deployment_observed",
        "outcome_evaluated", "regression_detected", "rollback_started",
        "rollback_completed", "pack_intake_recorded",
    }
}
REQUIRED_HUMAN_ONLY = {
    "credential-change", "identity-change", "security-policy-change",
    "spending-limit-change", "irreversible-data-change", "policy-change",
}


class Findings:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return _is_int(value) or (isinstance(value, float) and math.isfinite(value))


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_json_equal(left[k], right[k]) for k in left)
    return left == right


def _type_matches(value: Any, expected: str) -> bool:
    return {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "null": value is None,
        "integer": _is_int(value),
        "number": _is_finite_number(value),
    }.get(expected, True)


def validate_schema_instance(
    value: Any, schema: dict[str, Any], path: str, findings: Findings, allow_placeholders: bool = False,
) -> None:
    """Validate the JSON-Schema subset used by this repository, without dependencies."""
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if not any(_type_matches(value, item) for item in types):
            findings.error(f"{path}: expected {' or '.join(types)}")
            return
    if not (isinstance(value, str) and allow_placeholders and has_placeholder(value)):
        if "const" in schema and not _json_equal(value, schema["const"]):
            findings.error(f"{path}: must equal {schema['const']!r}")
        if "enum" in schema and not any(_json_equal(value, item) for item in schema["enum"]):
            findings.error(f"{path}: invalid value {value!r}")
        if isinstance(value, str):
            if len(value) < int(schema.get("minLength", 0)):
                findings.error(f"{path}: string is too short")
            pattern = schema.get("pattern")
            if pattern and re.fullmatch(pattern, value) is None:
                findings.error(f"{path}: does not match required pattern")
            if schema.get("format") == "date-time" and not parse_datetime(value):
                findings.error(f"{path}: must be timezone-aware ISO-8601")
    if _is_finite_number(value) and "minimum" in schema and value < schema["minimum"]:
        findings.error(f"{path}: must be >= {schema['minimum']}")
    if isinstance(value, list):
        if len(value) < int(schema.get("minItems", 0)):
            findings.error(f"{path}: requires at least {schema['minItems']} item(s)")
        if schema.get("uniqueItems"):
            rendered = [json.dumps(item, sort_keys=True) for item in value]
            if len(rendered) != len(set(rendered)):
                findings.error(f"{path}: items must be unique")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                validate_schema_instance(item, item_schema, f"{path}[{index}]", findings, allow_placeholders)
    if isinstance(value, dict):
        if len(value) < int(schema.get("minProperties", 0)):
            findings.error(f"{path}: requires at least {schema['minProperties']} properties")
        for key in schema.get("required", []):
            if key not in value:
                findings.error(f"{path}: missing required field {key}")
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            child = f"{path}.{key}"
            if key in properties:
                validate_schema_instance(item, properties[key], child, findings, allow_placeholders)
            elif isinstance(additional, dict):
                validate_schema_instance(item, additional, child, findings, allow_placeholders)
            elif additional is False:
                findings.error(f"{path}: unknown field {key}")


def load_json(path: pathlib.Path, findings: Findings) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        findings.error(f"missing {path.name}")
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        findings.error(f"cannot read {path.name}: {exc}")
        return None
    if not isinstance(value, dict):
        findings.error(f"{path.name} must contain one JSON object")
        return None
    return value


def has_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return "replace-" in value or "declare-" in value or "__ECOSYSTEM_NAME__" in value
    if isinstance(value, dict):
        return any(has_placeholder(item) for item in value.values())
    if isinstance(value, list):
        return any(has_placeholder(item) for item in value)
    return False


def validate_manifest(data: dict[str, Any], findings: Findings, allow_placeholders: bool) -> None:
    """Cross-field and profile invariants beyond ecosystem.schema.json."""
    if data.get("name") == "__ECOSYSTEM_NAME__" and allow_placeholders:
        findings.warn("ecosystem.json still contains template name")

    roles = data.get("roles")
    identities: dict[str, str] = {}
    roots: dict[str, str] = {}
    if isinstance(roles, dict):
        for role, spec in roles.items():
            if not isinstance(spec, dict):
                continue
            if not isinstance(spec.get("capabilities"), list) or not spec["capabilities"]:
                findings.error(f"role {role} must declare capabilities")
            identity = spec.get("identity")
            if isinstance(identity, str) and identity.strip():
                if identity in identities:
                    findings.warn(f"roles {identities[identity]} and {role} share identity {identity}")
                else:
                    identities[identity] = role
            state_root = spec.get("state_root")
            if isinstance(state_root, str) and state_root.strip():
                if state_root in roots:
                    findings.error(f"roles {roots[state_root]} and {role} share state_root {state_root}")
                else:
                    roots[state_root] = role

    loops = data.get("loops")
    seen_loops: set[str] = set()
    profile = data.get("profile", "project")
    if isinstance(loops, list):
        for index, loop in enumerate(loops):
            prefix = f"loops[{index}]"
            if not isinstance(loop, dict):
                continue
            loop_id = loop.get("id")
            if isinstance(loop_id, str):
                if loop_id in seen_loops:
                    findings.error(f"duplicate loop id {loop_id}")
                seen_loops.add(loop_id)
            schedule = loop.get("schedule")
            max_conc = schedule.get("max_concurrency") if isinstance(schedule, dict) else None
            if not _is_int(max_conc) or max_conc < 1:
                findings.error(f"{prefix} must set max_concurrency >= 1")
            evaluator = loop.get("evaluator")
            if isinstance(evaluator, dict) and evaluator.get("attribution_required") is not True:
                findings.warn(f"{prefix} does not fail closed on incomplete attribution")
            sensors = loop.get("sensors")
            if isinstance(sensors, list):
                for sensor in sensors:
                    if isinstance(sensor, dict) and sensor.get("kind") == "agent":
                        findings.warn(f"{prefix} sensor {sensor.get('id', '?')} depends on an agent; prefer deterministic collection")
            driver = loop.get("driver")
            if isinstance(driver, dict) and isinstance(roles, dict):
                driver_role = driver.get("role")
                if not isinstance(driver_role, str) or driver_role not in roles:
                    findings.error(f"{prefix}.driver.role references unknown role {driver_role!r}")
            if "progress_budget_seconds" not in loop:
                msg = f"{prefix} declares no progress_budget_seconds; liveness alone cannot detect a stuck loop"
                findings.error(msg) if profile == "live" else findings.warn(msg)
            authority = loop.get("authority")
            if authority in ("publish", "stage", "promote") and not isinstance(loop.get("promotion"), dict):
                findings.error(f"{prefix} has {authority} authority without a promotion contract")

    state = data.get("state")
    if isinstance(state, dict) and not state.get("offsite_backup"):
        if profile == "live":
            findings.error("live profile requires an offsite backup declaration")
        elif profile == "project":
            findings.warn("project profile has no offsite backup declaration")
    health = data.get("health")
    if isinstance(health, dict) and not health.get("deadman"):
        if profile == "live":
            findings.error("live profile requires an external deadman")
        elif profile == "project":
            findings.warn("project profile has no external deadman")
    if has_placeholder(data):
        msg = "ecosystem.json contains unresolved replace/declare placeholders"
        findings.warn(msg) if allow_placeholders else findings.error(msg)


def validate_policy(data: dict[str, Any], findings: Findings, allow_placeholders: bool) -> None:
    """Invariants beyond policy.schema.json."""
    raw = data.get("human_only")
    human_only = {item for item in raw if isinstance(item, str)} if isinstance(raw, list) else set()
    missing = sorted(REQUIRED_HUMAN_ONLY - human_only)
    if missing:
        findings.error(f"policy.json human_only is missing: {', '.join(missing)}")
    if has_placeholder(data) and not allow_placeholders:
        findings.error("policy.json contains unresolved placeholders")


def parse_datetime(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else _ISO_TZ_FIX_RE.sub(r"\1:\2", value)
    try:
        return dt.datetime.fromisoformat(normalized).tzinfo is not None
    except ValueError:
        return False


def validate_events(
    path: pathlib.Path,
    manifest: dict[str, Any] | None,
    findings: Findings,
    allow_placeholders: bool,
    event_schema: dict[str, Any] | None = None,
) -> None:
    manifest_name = manifest.get("name") if manifest else None
    raw_loops = (manifest or {}).get("loops")
    loops = {
        item["id"]: item
        for item in (raw_loops if isinstance(raw_loops, list) else [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    raw_roles = (manifest or {}).get("roles")
    roles = set(raw_roles) if isinstance(raw_roles, dict) else set()
    try:
        with path.open(encoding="utf-8") as handle:
            lines = list(handle)
    except FileNotFoundError:
        findings.error("missing events.jsonl")
        return
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        findings.error(f"cannot read events.jsonl: {exc}")
        return

    seen_events: set[str] = set()
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            findings.error(f"events.jsonl:{line_number}: invalid JSON: {exc}")
            continue
        if event_schema is not None:
            validate_schema_instance(event, event_schema, f"events.jsonl:{line_number}", findings, allow_placeholders)
        if not isinstance(event, dict):
            continue
        event_id = event.get("event_id")
        if isinstance(event_id, str):
            if event_id in seen_events:
                findings.error(f"events.jsonl:{line_number}: duplicate event_id {event_id}")
            seen_events.add(event_id)
        event_type = event.get("type")
        loop_id = event.get("loop")
        if manifest and (not isinstance(loop_id, str) or loop_id not in loops):
            findings.error(f"events.jsonl:{line_number}: unknown loop {loop_id!r}")
        actor = event.get("actor")
        if manifest and isinstance(actor, dict):
            actor_role = actor.get("role")
            if not isinstance(actor_role, str) or actor_role not in roles:
                findings.error(f"events.jsonl:{line_number}: unknown actor role {actor_role!r}")
        ecosystem = event.get("ecosystem")
        if not (ecosystem == "__ECOSYSTEM_NAME__" and allow_placeholders) and manifest_name and ecosystem != manifest_name:
            findings.error(f"events.jsonl:{line_number}: ecosystem does not match manifest")
        candidate_id = event.get("candidate_id")
        if isinstance(event_type, str) and event_type in CANDIDATE_EVENTS and (
            not isinstance(candidate_id, str) or not candidate_id.strip()
        ):
            findings.error(f"events.jsonl:{line_number}: {event_type} requires candidate_id")
        result = event.get("result")
        if isinstance(result, dict) and event_type == "candidate_accepted":
            objective = result.get("objective")
            if result.get("correct") is not True:
                findings.error(f"events.jsonl:{line_number}: accepted candidate must be correct")
            mode = loops.get(loop_id, {}).get("mode") if isinstance(loop_id, str) else None
            if mode == "rank" and not _is_finite_number(objective):
                findings.error(f"events.jsonl:{line_number}: rank-mode accepted candidate needs finite objective")
            if mode == "discover" and objective is not None and not _is_finite_number(objective):
                findings.error(f"events.jsonl:{line_number}: discover objective must be finite or null")


def validate_schemas(repo_root: pathlib.Path, findings: Findings) -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = {}
    for path in sorted((repo_root / "schemas").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            findings.error(f"invalid schema {path.name}: {exc}")
            continue
        if not isinstance(data, dict) or data.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
            findings.error(f"schema {path.name} must use JSON Schema 2020-12")
            continue
        loaded[path.name] = data
    return loaded


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("target", type=pathlib.Path, help="ecosystem directory")
    parser.add_argument("--allow-placeholders", action="store_true", help="validate repository templates")
    args = parser.parse_args()
    target = args.target.resolve()
    findings = Findings()
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    schemas = validate_schemas(repo_root, findings)
    manifest = load_json(target / "ecosystem.json", findings)
    policy = load_json(target / "policy.json", findings)
    if manifest is not None:
        if "ecosystem.schema.json" in schemas:
            validate_schema_instance(manifest, schemas["ecosystem.schema.json"], "ecosystem.json", findings, args.allow_placeholders)
        validate_manifest(manifest, findings, args.allow_placeholders)
    if policy is not None:
        if "policy.schema.json" in schemas:
            validate_schema_instance(policy, schemas["policy.schema.json"], "policy.json", findings, args.allow_placeholders)
        validate_policy(policy, findings, args.allow_placeholders)
    state = manifest.get("state") if isinstance(manifest, dict) else None
    event_store = state.get("event_store") if isinstance(state, dict) else None
    event_path = target / (event_store if isinstance(event_store, str) and event_store else "events.jsonl")
    validate_events(event_path, manifest, findings, args.allow_placeholders, schemas.get("event.schema.json"))

    for message in findings.warnings:
        print(f"warning: {message}")
    for message in findings.errors:
        print(f"error: {message}", file=sys.stderr)
    if findings.errors:
        print(f"invalid: {len(findings.errors)} error(s), {len(findings.warnings)} warning(s)", file=sys.stderr)
        return 1
    print(f"valid: {target} ({len(findings.warnings)} warning(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
