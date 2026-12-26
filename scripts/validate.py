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


NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
_ISO_TZ_FIX_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_ASCII_LINE_SPLIT_RE = re.compile(r"\r\n|\r|\n")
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


class Findings:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return True
    return math.isfinite(value)


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_json_equal(left[k], right[k]) for k in left)
    return left == right


def _type_matches(value: Any, expected: str) -> bool:
    if expected == "object": return isinstance(value, dict)
    if expected == "array": return isinstance(value, list)
    if expected == "string": return isinstance(value, str)
    if expected == "boolean": return isinstance(value, bool)
    if expected == "null": return value is None
    if expected == "integer": return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number": return _is_finite_number(value)
    return True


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
    if isinstance(value, str) and allow_placeholders and has_placeholder(value):
        # Template tokens are checked by --allow-placeholders warnings, not pattern/const/enum.
        pass
    else:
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
    if isinstance(value, (int, float)) and not isinstance(value, bool) and "minimum" in schema:
        if not _is_finite_number(value) or value < schema["minimum"]:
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
    if isinstance(data.get("schema_version"), bool) or data.get("schema_version") != 1:
        findings.error("ecosystem.json schema_version must be 1")
    name = data.get("name")
    if name == "__ECOSYSTEM_NAME__" and allow_placeholders:
        findings.warn("ecosystem.json still contains template name")
    elif not isinstance(name, str) or not NAME_RE.fullmatch(name):
        findings.error("ecosystem.json name must be lowercase kebab-case")

    roles = data.get("roles")
    if not isinstance(roles, dict) or len(roles) < 3:
        findings.error("ecosystem.json must declare at least three roles")
        roles = {}
    identities: dict[str, str] = {}
    roots: dict[str, str] = {}
    for role, spec in roles.items():
        if not isinstance(spec, dict):
            findings.error(f"role {role} must be an object")
            continue
        capabilities = spec.get("capabilities")
        if not isinstance(capabilities, list) or not capabilities:
            findings.error(f"role {role} must declare capabilities")
        identity = spec.get("identity")
        state_root = spec.get("state_root")
        if not isinstance(identity, str) or not identity.strip():
            findings.error(f"role {role} must declare identity")
        elif identity in identities:
            findings.warn(f"roles {identities[identity]} and {role} share identity {identity}")
        else:
            identities[identity] = role
        if not isinstance(state_root, str) or not state_root.strip():
            findings.error(f"role {role} must declare state_root")
        elif state_root in roots:
            findings.error(f"roles {roots[state_root]} and {role} share state_root {state_root}")
        else:
            roots[state_root] = role

    loops = data.get("loops")
    if not isinstance(loops, list) or not loops:
        findings.error("ecosystem.json must declare at least one loop")
        loops = []
    seen_loops: set[str] = set()
    for index, loop in enumerate(loops):
        prefix = f"loops[{index}]"
        if not isinstance(loop, dict):
            findings.error(f"{prefix} must be an object")
            continue
        loop_id = loop.get("id")
        if not isinstance(loop_id, str) or not NAME_RE.fullmatch(loop_id):
            findings.error(f"{prefix}.id must be lowercase kebab-case")
        elif loop_id in seen_loops:
            findings.error(f"duplicate loop id {loop_id}")
        else:
            seen_loops.add(loop_id)
        schedule = loop.get("schedule", {})
        max_concurrency = schedule.get("max_concurrency", 0) if isinstance(schedule, dict) else 0
        if (
            not isinstance(schedule, dict)
            or isinstance(max_concurrency, bool)
            or not isinstance(max_concurrency, int)
            or max_concurrency < 1
        ):
            findings.error(f"{prefix} must set max_concurrency >= 1")
        evaluator = loop.get("evaluator")
        if not isinstance(evaluator, dict):
            findings.error(f"{prefix} must declare evaluator")
        else:
            gates = evaluator.get("hard_gates")
            if not isinstance(gates, list) or not gates:
                findings.error(f"{prefix} evaluator needs at least one hard gate")
            if not evaluator.get("verifier"):
                findings.error(f"{prefix} evaluator must declare an adversarial verifier")
            min_samples = evaluator.get("minimum_samples", 0)
            if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
                findings.error(f"{prefix} evaluator minimum_samples must be >= 1")
            if evaluator.get("attribution_required") is not True:
                findings.warn(f"{prefix} does not fail closed on incomplete attribution")
        sensors = loop.get("sensors", [])
        if isinstance(sensors, list):
            for sensor in sensors:
                if isinstance(sensor, dict) and sensor.get("kind") == "agent":
                    findings.warn(f"{prefix} sensor {sensor.get('id', '?')} depends on an agent; prefer deterministic collection")
        driver = loop.get("driver")
        if isinstance(driver, dict) and roles:
            driver_role = driver.get("role")
            if not isinstance(driver_role, str) or driver_role not in roles:
                findings.error(f"{prefix}.driver.role references unknown role {driver_role!r}")
        budgets = loop.get("budgets")
        if not isinstance(budgets, dict) or "max_cost_per_day" not in budgets or "max_attempts_per_day" not in budgets:
            findings.error(f"{prefix} must declare attempt and cost budgets")
        if "progress_budget_seconds" not in loop:
            message = f"{prefix} declares no progress_budget_seconds; liveness alone cannot detect a stuck loop"
            findings.error(message) if data.get("profile") == "live" else findings.warn(message)
        authority = loop.get("authority")
        if isinstance(authority, str) and authority in ("publish", "stage", "promote") and not isinstance(loop.get("promotion"), dict):
            findings.error(f"{prefix} has {authority} authority without a promotion contract")

    profile = data.get("profile", "project")
    if not isinstance(profile, str) or profile not in ("local", "project", "live"):
        findings.error("ecosystem.json profile must be local, project, or live")
    state = data.get("state")
    if not isinstance(state, dict):
        findings.error("ecosystem.json must declare state")
    elif profile == "live" and not state.get("offsite_backup"):
        findings.error("live profile requires an offsite backup declaration")
    elif profile == "project" and not state.get("offsite_backup"):
        findings.warn("project profile has no offsite backup declaration")
    health = data.get("health")
    if not isinstance(health, dict):
        findings.error("ecosystem.json must declare health")
    elif profile == "live" and not health.get("deadman"):
        findings.error("live profile requires an external deadman")
    elif profile == "project" and not health.get("deadman"):
        findings.warn("project profile has no external deadman")
    if has_placeholder(data):
        message = "ecosystem.json contains unresolved replace/declare placeholders"
        findings.warn(message) if allow_placeholders else findings.error(message)


