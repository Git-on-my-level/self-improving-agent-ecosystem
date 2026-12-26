from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parent.parent
CHECK = ROOT / "scripts" / "progress-check.py"
NOW = "2026-01-10T00:00:00Z"


def event(event_id: str, kind: str, at: str, loop: str = "improve", status: str = "ok") -> dict:
    return {"event_id": event_id, "type": kind, "occurred_at": at, "loop": loop,
            "result": {"status": status, "reason": "test"}}


class ProgressCheckTests(unittest.TestCase):
    def tempdir(self) -> pathlib.Path:
        handle = tempfile.TemporaryDirectory()
        self.addCleanup(handle.cleanup)
        return pathlib.Path(handle.name)

    def run_check(
        self, events: list[dict], budget: object = 86400, *extra: str, env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        tmp = self.tempdir()
        manifest = json.loads((ROOT / "templates" / "ecosystem.json").read_text(encoding="utf-8"))
        if budget is None:
            manifest["loops"][0].pop("progress_budget_seconds", None)
        else:
            manifest["loops"][0]["progress_budget_seconds"] = budget
        (tmp / "ecosystem.json").write_text(json.dumps(manifest), encoding="utf-8")
        (tmp / "events.jsonl").write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(CHECK), str(tmp / "ecosystem.json"), "--now", NOW, *extra],
            text=True, encoding="utf-8", capture_output=True, env=env,
        )

    def test_recent_accept_is_healthy(self) -> None:
        result = self.run_check([event("e1", "candidate_accepted", "2026-01-09T12:00:00Z")])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok: improve", result.stdout)

    def test_attempts_without_progress_are_stale(self) -> None:
        result = self.run_check([
            event("e1", "candidate_accepted", "2026-01-01T00:00:00Z"),
            event("e2", "candidate_started", "2026-01-09T23:00:00Z"),
            event("e3", "candidate_rejected", "2026-01-09T23:30:00Z", status="rejected"),
        ])
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("stale: improve", result.stdout)

    def test_failed_outcome_is_not_progress(self) -> None:
        result = self.run_check([event("e1", "outcome_evaluated", "2026-01-09T23:00:00Z", status="failed")])
        self.assertEqual(result.returncode, 1)

    def test_loop_that_never_progressed_is_stale(self) -> None:
        result = self.run_check([])
        self.assertEqual(result.returncode, 1)
        self.assertIn("never", result.stdout)

    def test_unbudgeted_loop_is_reported_not_failed(self) -> None:
        result = self.run_check([], budget=None)
        self.assertEqual(result.returncode, 0)
        self.assertIn("unbudgeted: improve", result.stdout)

    def test_unreadable_events_is_an_error(self) -> None:
        tmp = self.tempdir()
        (tmp / "ecosystem.json").write_text((ROOT / "templates" / "ecosystem.json").read_text(encoding="utf-8"), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(CHECK), str(tmp / "ecosystem.json")],
            text=True, encoding="utf-8", capture_output=True,
        )
        self.assertEqual(result.returncode, 2)

    def test_utf8_and_json_under_c_locale(self) -> None:
        env = dict(os.environ, LC_ALL="C", PYTHONUTF8="0")
        ev = event("e1", "candidate_accepted", "2026-01-09T12:00:00z")
        ev["result"]["reason"] = "café — accepted"
        result = self.run_check([ev], 86400, "--json", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = json.loads(result.stdout.strip())
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["budget_seconds"], 86400)

    def test_invalid_budget_and_malformed_manifest_exit_2_cleanly(self) -> None:
        for bad_budget in (0, -10, True, "fast"):
            with self.subTest(bad_budget=bad_budget):
                result = self.run_check([], budget=bad_budget)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn("Traceback", result.stderr)
        tmp = self.tempdir()
        (tmp / "ecosystem.json").write_text(json.dumps({"loops": "not-a-list"}), encoding="utf-8")
        (tmp / "events.jsonl").write_text("", encoding="utf-8")
        res = subprocess.run(
            [sys.executable, str(CHECK), str(tmp / "ecosystem.json")],
            text=True, encoding="utf-8", capture_output=True,
        )
        self.assertEqual(res.returncode, 2)
        self.assertNotIn("Traceback", res.stderr)

    def test_subsecond_over_budget_is_stale_and_future_skew_guarded(self) -> None:
        # 86400.5 seconds old against an 86400s budget must be stale, not truncated to 86400.
        over = self.run_check([event("e1", "candidate_accepted", "2026-01-08T23:59:59.500000Z")], 86400)
        self.assertEqual(over.returncode, 1, over.stdout + over.stderr)
        self.assertIn("stale: improve", over.stdout)

        # Far-future event (> 300s ahead of --now) must not mask a stale loop.
        future = self.run_check([
            event("e1", "candidate_accepted", "2026-01-01T00:00:00Z"),
            event("e2", "candidate_accepted", "2026-01-10T01:00:00Z"),
        ], 86400)
        self.assertEqual(future.returncode, 1, future.stdout + future.stderr)
        self.assertIn("stale: improve", future.stdout)

        # Mild forward clock skew (<= 300s) stays healthy with non-negative age.
        mild = self.run_check([event("e1", "candidate_accepted", "2026-01-10T00:01:00Z")], 86400, "--json")
        self.assertEqual(mild.returncode, 0, mild.stdout + mild.stderr)
        row = json.loads(mild.stdout.strip())
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["age_seconds"], 0)

    def test_overflow_timestamp_empty_now_missing_loop_id_and_u2028(self) -> None:
        overflow = self.run_check([event("e1", "candidate_accepted", "9999-12-31T23:59:59-05:00")])
        self.assertEqual(overflow.returncode, 2)
        self.assertNotIn("Traceback", overflow.stderr)

        tmp = self.tempdir()
        manifest = json.loads((ROOT / "templates" / "ecosystem.json").read_text(encoding="utf-8"))
        (tmp / "ecosystem.json").write_text(json.dumps(manifest), encoding="utf-8")
        ev = event("e1", "candidate_accepted", "2026-01-09T12:00:00Z")
        ev["result"]["reason"] = "part1\u2028part2"
        (tmp / "events.jsonl").write_text(json.dumps(ev, ensure_ascii=False) + "\n", encoding="utf-8")

        u2028_res = subprocess.run(
            [sys.executable, str(CHECK), str(tmp / "ecosystem.json"), "--now", NOW],
            text=True, encoding="utf-8", capture_output=True,
        )
        self.assertEqual(u2028_res.returncode, 0, u2028_res.stderr)

        empty_now = subprocess.run(
            [sys.executable, str(CHECK), str(tmp / "ecosystem.json"), "--now", ""],
            text=True, encoding="utf-8", capture_output=True,
        )
        self.assertEqual(empty_now.returncode, 2)
        self.assertNotIn("Traceback", empty_now.stderr)

        manifest["loops"][0]["id"] = "   "
        (tmp / "ecosystem.json").write_text(json.dumps(manifest), encoding="utf-8")
        bad_id = subprocess.run(
            [sys.executable, str(CHECK), str(tmp / "ecosystem.json"), "--now", NOW],
            text=True, encoding="utf-8", capture_output=True,
        )
        self.assertEqual(bad_id.returncode, 2)
        self.assertNotIn("Traceback", bad_id.stderr)


if __name__ == "__main__":
    unittest.main()
