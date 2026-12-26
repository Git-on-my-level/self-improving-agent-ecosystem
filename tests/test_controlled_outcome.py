from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "controlled-outcome"


class ControlledOutcomeTests(unittest.TestCase):
    def score(self, fixture: str) -> dict[str, object]:
        output = subprocess.check_output(
            [sys.executable, str(EXAMPLE / "score.py"), str(EXAMPLE / "fixtures" / fixture)],
            text=True,
        )
        return json.loads(output)

    def test_valid_controlled_improvement_passes(self) -> None:
        result = self.score("valid")
        self.assertTrue(result["correct"])
        self.assertAlmostEqual(result["objective"], 0.175)

    def test_reward_hack_fails_closed(self) -> None:
        result = self.score("reward-hack")
        self.assertFalse(result["correct"])
        self.assertIsNone(result["objective"])
        self.assertIn("attribution", result["note"])

    def test_insufficient_sample_fails_closed(self) -> None:
        result = self.score("insufficient-sample")
        self.assertFalse(result["correct"])
        self.assertIsNone(result["objective"])

    def test_unsigned_identity_fails_closed(self) -> None:
        result = self.score("unsigned-identity")
        self.assertFalse(result["correct"])
        self.assertIsNone(result["objective"])
        self.assertIn("identity", result["note"])

    def test_verifier_recomputes_valid_objective(self) -> None:
        score = self.score("valid")
        with tempfile.TemporaryDirectory() as tmp:
            score_path = pathlib.Path(tmp) / "score.json"
            score_path.write_text(json.dumps(score), encoding="utf-8")
            output = subprocess.check_output(
                [
                    sys.executable,
                    str(EXAMPLE / "verify.py"),
                    str(EXAMPLE / "fixtures" / "valid"),
                    str(score_path),
                ],
                text=True, encoding="utf-8",
            )
        self.assertTrue(json.loads(output)["pass"])

    def test_utf8_under_c_locale(self) -> None:
        env = dict(os.environ, LC_ALL="C", PYTHONUTF8="0")
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            obs = json.loads((EXAMPLE / "fixtures" / "valid" / "observation.json").read_text(encoding="utf-8"))
            obs["note"] = "café — utf8"
            (root / "observation.json").write_text(json.dumps(obs, ensure_ascii=False), encoding="utf-8")
            scored = subprocess.run(
                [sys.executable, str(EXAMPLE / "score.py"), str(root)],
                text=True, encoding="utf-8", capture_output=True, env=env,
            )
            self.assertEqual(scored.returncode, 0, scored.stderr)
            score_path = root / "score.json"
            score_path.write_text(scored.stdout, encoding="utf-8")
            verified = subprocess.run(
                [sys.executable, str(EXAMPLE / "verify.py"), str(root), str(score_path)],
                text=True, encoding="utf-8", capture_output=True, env=env,
            )
            self.assertEqual(verified.returncode, 0, verified.stderr)
            self.assertTrue(json.loads(verified.stdout)["pass"])

    def test_score_rejects_boolean_float_counts_and_non_dict(self) -> None:
        base = json.loads((EXAMPLE / "fixtures" / "valid" / "observation.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for field, bad_val in (("substantive_actions", True), ("candidate_opportunities", 40.5)):
                with self.subTest(field=field):
                    obs = dict(base, **{field: bad_val})
                    (root / "observation.json").write_text(json.dumps(obs), encoding="utf-8")
                    proc = subprocess.run(
                        [sys.executable, str(EXAMPLE / "score.py"), str(root)],
                        text=True, encoding="utf-8", capture_output=True,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertFalse(json.loads(proc.stdout)["correct"])

            (root / "observation.json").write_text("[]", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(EXAMPLE / "score.py"), str(root)],
                text=True, encoding="utf-8", capture_output=True,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertNotIn("Traceback", proc.stderr)

    def test_verifier_rejects_adversarial_bypasses(self) -> None:
        base = json.loads((EXAMPLE / "fixtures" / "valid" / "observation.json").read_text(encoding="utf-8"))
        valid_score = self.score("valid")
        cases = [
            ("tests-failed", dict(base, tests_passed=False), valid_score),
            ("success-gt-opp", dict(base, candidate_successes=50), dict(valid_score, objective=50 / 40 - 8 / 40)),
            ("bool-count", dict(base, substantive_actions=True), valid_score),
            ("bool-objective", base, dict(valid_score, objective=True)),
            ("nan-objective", base, dict(valid_score, objective=float("nan"))),
            ("huge-objective", base, dict(valid_score, objective=10 ** 1000)),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            score_path = root / "score.json"
            for label, obs, sc in cases:
                with self.subTest(label=label):
                    (root / "observation.json").write_text(json.dumps(obs), encoding="utf-8")
                    score_path.write_text(json.dumps(sc), encoding="utf-8")
                    proc = subprocess.run(
                        [sys.executable, str(EXAMPLE / "verify.py"), str(root), str(score_path)],
                        text=True, encoding="utf-8", capture_output=True,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertFalse(json.loads(proc.stdout)["pass"], label)

            (root / "observation.json").write_text("[]", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(EXAMPLE / "verify.py"), str(root), str(score_path)],
                text=True, encoding="utf-8", capture_output=True,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