def validate_policy(data: dict[str, Any], findings: Findings, allow_placeholders: bool) -> None:
    if isinstance(data.get("schema_version"), bool) or data.get("schema_version") != 1:
        findings.error("policy.json schema_version must be 1")
    if data.get("default") != "deny":
        findings.error("policy.json default must be deny")
    raw_human_only = data.get("human_only", [])
    human_only = {item for item in raw_human_only if isinstance(item, str)} if isinstance(raw_human_only, list) else set()
    required = {
        "credential-change", "identity-change", "security-policy-change",
        "spending-limit-change", "irreversible-data-change", "policy-change",
    }
    missing = sorted(required - human_only)
    if missing:
        findings.error(f"policy.json human_only is missing: {', '.join(missing)}")
    policy_change = data.get("policy_change", {})
    if not isinstance(policy_change, dict):
        policy_change = {}
    if policy_change.get("requires_human_review") is not True:
        findings.error("policy changes must require human review")
    if policy_change.get("self_approval_forbidden") is not True:
        findings.error("policy self-approval must be forbidden")
    if has_placeholder(data) and not allow_placeholders:
        findings.error("policy.json contains unresolved placeholders")


def parse_datetime(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else _ISO_TZ_FIX_RE.sub(r"\1:\2", value)
    try:
        parsed = dt.datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            return False
        parsed.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return False
    return True


def validate_events(
    path: pathlib.Path,
    manifest: dict[str, Any] | None,
    findings: Findings,
    allow_placeholders: bool,
    event_schema: dict[str, Any] | None = None,
) -> None:
    manifest_name = manifest.get("name") if manifest else None
    raw_loops = (manifest or {}).get("loops", [])
    loops = {
        item["id"]: item
        for item in (raw_loops if isinstance(raw_loops, list) else [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    raw_roles = (manifest or {}).get("roles", {})
    roles = set(raw_roles) if isinstance(raw_roles, dict) else set()
    try:
        lines = _ASCII_LINE_SPLIT_RE.split(path.read_text(encoding="utf-8"))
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
            validate_schema_instance(
                event, event_schema, f"events.jsonl:{line_number}", findings, allow_placeholders,
            )
        if not isinstance(event, dict):
            findings.error(f"events.jsonl:{line_number}: event must be an object")
            continue
        event_id = event.get("event_id")
        if not isinstance(event_id, str) or len(event_id) < 8:
            findings.error(f"events.jsonl:{line_number}: invalid event_id")
        elif event_id in seen_events:
            findings.error(f"events.jsonl:{line_number}: duplicate event_id {event_id}")
        else:
            seen_events.add(event_id)
        event_type = event.get("type")
        if not isinstance(event_type, str) or event_type not in EVENT_TYPES:
            findings.error(f"events.jsonl:{line_number}: unknown event type {event_type!r}")
        loop_id = event.get("loop")
        if manifest and (not isinstance(loop_id, str) or loop_id not in loops):
            findings.error(f"events.jsonl:{line_number}: unknown loop {loop_id!r}")
        actor = event.get("actor")
        if isinstance(actor, dict) and manifest:
            actor_role = actor.get("role")
            if not isinstance(actor_role, str) or actor_role not in roles:
                findings.error(f"events.jsonl:{line_number}: unknown actor role {actor_role!r}")
        if not parse_datetime(event.get("occurred_at")):
            findings.error(f"events.jsonl:{line_number}: occurred_at must be timezone-aware ISO-8601")
        ecosystem = event.get("ecosystem")
        if ecosystem == "__ECOSYSTEM_NAME__" and allow_placeholders:
            pass
        elif manifest_name and ecosystem != manifest_name:
            findings.error(f"events.jsonl:{line_number}: ecosystem does not match manifest")
        candidate_id = event.get("candidate_id")
        if isinstance(event_type, str) and event_type in CANDIDATE_EVENTS and (
            not isinstance(candidate_id, str) or not candidate_id.strip()
        ):
            findings.error(f"events.jsonl:{line_number}: {event_type} requires candidate_id")
        idempotency_key = event.get("idempotency_key")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            findings.error(f"events.jsonl:{line_number}: missing idempotency_key")
        result = event.get("result")
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("status"), str)
            or not result["status"].strip()
            or not isinstance(result.get("reason"), str)
            or not result["reason"].strip()
        ):
            findings.error(f"events.jsonl:{line_number}: result needs status and reason")
        elif event_type == "candidate_accepted":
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


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    _configure_utf8_stdio()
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
        eco_schema = schemas.get("ecosystem.schema.json")
        if eco_schema is not None:
            validate_schema_instance(manifest, eco_schema, "ecosystem.json", findings, args.allow_placeholders)
        validate_manifest(manifest, findings, args.allow_placeholders)
    if policy is not None:
        policy_schema = schemas.get("policy.schema.json")
        if policy_schema is not None:
            validate_schema_instance(policy, policy_schema, "policy.json", findings, args.allow_placeholders)
        validate_policy(policy, findings, args.allow_placeholders)
    state = manifest.get("state") if isinstance(manifest, dict) else None
    event_store = state.get("event_store") if isinstance(state, dict) else None
    event_rel = event_store if isinstance(event_store, str) and event_store else "events.jsonl"
    event_path = target / event_rel
    # Validate each event against the declared schema as well as cross-file invariants.
    validate_events(
        event_path, manifest, findings, args.allow_placeholders,
        event_schema=schemas.get("event.schema.json"),
    )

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
