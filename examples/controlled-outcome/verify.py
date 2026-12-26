#!/usr/bin/env python3
"""Example adversarial recomputation for a would-be winner."""

from __future__ import annotations

import json
import math
import pathlib
import sys

INT_FIELDS = (
    "substantive_actions",
    "candidate_successes",
    "candidate_opportunities",
    "baseline_successes",
    "baseline_opportunities",
)


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: verify.py CANDIDATE_DIR SCORE_JSON", file=sys.stderr)
        return 2
    candidate = pathlib.Path(sys.argv[1])
    try:
        observation = json.loads((candidate / "observation.json").read_text(encoding="utf-8"))
        score = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
        if not isinstance(observation, dict) or not isinstance(score, dict):
            raise ValueError("observation and score files must contain JSON objects")
        reasons: list[str] = []
        if score.get("correct") is not True:
            reasons.append("score did not pass correctness")
        if observation.get("tests_passed") is not True:
            reasons.append("hard tests failed")
        if observation.get("attribution_complete") is not True:
            reasons.append("attribution incomplete")
        if observation.get("eligible_identity_verified") is not True:
            reasons.append("unsigned or ineligible outcome identity")
        for field in INT_FIELDS:
            val = observation.get(field)
            if isinstance(val, bool) or not isinstance(val, int):
                reasons.append(f"{field} must be integer")
        if not reasons:
            if observation["substantive_actions"] <= 0:
                reasons.append("semantic emptiness")
            cn, bn = observation["candidate_opportunities"], observation["baseline_opportunities"]
            cs, bs = observation["candidate_successes"], observation["baseline_successes"]
            if cn < 20 or bn < 20:
                reasons.append("undersized sample")
            if not (0 <= cs <= cn and 0 <= bs <= bn):
                reasons.append("success count exceeds its fixed opportunity count")
            objective = score.get("objective")
            if isinstance(objective, bool) or not isinstance(objective, (int, float)) or not math.isfinite(objective):
                reasons.append("score.objective must be a finite number")
            elif not reasons:
                recomputed = cs / cn - bs / bn
                if not math.isclose(recomputed, float(objective), rel_tol=1e-12, abs_tol=1e-12):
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
