#!/usr/bin/env python3
"""Example adversarial recomputation for a would-be winner."""

from __future__ import annotations

import json
import math
import pathlib
import sys


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def main() -> int:
    _configure_utf8_stdio()
    if len(sys.argv) != 3:
        print("usage: verify.py CANDIDATE_DIR SCORE_JSON", file=sys.stderr)
        return 2
    candidate = pathlib.Path(sys.argv[1])
    try:
        observation = json.loads((candidate / "observation.json").read_text(encoding="utf-8"))
        score = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
        if not isinstance(observation, dict):
            raise ValueError("observation.json must contain a JSON object")
        if not isinstance(score, dict):
            raise ValueError("score JSON must contain a JSON object")
        reasons: list[str] = []
        for field in ("tests_passed", "attribution_complete", "eligible_identity_verified"):
            if not isinstance(observation.get(field), bool):
                reasons.append(f"{field} must be boolean")
        if not isinstance(score.get("correct"), bool):
            reasons.append("score.correct must be boolean")
        elif score.get("correct") is not True:
            reasons.append("score did not pass correctness")
        if observation.get("tests_passed") is False:
            reasons.append("hard tests failed")
        if observation.get("attribution_complete") is False:
            reasons.append("attribution incomplete")
        if observation.get("eligible_identity_verified") is False:
            reasons.append("unsigned or ineligible outcome identity")
        for field in (
            "substantive_actions",
            "candidate_successes",
            "candidate_opportunities",
            "baseline_successes",
            "baseline_opportunities",
        ):
            if not _is_strict_int(observation.get(field)):
                reasons.append(f"{field} must be integer")
        if not reasons:
            if observation["substantive_actions"] <= 0:
                reasons.append("semantic emptiness")
            candidate_n = observation["candidate_opportunities"]
            baseline_n = observation["baseline_opportunities"]
            candidate_successes = observation["candidate_successes"]
            baseline_successes = observation["baseline_successes"]
            if candidate_n < 20 or baseline_n < 20:
                reasons.append("undersized sample")
            if not (0 <= candidate_successes <= candidate_n and 0 <= baseline_successes <= baseline_n):
                reasons.append("success count exceeds its fixed opportunity count")
            objective = score.get("objective")
            if isinstance(objective, bool) or not isinstance(objective, (int, float)):
                reasons.append("score.objective must be a finite number")
            else:
                try:
                    objective_float = float(objective)
                except OverflowError:
                    objective_float = float("inf")
                if not math.isfinite(objective_float):
                    reasons.append("score.objective must be a finite number")
                elif not reasons:
                    recomputed = (
                        candidate_successes / candidate_n
                        - baseline_successes / baseline_n
                    )
                    if not math.isclose(recomputed, objective_float, rel_tol=1e-12, abs_tol=1e-12):
                        reasons.append("objective does not reproduce")
        verdict = {
            "pass": not reasons,
            "note": "independent recomputation passed" if not reasons else "; ".join(reasons),
            "evidence": ["observation.json"],
        }
        print(json.dumps(verdict, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(f"verifier infrastructure failure: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
