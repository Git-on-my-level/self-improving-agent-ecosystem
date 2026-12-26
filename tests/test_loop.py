#!/usr/bin/env python3
"""Tests for the `loop` tick runner: outcome classes, receipt handling,
ledger semantics, preflight, stall escalation, and status output."""
from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest

LOOP_PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "loop"
spec = importlib.util.spec_from_loader(
    "loop_runner",
    importlib.machinery.SourceFileLoader("loop_runner", str(LOOP_PATH)),
)
loop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loop)


def durable_tempdir():
    """Return a TemporaryDirectory outside ephemeral /Volumes/*scratch* volumes."""
    base = tempfile.gettempdir()
    if "/Volumes/" in base and "scratch" in base.lower() and os.path.isdir("/tmp") and os.access("/tmp", os.W_OK):
        return tempfile.TemporaryDirectory(dir="/tmp")
    return tempfile.TemporaryDirectory()


def receipt(loop_id="test-loop", outcome="no_op", run=None, effects=None, **extra):
    payload = {
        "loop": loop_id,
        "run": run or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "outcome": outcome,
        "effects": effects if effects is not None else [],
        "open_items": 0,
        "oldest_open_days": 0,
        "preflight": {"git": True},
    }
    payload.update(extra)
    return payload


def receipt_line(**kwargs):
    return loop.RECEIPT_PREFIX + json.dumps(receipt(**kwargs))


def sh_quote(text):
    """Quote a string for literal use inside a /bin/sh script."""
    return "'" + text.replace("'", "'\\''") + "'"


def echo_receipt_cmd(dirpath, body_lines, name):
    """A tick command whose script prints fixed lines (receipts already quoted)."""
    helper = dirpath / name
    helper.write_text("#!/bin/sh\n" + "\n".join(body_lines) + "\n", encoding="utf-8")
    helper.chmod(0o755)
    return [str(helper)]


def receipt_echo_line(**kwargs):
    return "echo " + sh_quote(receipt_line(**kwargs))


def write_manifest(dirpath, **overrides):
    data = {
        "schema_version": 1,
        "loop": "test-loop",
        "host": "test-host",
        "archetype": "maintain",
        "goal_metric": "median minutes from alert to resolved",
        "authority": "pr",
        "ledger": str(dirpath / "ledger" / "receipts.jsonl"),
        "effect_probe": "re-run the alert-age query",
        "finisher": "issue closed or superseded",
        "progress_budget_seconds": 604800,
        "stop_rule": "2 stalled escalations -> pause and ask",
        "requires": [],
    }
    data.update(overrides)
    path = dirpath / "manifest.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def run_loop(*args, env_path=None, extra_env=None):
    env = dict(os.environ)
    if env_path is not None:
        env["PATH"] = env_path
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(LOOP_PATH), *args],
        capture_output=True, text=True, encoding="utf-8", env=env,
    )


def script_cmd(dirpath, body, name="tick.sh"):
    """A tick command as a list, with an executable helper script."""
    helper = dirpath / name
    helper.write_text(body, encoding="utf-8")
    helper.chmod(0o755)
    return [str(helper)]


class HelperUnitTests(unittest.TestCase):
    def test_parse_time(self):
        self.assertIsNotNone(loop.parse_time("2026-10-13T04:05:06+00:00"))
        self.assertIsNotNone(loop.parse_time("2026-10-13T04:05:06Z"))
        self.assertIsNotNone(loop.parse_time("2026-10-13T04:05:06"))
        self.assertIsNotNone(loop.parse_time("2026-10-13T04:05:06+0700"),
                             "strftime('%z') stamps are colonless; 3.9 fromisoformat rejects them")
        self.assertEqual(loop.parse_time("2026-10-13T04:05:06+0700"),
                         loop.parse_time("2026-10-13T04:05:06+07:00"))
        self.assertIsNone(loop.parse_time("not-a-time"))
        self.assertIsNone(loop.parse_time(None))
        self.assertIsNone(loop.parse_time(42))

    def test_extract_receipt_last_line_wins(self):
        stdout = "\n".join([
            "noise before",
            receipt_line(outcome="no_op", run="2026-10-13T01:00:00+00:00"),
            "noise between",
            receipt_line(outcome="acted", run="2026-10-13T02:00:00+00:00",
                         effects=[{"ref": "https://example/pr/1", "metric_before": 5, "metric_after": 3}]),
        ])
        got, problem = loop.extract_receipt(stdout)
        self.assertIsNone(problem)
        self.assertEqual(got["outcome"], "acted")
        self.assertEqual(got["effects"][0]["ref"], "https://example/pr/1")

    def test_extract_receipt_missing(self):
        got, problem = loop.extract_receipt("hello\nworld\n")
        self.assertIsNone(got)
        self.assertIn("no LOOP_RECEIPT", problem)

    def test_extract_receipt_invalid_json(self):
        got, problem = loop.extract_receipt("LOOP_RECEIPT {broken")
        self.assertIsNone(got)
        self.assertIn("not JSON", problem)

    def test_validate_receipt_rejects_bad_outcome(self):
        got, problem = loop.validate_receipt(json.dumps(receipt(outcome="ok")))
        self.assertIsNone(got)
        self.assertIn("outcome", problem)

    def test_validate_receipt_rejects_bad_run(self):
        got, problem = loop.validate_receipt(json.dumps(receipt(run="yesterday")))
        self.assertIsNone(got)
        self.assertIn("run", problem)

    def test_validate_receipt_rejects_bad_effect(self):
        got, problem = loop.validate_receipt(json.dumps(receipt(effects=[{"metric_before": 1}])))
        self.assertIsNone(got)
        self.assertIn("ref", problem)

    def test_validate_receipt_rejects_bool_metric(self):
        got, problem = loop.validate_receipt(
            json.dumps(receipt(effects=[{"ref": "x", "metric_before": True, "metric_after": None}])))
        self.assertIsNone(got)
        self.assertIn("metric_before", problem)

    def test_validate_receipt_accepts_null_metrics(self):
        got, problem = loop.validate_receipt(
            json.dumps(receipt(effects=[{"ref": "x", "metric_before": None, "metric_after": None}])))
        self.assertIsNone(problem)
        self.assertIsNotNone(got)

    def test_parse_time_overflow_and_unicode_line_separators(self):
        for bad in ("9999-12-31T23:59:59-05:00", "0001-01-01T00:00:00+05:00"):
            with self.subTest(bad=bad):
                self.assertIsNone(loop.parse_time(bad))
                got, problem = loop.validate_receipt(json.dumps(receipt(run=bad)))
                self.assertIsNone(got)
                self.assertIn("run", problem)
        line = loop.RECEIPT_PREFIX + json.dumps(
            receipt(outcome="no_op", reason="before\u2028middle\u2029after"),
            ensure_ascii=False,
        )
        got, problem = loop.extract_receipt(f"noise\n{line}\n")
        self.assertIsNone(problem)
        self.assertEqual(got["reason"], "before\u2028middle\u2029after")

    def test_validate_receipt_rejects_whitespace_fields_and_top_level_nan(self):
        for label, payload in (
            ("blank-ref", receipt(effects=[{"ref": "   "}])),
            ("blank-metric-key", receipt(metrics={"   ": 1})),
            ("blank-inv-ref", receipt(invalidates_effects=[{"run": "2026-10-13T00:00:00Z", "ref": "  "}])),
            ("blank-inv-run", receipt(invalidates_effects=[{"run": "  ", "ref": "u"}])),
            ("extra-nan", receipt(open_items=float("nan"))),
        ):
            with self.subTest(label=label):
                got, problem = loop.validate_receipt(json.dumps(payload))
                self.assertIsNone(got)
                self.assertIsNotNone(problem)

    def test_validate_receipt_rejects_falsy_nonstring_loop_and_nonfinite_effect_metric(self):
        for bad_loop in ([], {}, False, 0, "", "   "):
            with self.subTest(bad_loop=bad_loop):
                got, problem = loop.validate_receipt(json.dumps(receipt(loop_id=bad_loop)))
                self.assertIsNone(got)
                self.assertIn("loop", problem)
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad_val=bad_val):
                got, problem = loop.validate_receipt(
                    json.dumps(receipt(effects=[{"ref": "x", "metric_before": bad_val, "metric_after": None}]))
                )
                self.assertIsNone(got)
                self.assertIn("metric_before", problem)
        # Direct call to compute_state with unhashable loop/fingerprint must not raise TypeError.
        malformed = receipt(outcome="acted", effects=[{"ref": "u", "fingerprint": ["bad"]}])
        malformed["loop"] = ["bad"]
        state = loop.compute_state([malformed], budget_seconds=3600)
        self.assertEqual(state["effects_7d"], 0)

    def test_missing_binaries_ignores_directories_on_path(self):
        with durable_tempdir() as tmp:
            path_dir = pathlib.Path(tmp)
            (path_dir / "fakebin").mkdir()
            (path_dir / "fakebin").chmod(0o755)
            prev = os.environ.get("PATH")
            os.environ["PATH"] = str(path_dir)
            try:
                self.assertEqual(loop.missing_binaries(["fakebin"]), ["fakebin"])
                real_bin = path_dir / "realbin"
                real_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                real_bin.chmod(0o755)
                self.assertEqual(loop.missing_binaries(["realbin", "fakebin"]), ["fakebin"])
            finally:
                if prev is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = prev


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = durable_tempdir()
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_manifest(self):
        path = write_manifest(self.dir)
        data, errors = loop.load_manifest(path)
        self.assertEqual(errors, [])
        self.assertEqual(data["loop"], "test-loop")

    def test_missing_required_fields(self):
        path = self.dir / "m.json"
        path.write_text(json.dumps({"schema_version": 1, "loop": "x"}))
        _, errors = loop.load_manifest(path)
        joined = " ".join(errors)
        for field in ("host", "archetype", "goal_metric", "authority", "ledger",
                      "progress_budget_seconds", "stop_rule"):
            self.assertIn(field, joined)

    def test_bad_archetype(self):
        path = write_manifest(self.dir, archetype="grind")
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("archetype" in e for e in errors))

    def test_bad_authority(self):
        path = write_manifest(self.dir, authority="root")
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("authority" in e for e in errors))

    def test_scratch_ledger_rejected(self):
        path = write_manifest(self.dir, ledger="/Volumes/scratch/loops/x.jsonl")
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("scratch" in e for e in errors))

    def test_non_jsonl_ledger_rejected(self):
        path = write_manifest(self.dir, ledger="/tmp/ledgers/x.json")
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("jsonl" in e for e in errors))

    def test_bad_budget(self):
        path = write_manifest(self.dir, progress_budget_seconds=0)
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("progress_budget_seconds" in e for e in errors))

    def test_requires_must_be_list(self):
        path = write_manifest(self.dir, requires="git")
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("requires" in e for e in errors))

    def test_command_must_be_list(self):
        path = write_manifest(self.dir, command="tick.sh")
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("command" in e for e in errors))

    def test_wrong_schema_version_and_trailing_newline_loop_rejected(self):
        path = write_manifest(self.dir, schema_version=2, loop="good-loop\n")
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("schema_version" in e for e in errors))
        self.assertTrue(any("loop:" in e for e in errors))

    def test_symlink_into_scratch_volume_rejected(self):
        link = self.dir / "sneaky"
        link.symlink_to("/Volumes/scratch/fake-loop")
        path = write_manifest(self.dir, ledger=str(link / "receipts.jsonl"))
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("scratch" in e for e in errors))

    def test_nul_ledger_empty_command_and_blank_requires_rejected(self):
        path = write_manifest(
            self.dir,
            ledger="/tmp/bad\x00.jsonl",
            command=[""],
            requires=["   "],
        )
        _, errors = loop.load_manifest(path)
        joined = " ".join(errors)
        self.assertIn("NUL", joined)
        self.assertIn("command:", joined)
        self.assertIn("requires:", joined)


class TickOutcomeTests(unittest.TestCase):
    """Every outcome class, driven through `loop tick` as a subprocess."""

    def setUp(self):
        self.tmp = durable_tempdir()
        self.dir = pathlib.Path(self.tmp.name)
        self.manifest = write_manifest(self.dir)
        self.ledger = self.dir / "ledger" / "receipts.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def ledger_lines(self):
        if not self.ledger.exists():
            return []
        return [json.loads(l[len(loop.RECEIPT_PREFIX):]) for l in
                self.ledger.read_text().splitlines() if l.startswith(loop.RECEIPT_PREFIX)]

    def test_acted_receipt_appended_exit_zero(self):
        cmd = echo_receipt_cmd(self.dir, ["echo doing work",
                                          receipt_echo_line(outcome="acted",
                                                            effects=[{"ref": "u"}])], "t.sh")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "acted")
        # PATH is debug-only (LOOP_TICK_DEBUG). A normal tick must not page it.
        self.assertNotIn("PATH=", proc.stderr)
        self.assertIn("doing work", proc.stdout, "child stdout must be forwarded verbatim")
        self.assertIn(loop.RECEIPT_PREFIX, proc.stdout)

    def test_receipt_not_leaked_into_chat_stderr(self):
        """Runner bookkeeping never prints the receipt to stderr (noise control)."""
        proc = run_loop("tick", str(self.manifest), "--",
                        *echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="no_op")], "t2.sh"))
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn(loop.RECEIPT_PREFIX, proc.stderr)

    def test_measured_receipt_appended_exit_zero(self):
        effects = [{"ref": "q", "metric_before": 9, "metric_after": 4}]
        cmd = echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="measured", effects=effects)], "t.sh")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.ledger_lines()[0]["outcome"], "measured")

    def test_no_op_receipt_appended_exit_zero(self):
        cmd = echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="no_op")], "t.sh")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.ledger_lines()[0]["outcome"], "no_op")

    def test_silent_exit_zero_noop_command_is_infra_error(self):
        """The classic silent no-op: exit 0, no receipt, nothing on stdout."""
        cmd = script_cmd(self.dir, "#!/bin/sh\nexit 0\n")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "infra_error")
        self.assertIn("infra_error", proc.stderr)

    def test_silent_exit_zero_with_self_appended_fresh_row_is_accepted(self):
        """Transitional loops self-append and print nothing (stdout is chat)."""
        def self_appender():
            helper = self.dir / "selfappend.py"
            helper.write_text(
                "import datetime as dt, json, pathlib\n"
                f"ledger = pathlib.Path({str(self.ledger)!r})\n"
                "ledger.parent.mkdir(parents=True, exist_ok=True)\n"
                "r = {'loop': 'test-loop', 'run': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),"
                " 'outcome': 'no_op', 'effects': [], 'open_items': 0, 'oldest_open_days': 0,"
                " 'preflight': {}}\n"
                "with ledger.open('a') as f:\n"
                "    f.write('LOOP_RECEIPT ' + json.dumps(r) + chr(10))\n"
                "print('chat delivery payload')\n"
            )
            return [sys.executable, str(helper)]

        proc = run_loop("tick", str(self.manifest), "--", *self_appender())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1, "runner must not double-append a self-appended receipt")
        self.assertIn("chat delivery payload", proc.stdout)

    def test_self_append_with_older_run_timestamp_is_accepted(self):
        """Self-appended rows stamp the scheduled slot, which may be older than now."""
        old_run = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat(timespec="seconds")
        helper = self.dir / "oldrun.py"
        helper.write_text(
            "import json, pathlib\n"
            f"ledger = pathlib.Path({str(self.ledger)!r})\n"
            "ledger.parent.mkdir(parents=True, exist_ok=True)\n"
            f"r = {{'loop': 'test-loop', 'run': {old_run!r},"
            " 'outcome': 'acted', 'effects': [{'ref': 'u'}], 'open_items': 0,"
            " 'oldest_open_days': 0, 'preflight': {}}\n"
            "with ledger.open('a') as f:\n"
            "    f.write('LOOP_RECEIPT ' + json.dumps(r) + chr(10))\n"
            "print('scheduled-slot chat')\n"
        )
        proc = run_loop("tick", str(self.manifest), "--", sys.executable, str(helper))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["run"], old_run)
        self.assertEqual(rows[0]["outcome"], "acted")
        self.assertIn("scheduled-slot chat", proc.stdout)

    def test_silent_tick_does_not_reuse_recent_or_future_prior_row(self):
        """Fallback requires a row written this tick, not a close or future run stamp."""
        now = dt.datetime.now(dt.timezone.utc)
        for label, run in (
            ("recent", now.isoformat(timespec="seconds")),
            ("future", (now + dt.timedelta(days=1)).isoformat(timespec="seconds")),
        ):
            with self.subTest(label=label):
                self.ledger.parent.mkdir(parents=True, exist_ok=True)
                self.ledger.write_text(
                    loop.RECEIPT_PREFIX + json.dumps(receipt(outcome="no_op", run=run)) + "\n")
                proc = run_loop("tick", str(self.manifest), "--",
                                *script_cmd(self.dir, "#!/bin/sh\nexit 0\n", f"{label}.sh"))
                self.assertEqual(proc.returncode, loop.EXIT_INFRA)
                rows = self.ledger_lines()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[-1]["outcome"], "infra_error")

    def test_invalid_receipt_not_rescued_by_fresh_looking_row(self):
        fresh = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_text(
            loop.RECEIPT_PREFIX + json.dumps(receipt(outcome="no_op", run=fresh)) + "\n")
        cmd = script_cmd(self.dir, "#!/bin/sh\necho 'LOOP_RECEIPT {not json}'\n")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1]["outcome"], "infra_error")

    def test_same_run_on_later_tick_is_still_appended(self):
        slot = "2026-10-13T12:00:00+00:00"
        first = run_loop("tick", str(self.manifest), "--",
                         *echo_receipt_cmd(self.dir, [receipt_echo_line(run=slot, outcome="no_op")], "a.sh"))
        self.assertEqual(first.returncode, 0, first.stderr)
        second = run_loop("tick", str(self.manifest), "--",
                          *echo_receipt_cmd(self.dir, [receipt_echo_line(
                              run=slot, outcome="acted", effects=[{"ref": "u"}])], "b.sh"))
        self.assertEqual(second.returncode, 0, second.stderr)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["outcome"], "no_op")
        self.assertEqual(rows[1]["outcome"], "acted")
        self.assertEqual(rows[1]["effects"][0]["ref"], "u")

    def test_self_append_and_print_same_receipt_is_not_duplicated(self):
        slot = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        payload = receipt(outcome="no_op", run=slot)
        helper = self.dir / "both.py"
        helper.write_text(
            "import json, pathlib\n"
            f"ledger = pathlib.Path({str(self.ledger)!r})\n"
            "ledger.parent.mkdir(parents=True, exist_ok=True)\n"
            f"r = {payload!r}\n"
            "with ledger.open('a') as f:\n"
            "    f.write('LOOP_RECEIPT ' + json.dumps(r) + chr(10))\n"
            "print('LOOP_RECEIPT ' + json.dumps(r))\n"
        )
        proc = run_loop("tick", str(self.manifest), "--", sys.executable, str(helper))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.ledger_lines()), 1)

    def test_self_append_and_print_same_receipt_then_crash_rewrites_in_place(self):
        slot = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        payload = receipt(outcome="no_op", run=slot)
        helper = self.dir / "both_crash.py"
        helper.write_text(
            "import json, pathlib, sys\n"
            f"ledger = pathlib.Path({str(self.ledger)!r})\n"
            "ledger.parent.mkdir(parents=True, exist_ok=True)\n"
            f"r = {payload!r}\n"
            "with ledger.open('a', encoding='utf-8') as f:\n"
            "    f.write('LOOP_RECEIPT ' + json.dumps(r) + chr(10))\n"
            "print('LOOP_RECEIPT ' + json.dumps(r))\n"
            "sys.exit(7)\n",
            encoding="utf-8",
        )
        proc = run_loop("tick", str(self.manifest), "--", sys.executable, str(helper))
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1, "must rewrite self-appended row in place, not stack a second")
        self.assertEqual(rows[0]["outcome"], "infra_error")
        self.assertIn("exited 7", rows[0].get("error", ""))

    def test_tick_and_status_handle_utf8_and_binary_under_c_locale(self):
        manifest = write_manifest(
            self.dir,
            goal_metric="latency — café",
            stop_rule="pause — café",
            progress_budget_seconds=1,
            ledger=str(self.ledger),
        )
        helper = self.dir / "utf8_tick.py"
        helper.write_text(
            "import datetime as dt, json, sys\n"
            "sys.stdout.buffer.write(b'raw-bytes \\xff\\xfe and caf\\xc3\\xa9\\n')\n"
            "r = {'loop': 'test-loop', 'run': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),"
            " 'outcome': 'no_op', 'effects': [], 'reason': 'café — quiet'}\n"
            "sys.stdout.buffer.write(('LOOP_RECEIPT ' + json.dumps(r, ensure_ascii=False) + '\\n').encode('utf-8'))\n",
            encoding="utf-8",
        )
        env = {"LC_ALL": "C", "PYTHONUTF8": "0", "HOME": str(self.dir / "home")}
        val = run_loop("validate", str(manifest), extra_env=env)
        self.assertEqual(val.returncode, 0, val.stderr)
        tick = subprocess.run(
            [sys.executable, str(LOOP_PATH), "tick", str(manifest), "--", sys.executable, str(helper)],
            capture_output=True, env={**os.environ, **env},
        )
        self.assertEqual(tick.returncode, 0, tick.stderr.decode("utf-8", errors="replace"))
        self.assertIn(b"LOOP_STALLED", tick.stdout)
        status = run_loop("status", str(manifest), extra_env=env)
        self.assertEqual(status.returncode, 0, status.stderr)
        rec = json.loads(status.stdout.strip().splitlines()[0])
        self.assertEqual(rec["last_reason"], "café — quiet")

    def test_nonzero_exit_with_valid_receipt_is_infra_error(self):
        cmd = echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="no_op"), "exit 3"], "t.sh")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "infra_error")
        self.assertIn("exited 3", rows[0].get("error", ""))
        status = run_loop("status", str(self.manifest))
        self.assertEqual(status.returncode, 0, status.stderr)
        record = json.loads(status.stdout.strip().splitlines()[0])
        self.assertEqual(record["last_outcome"], "infra_error")
        self.assertEqual(record["fail_streak"], 1)

    def test_infra_error_receipt_exit_nonzero(self):
        cmd = echo_receipt_cmd(self.dir, [
            receipt_echo_line(outcome="infra_error", error="credential missing"),
            "exit 4",
        ], "t.sh")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "infra_error")
        self.assertEqual(rows[0].get("error"), "credential missing")

    def test_self_appended_row_rewritten_on_nonzero_exit(self):
        """A crashed self-appending loop's row is rewritten infra_error in place."""
        def self_appender_crash():
            helper = self.dir / "selfappend_crash.py"
            helper.write_text(
                "import datetime as dt, json, pathlib, sys\n"
                f"ledger = pathlib.Path({str(self.ledger)!r})\n"
                "ledger.parent.mkdir(parents=True, exist_ok=True)\n"
                "r = {'loop': 'test-loop', 'run': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),"
                " 'outcome': 'no_op', 'effects': [], 'open_items': 0, 'oldest_open_days': 0,"
                " 'preflight': {}}\n"
                "with ledger.open('a') as f:\n"
                "    f.write('LOOP_RECEIPT ' + json.dumps(r) + chr(10))\n"
                "sys.exit(7)\n"
            )
            return [sys.executable, str(helper)]

        proc = run_loop("tick", str(self.manifest), "--", *self_appender_crash())
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1, "rewrite in place; never a second row")
        self.assertEqual(rows[0]["outcome"], "infra_error")
        self.assertIn("exited 7", rows[0].get("error", ""))

    def test_extract_receipt_strict_last_line(self):
        """A corrupt final receipt line invalidates the tick even after a valid one."""
        stdout = "\n".join([
            receipt_line(outcome="no_op", run="2026-10-13T01:00:00+00:00"),
            "LOOP_RECEIPT {corrupt",
        ])
        got, problem = loop.extract_receipt(stdout)
        self.assertIsNone(got)
        self.assertIn("not JSON", problem)

    def test_command_stderr_forwarded_on_infra_error(self):
        cmd = script_cmd(self.dir, "#!/bin/sh\necho why-failed >&2\nexit 2\n")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        self.assertIn("why-failed", proc.stderr)

    def test_invalid_receipt_is_infra_error(self):
        cmd = script_cmd(self.dir, "#!/bin/sh\necho 'LOOP_RECEIPT {not json'}\n")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        self.assertEqual(self.ledger_lines()[0]["outcome"], "infra_error")

    def test_missing_binary_fails_loudly_before_running(self):
        path = write_manifest(self.dir, requires=["definitely-not-on-path-binary"])
        cmd = script_cmd(self.dir, "#!/bin/sh\necho SHOULD_NOT_RUN > side_effect.txt\n")
        proc = run_loop("tick", str(path), "--", *cmd)
        self.assertEqual(proc.returncode, loop.EXIT_MISSING_BIN)
        self.assertIn("preflight FAILED", proc.stderr)
        self.assertNotIn("PATH=", proc.stderr)
        self.assertFalse((self.dir / "side_effect.txt").exists())
        rows = self.ledger_lines()
        self.assertEqual(rows[0]["outcome"], "infra_error")
        self.assertFalse(rows[0]["preflight"]["definitely-not-on-path-binary"])

    def test_manifest_error_exits_manifest_code(self):
        proc = run_loop("tick", str(self.dir / "nope.json"), "--", "/bin/echo")
        self.assertEqual(proc.returncode, loop.EXIT_MANIFEST)

    def test_no_command_at_all(self):
        proc = run_loop("tick", str(self.manifest))
        self.assertEqual(proc.returncode, loop.EXIT_MANIFEST)

    def test_manifest_default_command_used_when_no_dashdash(self):
        cmd = echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="no_op")], "t.sh")
        path = write_manifest(self.dir, command=cmd)
        proc = run_loop("tick", str(path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(self.ledger_lines()), 1)

    def test_append_recovers_truncated_line_without_trailing_newline(self):
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        # Simulate a truncated prior line with no trailing newline.
        self.ledger.write_bytes(b'LOOP_RECEIPT {"loop":"test-loop","truncated')
        cmd = echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="no_op")], "t_trunc.sh")
        proc = run_loop("tick", str(self.manifest), "--", *cmd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows, corrupt = loop.read_ledger(self.ledger)
        self.assertEqual(corrupt, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "no_op")

    def test_rewrite_last_receipt_handles_prior_corrupt_utf8_and_trailing_garbage(self):
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_bytes(b"\xff\xfe\n")
        helper = self.dir / "selfappend_and_corrupt.py"
        helper.write_text(
            "import datetime as dt, json, pathlib\n"
            f"ledger = pathlib.Path({str(self.ledger)!r})\n"
            "r = {'loop': 'test-loop', 'run': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),"
            " 'outcome': 'no_op', 'effects': [], 'preflight': {}}\n"
            "with ledger.open('ab') as f:\n"
            "    f.write(('LOOP_RECEIPT ' + json.dumps(r) + '\\n').encode('utf-8'))\n"
            "    f.write(b'LOOP_RECEIPT {\"truncated')\n",
            encoding="utf-8",
        )
        proc = run_loop("tick", str(self.manifest), "--", sys.executable, str(helper))
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        rows, corrupt, health_rows = loop.scan_ledger(self.ledger)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "infra_error")
        self.assertIn("corrupt ledger row", rows[0].get("error", ""))
        self.assertEqual(corrupt, 2)
        self.assertIsNone(health_rows[-1])

    def test_tick_child_killed_by_signal_is_infra_error(self):
        helper = self.dir / "kill_self.py"
        helper.write_text("import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n", encoding="utf-8")
        proc = run_loop("tick", str(self.manifest), "--", sys.executable, str(helper))
        self.assertEqual(proc.returncode, loop.EXIT_INFRA)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "infra_error")

    def test_tick_sigterm_terminates_child_and_records_infra_error(self):
        pid_file = self.dir / "child.pid"
        helper = self.dir / "sleepy.py"
        helper.write_text(
            "import os, pathlib, time\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            [sys.executable, str(LOOP_PATH), "tick", str(self.manifest), "--", sys.executable, str(helper)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(pid_file.exists(), "child did not start in time")
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        os.kill(proc.pid, signal.SIGTERM)
        _out, err = proc.communicate(timeout=5.0)
        self.assertEqual(proc.returncode, loop.EXIT_INFRA, err)
        # Child must be terminated and reaped, not orphaned.
        with self.assertRaises(ProcessLookupError):
            os.kill(child_pid, 0)
        rows = self.ledger_lines()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["outcome"], "infra_error")
        self.assertIn("SIGTERM", rows[0].get("error", ""))
        self.assertTrue(self.ledger.with_name("receipts.stall.json").exists())


class StallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = durable_tempdir()
        self.dir = pathlib.Path(self.tmp.name)
        self.ledger = self.dir / "ledger" / "receipts.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_compute_state_no_op_only_is_stalled(self):
        now = dt.datetime.now(dt.timezone.utc)
        fresh = receipt(outcome="no_op", run=now.isoformat(timespec="seconds"))
        state = loop.compute_state([fresh], budget_seconds=3600)
        self.assertTrue(state["stalled"])
        self.assertEqual(state["last_outcome"], "no_op")
        self.assertIsNone(state["last_effect_at"])
        self.assertEqual(state["fail_streak"], 0)

    def test_compute_state_fresh_effect_not_stalled(self):
        now = dt.datetime.now(dt.timezone.utc)
        fresh = receipt(outcome="acted", run=now.isoformat(timespec="seconds"),
                        effects=[{"ref": "u", "metric_before": 1, "metric_after": 0}])
        state = loop.compute_state([fresh], budget_seconds=3600)
        self.assertFalse(state["stalled"])
        self.assertEqual(state["effects_7d"], 1)

    def test_compute_state_old_effect_stalled_and_effects_7d_window(self):
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)).isoformat(timespec="seconds")
        recent_noop = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat(timespec="seconds")
        rows = [
            receipt(outcome="measured", run=old, effects=[{"ref": "u"}]),
            receipt(outcome="no_op", run=recent_noop),
        ]
        state = loop.compute_state(rows, budget_seconds=86400)
        self.assertTrue(state["stalled"])
        self.assertEqual(state["last_effect_at"], old)
        self.assertEqual(state["effects_7d"], 0)

    def test_compute_state_ignores_future_receipt_beyond_skew_and_clamps_mild_skew(self):
        now = dt.datetime(2026, 10, 14, 12, 0, tzinfo=dt.timezone.utc)
        far_future = (now + dt.timedelta(hours=2)).isoformat(timespec="seconds")
        current = now.isoformat(timespec="seconds")
        rows = [
            receipt(outcome="acted", run=far_future, effects=[{"ref": "u"}]),
            receipt(outcome="no_op", run=current),
        ]
        state = loop.compute_state(rows, budget_seconds=3600, now=now)
        self.assertTrue(state["stalled"])
        self.assertIsNone(state["last_effect_at"])
        self.assertEqual(state["effects_7d"], 0)
        self.assertEqual(state["last_run"], current)
        self.assertEqual(state["last_outcome"], "no_op")

        mild_skew = (now + dt.timedelta(seconds=60)).isoformat(timespec="seconds")
        skew_state = loop.compute_state(
            [receipt(outcome="acted", run=mild_skew, effects=[{"ref": "u"}])],
            budget_seconds=3600,
            now=now,
        )
        self.assertFalse(skew_state["stalled"])
        self.assertEqual(skew_state["effects_7d"], 1)

    def test_fail_streak_counts_trailing_infra_errors(self):
        ok = receipt(outcome="no_op", run="2026-10-10T00:00:00+00:00")
        bad1 = receipt(outcome="infra_error", run="2026-10-11T00:00:00+00:00", error="x")
        bad2 = receipt(outcome="infra_error", run="2026-10-12T00:00:00+00:00", error="y")
        state = loop.compute_state([ok, bad1, bad2], budget_seconds=86400)
        self.assertEqual(state["fail_streak"], 2)
        state2 = loop.compute_state([ok, bad1, receipt(outcome="no_op", run="2026-10-12T01:00:00+00:00")],
                                    budget_seconds=86400)
        self.assertEqual(state2["fail_streak"], 0)

    def test_escalates_once_on_transition(self):
        manifest = write_manifest(self.dir, progress_budget_seconds=3600, loop="stall-test",
                                  ledger=str(self.ledger))
        # Seed: an acted effect 2h ago (budget 3600s) -> the loop is already
        # over budget before the first wrapped tick.
        stale_effect = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat(timespec="seconds")
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger.open("w") as f:
            f.write(loop.RECEIPT_PREFIX + json.dumps(
                receipt(outcome="acted", run=stale_effect, effects=[{"ref": "u"}])) + "\n")

        # Tick 1: no_op -> first observation of stalled -> prints once.
        p1 = run_loop("tick", str(manifest), "--",
                      *echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="no_op")], "t1.sh"))
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertIn("LOOP_STALLED", p1.stdout)
        self.assertIn("stop_rule", p1.stdout)

        # Tick 2: still stalled -> must NOT repeat the escalation.
        p2 = run_loop("tick", str(manifest), "--",
                      *echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="no_op")], "t2.sh"))
        self.assertEqual(p2.returncode, 0)
        self.assertNotIn("LOOP_STALLED", p2.stdout)

    def test_no_escalation_while_within_budget(self):
        manifest = write_manifest(self.dir, progress_budget_seconds=3600, loop="healthy-test",
                                  ledger=str(self.ledger))
        p1 = run_loop("tick", str(manifest), "--",
                      *echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="acted",
                                                                     effects=[{"ref": "u"}])], "h1.sh"))
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertNotIn("LOOP_STALLED", p1.stdout)
        p2 = run_loop("tick", str(manifest), "--",
                      *echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="no_op")], "h2.sh"))
        self.assertEqual(p2.returncode, 0)
        self.assertNotIn("LOOP_STALLED", p2.stdout)

    def test_stall_state_file_written_next_to_ledger(self):
        manifest = write_manifest(self.dir, progress_budget_seconds=1, loop="stall-file-test",
                                  ledger=str(self.ledger))
        run_loop("tick", str(manifest), "--",
                 *echo_receipt_cmd(self.dir, [receipt_echo_line(outcome="no_op")], "t4.sh"))
        stall_file = self.ledger.with_name("receipts.stall.json")
        self.assertTrue(stall_file.exists())
        self.assertTrue(json.loads(stall_file.read_text())["stalled"])


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = durable_tempdir()
        self.dir = pathlib.Path(self.tmp.name)
        self.ledger = self.dir / "ledger" / "receipts.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_status_json_shape(self):
        now = dt.datetime.now(dt.timezone.utc)
        rows = [
            receipt(outcome="acted", run=(now - dt.timedelta(days=1)).isoformat(timespec="seconds"),
                    effects=[{"ref": "u"}, {"ref": "v"}]),
            receipt(outcome="infra_error", run=(now - dt.timedelta(hours=1)).isoformat(timespec="seconds"),
                    error="boom"),
        ]
        self.ledger.parent.mkdir(parents=True)
        with self.ledger.open("w") as f:
            for r in rows:
                f.write(loop.RECEIPT_PREFIX + json.dumps(r) + "\n")
        manifest = write_manifest(self.dir, progress_budget_seconds=86400 * 7)
        proc = run_loop("status", str(manifest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        record = json.loads(proc.stdout.strip().splitlines()[0])
        for field in ("loop", "manifest", "archetype", "last_run", "last_outcome",
                      "last_effect_at", "effects_7d", "fail_streak", "stalled"):
            self.assertIn(field, record)
        self.assertEqual(record["last_outcome"], "infra_error")
        self.assertEqual(record["fail_streak"], 1)
        self.assertEqual(record["effects_7d"], 2)
        self.assertFalse(record["stalled"])
        self.assertIsNotNone(record["last_effect_at"])

    def test_status_empty_ledger(self):
        manifest = write_manifest(self.dir)
        proc = run_loop("status", str(manifest))
        self.assertEqual(proc.returncode, 0)
        record = json.loads(proc.stdout.strip().splitlines()[0])
        self.assertIsNone(record["last_run"])
        self.assertIsNone(record["last_outcome"])
        self.assertIsNone(record["last_effect_at"])
        self.assertEqual(record["effects_7d"], 0)
        self.assertEqual(record["fail_streak"], 0)
        self.assertTrue(record["stalled"])

    def test_validate_reports_bad_manifest(self):
        bad = self.dir / "bad.json"
        bad.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
        proc = run_loop("validate", str(bad))
        self.assertEqual(proc.returncode, 1)
        proc2 = run_loop("validate", str(write_manifest(self.dir, loop="good-loop")))
        self.assertEqual(proc2.returncode, 0)
        self.assertIn("ok", proc2.stdout)

    def test_status_expands_tilde_in_error_path(self):
        fake_home = self.dir / "home"
        fake_home.mkdir()
        proc = run_loop("status", "~/missing.json", extra_env={"HOME": str(fake_home)})
        self.assertEqual(proc.returncode, 1)
        record = json.loads(proc.stdout.strip())
        self.assertEqual(record["manifest"], str((fake_home / "missing.json").resolve()))


class LedgerReaderTests(unittest.TestCase):
    def test_reads_bare_json_rows_and_skips_corrupt(self):
        with durable_tempdir() as tmp:
            path = pathlib.Path(tmp) / "l.jsonl"
            good = receipt(outcome="no_op")
            path.write_text("\n".join([
                loop.RECEIPT_PREFIX + json.dumps(good),
                "LOOP_RECEIPT {corrupt",
                json.dumps({"loop": "x", "run": "2026-10-13T00:00:00+00:00", "outcome": "acted",
                            "effects": [{"ref": "u"}], "preflight": {}}),
                "",
            ]), encoding="utf-8")
            rows, corrupt = loop.read_ledger(path)
            self.assertEqual(len(rows), 2)
            self.assertEqual(corrupt, 1)

    def test_corrupt_utf8_ledger_line_is_counted_and_fails_health_closed(self):
        with durable_tempdir() as tmp:
            path = pathlib.Path(tmp) / "bad-utf8.jsonl"
            good = receipt(outcome="measured", effects=[], metrics={"canary_ok": 1})
            path.write_bytes((loop.RECEIPT_PREFIX + json.dumps(good) + "\n").encode("utf-8") + b"\xff\xfe\n")
            rows, corrupt, health_rows = loop.scan_ledger(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(corrupt, 1)
            self.assertIsNone(health_rows[-1])
            state = loop.compute_state(rows, None, health=HEALTH, health_rows=health_rows)
            self.assertFalse(state["healthy"])
            self.assertTrue(state["stalled"])

    def test_missing_ledger_is_empty(self):
        rows, corrupt = loop.read_ledger(pathlib.Path("/nonexistent/receipts.jsonl"))
        self.assertEqual((rows, corrupt), ([], 0))


HEALTH = {
    "metric": "canary_ok",
    "op": "gte",
    "threshold": 1,
    "max_age_seconds": 7200,
}


class HealthSloTests(unittest.TestCase):
    def setUp(self):
        self.tmp = durable_tempdir()
        self.dir = pathlib.Path(self.tmp.name)
        self.ledger = self.dir / "ledger" / "receipts.jsonl"
        self.now = dt.datetime.now(dt.timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def fresh(self, **kwargs):
        kwargs.setdefault("run", self.now.isoformat(timespec="seconds"))
        return receipt(**kwargs)

    def test_null_budget_requires_health(self):
        path = write_manifest(self.dir, progress_budget_seconds=None)
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("null is only valid when health is set" in e for e in errors))

    def test_health_manifest_allows_null_budget(self):
        path = write_manifest(self.dir, progress_budget_seconds=None, health=HEALTH)
        _, errors = loop.load_manifest(path)
        self.assertEqual(errors, [])

    def test_health_rejects_bad_op_and_bool_threshold(self):
        path = write_manifest(self.dir, health={**HEALTH, "op": "includes", "threshold": True})
        _, errors = loop.load_manifest(path)
        self.assertTrue(any("health.op" in e for e in errors))
        self.assertTrue(any("health.threshold" in e for e in errors))

    def test_receipt_rejects_bool_metric_value(self):
        payload = json.dumps(receipt(metrics={"canary_ok": True}))
        parsed, problem = loop.validate_receipt(payload)
        self.assertIsNone(parsed)
        self.assertIn("metrics.canary_ok", problem)

    def test_passing_sample_with_empty_effects_is_not_stalled(self):
        rows = [self.fresh(outcome="measured", effects=[], metrics={"canary_ok": 1})]
        state = loop.compute_state(rows, None, now=self.now, health=HEALTH)
        self.assertTrue(state["healthy"])
        self.assertFalse(state["stalled"])
        self.assertIsNone(state["last_effect_at"])

    def test_failing_sample_is_stalled(self):
        rows = [self.fresh(outcome="measured", effects=[], metrics={"canary_ok": 0})]
        state = loop.compute_state(rows, None, now=self.now, health=HEALTH)
        self.assertFalse(state["healthy"])
        self.assertTrue(state["stalled"])

    def test_missing_metric_is_not_healthy(self):
        rows = [self.fresh(outcome="measured", effects=[])]
        state = loop.compute_state(rows, None, now=self.now, health=HEALTH)
        self.assertFalse(state["healthy"])
        self.assertTrue(state["stalled"])

    def test_stale_pass_is_stalled(self):
        old = (self.now - dt.timedelta(seconds=7201)).isoformat(timespec="seconds")
        rows = [receipt(outcome="measured", run=old, metrics={"canary_ok": 1})]
        state = loop.compute_state(rows, None, now=self.now, health=HEALTH)
        self.assertFalse(state["healthy"])
        self.assertTrue(state["stalled"])

    def test_infra_error_after_pass_is_not_healthy(self):
        rows = [
            self.fresh(outcome="measured", metrics={"canary_ok": 1}),
            receipt(outcome="infra_error", run=(self.now + dt.timedelta(seconds=1)).isoformat(timespec="seconds"),
                    error="logging read failed"),
        ]
        state = loop.compute_state(rows, None, now=self.now + dt.timedelta(seconds=1), health=HEALTH)
        self.assertFalse(state["healthy"])
        self.assertTrue(state["stalled"])

    def test_health_overrides_a_numeric_progress_budget(self):
        rows = [self.fresh(outcome="measured", effects=[], metrics={"canary_ok": 1})]
        state = loop.compute_state(rows, 1, now=self.now, health=HEALTH)
        self.assertTrue(state["healthy"])
        self.assertFalse(state["stalled"])

    def test_metrics_do_not_count_as_progress_without_health(self):
        rows = [self.fresh(outcome="measured", effects=[], metrics={"canary_ok": 1})]
        state = loop.compute_state(rows, 3600, now=self.now)
        self.assertTrue(state["stalled"])
        self.assertNotIn("healthy", state)

    def test_tick_pass_does_not_escalate_and_fail_does(self):
        manifest = write_manifest(
            self.dir, progress_budget_seconds=None, health=HEALTH, loop="canary-test",
            ledger=str(self.ledger),
        )
        passed = echo_receipt_cmd(
            self.dir,
            [receipt_echo_line(outcome="measured", effects=[], metrics={"canary_ok": 1})],
            "pass.sh",
        )
        p1 = run_loop("tick", str(manifest), "--", *passed)
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertNotIn("LOOP_STALLED", p1.stdout)
        status = run_loop("status", str(manifest))
        record = json.loads(status.stdout.strip().splitlines()[0])
        self.assertTrue(record["healthy"])
        self.assertFalse(record["stalled"])

        failed = echo_receipt_cmd(
            self.dir,
            [receipt_echo_line(outcome="measured", effects=[], metrics={"canary_ok": 0})],
            "fail.sh",
        )
        p2 = run_loop("tick", str(manifest), "--", *failed)
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn("LOOP_STALLED", p2.stdout)
        self.assertIn("healthy=false", p2.stdout)
        self.assertIn("metric=canary_ok", p2.stdout)

    def test_correction_row_does_not_replace_the_health_sample(self):
        passed = self.fresh(outcome="measured", effects=[], metrics={"canary_ok": 1})
        later = (self.now + dt.timedelta(minutes=5)).isoformat(timespec="seconds")
        correction = receipt(
            outcome="no_op", run=later, effects=[],
            invalidates_effects=[{"run": passed["run"], "ref": "file:///old"}],
        )
        state = loop.compute_state(
            [passed, correction], None, now=self.now + dt.timedelta(minutes=5), health=HEALTH,
        )
        self.assertEqual(state["last_outcome"], "no_op")
        self.assertTrue(state["healthy"])
        self.assertFalse(state["stalled"])

        failed = self.fresh(outcome="measured", effects=[], metrics={"canary_ok": 0})
        state_fail = loop.compute_state(
            [failed, correction], None, now=self.now + dt.timedelta(minutes=5), health=HEALTH,
        )
        self.assertFalse(state_fail["healthy"])
        self.assertTrue(state_fail["stalled"])

    def test_failed_correction_does_not_hide_an_earlier_pass(self):
        manifest = write_manifest(
            self.dir, progress_budget_seconds=None, health=HEALTH, loop="canary-test",
            ledger=str(self.ledger),
        )
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        passed = receipt(outcome="measured", effects=[], metrics={"canary_ok": 1})
        self.ledger.write_text(loop.RECEIPT_PREFIX + json.dumps(passed) + "\n")
        correction = receipt_echo_line(
            outcome="no_op", effects=[],
            invalidates_effects=[{"run": passed["run"], "ref": "file:///old"}],
        )
        script = self.dir / "fail-correction.sh"
        script.write_text("#!/bin/sh\n" + correction + "\nexit 1\n")
        script.chmod(0o755)
        proc = run_loop("tick", str(manifest), "--", str(script))
        self.assertEqual(proc.returncode, 5, proc.stderr)
        status = json.loads(run_loop("status", str(manifest)).stdout.strip().splitlines()[0])
        self.assertEqual(status["last_outcome"], "infra_error")
        self.assertFalse(status["healthy"])
        self.assertTrue(status["stalled"])

        failing = self.fresh(
            outcome="measured", effects=[], metrics={"canary_ok": 0},
            invalidates_effects=[{"run": passed["run"], "ref": "file:///old"}],
        )
        direct = loop.compute_state(
            [passed, failing], None, now=self.now, health=HEALTH,
        )
        self.assertFalse(direct["healthy"])
        self.assertTrue(direct["stalled"])

    def test_invalid_latest_sample_does_not_fall_back_to_an_older_pass(self):
        manifest = write_manifest(
            self.dir, progress_budget_seconds=None, health=HEALTH, loop="canary-test",
            ledger=str(self.ledger),
        )
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        good = receipt(outcome="measured", effects=[], metrics={"canary_ok": 1})
        bad = receipt(
            outcome="measured", effects=[],
            metrics={"canary_ok": 0, "optional": None},
        )
        self.ledger.write_text(
            loop.RECEIPT_PREFIX + json.dumps(good) + "\n"
            + loop.RECEIPT_PREFIX + json.dumps(bad) + "\n"
        )
        proc = run_loop("status", str(manifest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        status = json.loads(proc.stdout.strip().splitlines()[0])
        self.assertEqual(status["corrupt_rows"], 1)
        self.assertFalse(status["healthy"])
        self.assertTrue(status["stalled"])

    def test_future_timestamp_does_not_mask_a_later_failure(self):
        tomorrow = (self.now + dt.timedelta(days=1)).isoformat(timespec="seconds")
        future_pass = receipt(outcome="measured", run=tomorrow, effects=[], metrics={"canary_ok": 1})
        current_fail = self.fresh(outcome="measured", effects=[], metrics={"canary_ok": 0})
        masked = loop.compute_state(
            [future_pass, current_fail], None, now=self.now, health=HEALTH,
        )
        self.assertFalse(masked["healthy"])
        self.assertTrue(masked["stalled"])
        lone = loop.compute_state([future_pass], None, now=self.now, health=HEALTH)
        self.assertFalse(lone["healthy"])
        self.assertTrue(lone["stalled"])
        skewed = receipt(
            outcome="measured", effects=[], metrics={"canary_ok": 1},
            run=(self.now + dt.timedelta(seconds=60)).isoformat(timespec="seconds"),
        )
        within = loop.compute_state([skewed], None, now=self.now, health=HEALTH)
        self.assertTrue(within["healthy"])
        self.assertFalse(within["stalled"])

    def test_nonfinite_metric_does_not_satisfy_slo(self):
        payload = json.dumps(receipt(outcome="measured", effects=[], metrics={"canary_ok": float("nan")}))
        parsed, problem = loop.validate_receipt(payload)
        self.assertIsNone(parsed)
        self.assertIn("finite", problem)
        _, errors = loop.load_manifest(write_manifest(
            self.dir, health={**HEALTH, "op": "ne", "threshold": float("inf")},
        ))
        self.assertTrue(any("health.threshold" in error for error in errors))
        nan_row = receipt(outcome="measured", effects=[], metrics={"canary_ok": float("nan")})
        state = loop.compute_state(
            [nan_row], None, now=self.now,
            health={**HEALTH, "op": "ne", "threshold": 0},
        )
        self.assertFalse(state["healthy"])
        self.assertTrue(state["stalled"])

    def _status_after(self, lines):
        manifest = write_manifest(
            self.dir, progress_budget_seconds=None, health=HEALTH, loop="canary-test",
            ledger=str(self.ledger),
        )
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_text("".join(line if line.endswith("\n") else line + "\n" for line in lines))
        proc = run_loop("status", str(manifest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[0])

    def test_correction_does_not_clear_an_invalid_metric_sample(self):
        passed = receipt(outcome="measured", effects=[], metrics={"canary_ok": 1})
        bad = receipt(
            outcome="measured", effects=[],
            metrics={"canary_ok": 0, "optional": None},
        )
        correction = receipt(
            outcome="no_op", effects=[],
            invalidates_effects=[{"run": passed["run"], "ref": "file:///old"}],
        )
        status = self._status_after([
            loop.RECEIPT_PREFIX + json.dumps(passed),
            loop.RECEIPT_PREFIX + json.dumps(bad),
            loop.RECEIPT_PREFIX + json.dumps(correction),
        ])
        self.assertEqual(status["corrupt_rows"], 1)
        self.assertFalse(status["healthy"])
        self.assertTrue(status["stalled"])

    def test_correction_does_not_clear_malformed_json(self):
        passed = receipt(outcome="measured", effects=[], metrics={"canary_ok": 1})
        correction = receipt(
            outcome="no_op", effects=[],
            invalidates_effects=[{"run": passed["run"], "ref": "file:///old"}],
        )
        status = self._status_after([
            loop.RECEIPT_PREFIX + json.dumps(passed),
            loop.RECEIPT_PREFIX + "{not-json",
            loop.RECEIPT_PREFIX + json.dumps(correction),
        ])
        self.assertEqual(status["corrupt_rows"], 1)
        self.assertFalse(status["healthy"])
        self.assertTrue(status["stalled"])

    def _health_manifest(self):
        return write_manifest(
            self.dir, progress_budget_seconds=None, health=HEALTH, loop="canary-test",
            ledger=str(self.ledger),
        )

    def _status_lines(self, manifest, lines):
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_text("".join(line if line.endswith("\n") else line + "\n" for line in lines))
        proc = run_loop("status", str(manifest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("TypeError", proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[0])

    def test_malformed_corrections_fail_closed_without_crashing(self):
        manifest = self._health_manifest()
        passed = receipt(outcome="measured", effects=[], metrics={"canary_ok": 1})
        prefix = loop.RECEIPT_PREFIX
        shapes = [
            receipt(outcome="no_op", effects=[], invalidates_effects=None),
            receipt(outcome="no_op", effects=[], invalidates_effects=[
                {"run": passed["run"], "ref": ["not-a-string"]},
            ]),
            receipt(outcome="no_op", effects=[], invalidates_effects=[None]),
        ]
        for bad in shapes:
            parsed, problem = loop.validate_receipt(json.dumps(bad))
            self.assertIsNone(parsed)
            self.assertIn("invalidates_effects", problem)
            status = self._status_lines(manifest, [
                prefix + json.dumps(passed),
                prefix + json.dumps(bad),
            ])
            self.assertEqual(status["corrupt_rows"], 1)
            self.assertFalse(status["healthy"])
            self.assertTrue(status["stalled"])

        script = self.dir / "bad-correction.sh"
        script.write_text(
            "#!/bin/sh\n" + receipt_echo_line(
                outcome="no_op", effects=[], invalidates_effects=None,
            ) + "\n"
        )
        script.chmod(0o755)
        self.ledger.write_text(prefix + json.dumps(passed) + "\n")
        proc = run_loop("tick", str(manifest), "--", str(script))
        self.assertEqual(proc.returncode, loop.EXIT_INFRA, proc.stderr)
        self.assertNotIn("TypeError", proc.stderr)
        status = json.loads(run_loop("status", str(manifest)).stdout.strip().splitlines()[0])
        self.assertFalse(status["healthy"])
        self.assertTrue(status["stalled"])

    def _arm_healthy(self):
        if self.ledger.exists():
            self.ledger.unlink()
        stall = self.ledger.with_name("receipts.stall.json")
        if stall.exists():
            stall.unlink()
        manifest = self._health_manifest()
        passed = echo_receipt_cmd(
            self.dir,
            [receipt_echo_line(outcome="measured", effects=[], metrics={"canary_ok": 1})],
            "arm-pass.sh",
        )
        proc = run_loop("tick", str(manifest), "--", *passed)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("LOOP_STALLED", proc.stdout)
        self.assertFalse(json.loads(stall.read_text())["stalled"])
        return manifest, stall

    def _assert_stall_transition(self, proc, manifest, stall, code):
        self.assertEqual(proc.returncode, code, proc.stderr)
        self.assertIn("LOOP_STALLED", proc.stdout)
        self.assertEqual(proc.stdout.count("LOOP_STALLED"), 1)
        self.assertTrue(json.loads(stall.read_text())["stalled"])
        status = json.loads(run_loop("status", str(manifest)).stdout.strip().splitlines()[0])
        self.assertTrue(status["stalled"])
        self.assertFalse(status["healthy"])

    def test_infra_failures_record_the_stall_transition(self):
        manifest, stall = self._arm_healthy()
        blocked = write_manifest(
            self.dir, progress_budget_seconds=None, health=HEALTH, loop="canary-test",
            ledger=str(self.ledger), requires=["definitely-not-on-path-binary"],
        )
        first = run_loop("tick", str(blocked), "--", "/bin/echo", "should-not-run")
        self._assert_stall_transition(first, blocked, stall, loop.EXIT_MISSING_BIN)
        second = run_loop("tick", str(blocked), "--", "/bin/echo", "should-not-run")
        self.assertEqual(second.returncode, loop.EXIT_MISSING_BIN)
        self.assertNotIn("LOOP_STALLED", second.stdout)

        manifest, stall = self._arm_healthy()
        missing = run_loop("tick", str(manifest), "--", str(self.dir / "no-such-command"))
        self._assert_stall_transition(missing, manifest, stall, loop.EXIT_INFRA)
        again = run_loop("tick", str(manifest), "--", str(self.dir / "no-such-command"))
        self.assertEqual(again.returncode, loop.EXIT_INFRA)
        self.assertNotIn("LOOP_STALLED", again.stdout)

        manifest, stall = self._arm_healthy()
        silent = script_cmd(self.dir, "#!/bin/sh\nexit 1\n", name="silent.sh")
        no_receipt = run_loop("tick", str(manifest), "--", *silent)
        self._assert_stall_transition(no_receipt, manifest, stall, loop.EXIT_INFRA)

        manifest, stall = self._arm_healthy()
        invalid = script_cmd(self.dir, "#!/bin/sh\necho 'LOOP_RECEIPT {not json'\n", name="bad.sh")
        bad = run_loop("tick", str(manifest), "--", *invalid)
        self._assert_stall_transition(bad, manifest, stall, loop.EXIT_INFRA)


class CorrectionEffectTests(unittest.TestCase):
    def test_correction_excludes_named_effect_and_keeps_history(self):
        run = "2026-10-13T12:31:27+00:00"
        original = receipt(
            outcome="acted", run=run,
            effects=[
                {"ref": "file:///bogus", "metric_before": 0, "metric_after": 7644},
                {"ref": "https://github.com/example/pull/1", "metric_before": 10, "metric_after": 2},
            ],
        )
        other = receipt(
            outcome="acted", run="2026-10-14T01:00:00+00:00",
            effects=[{"ref": "file:///bogus", "metric_before": 3, "metric_after": 1}],
        )
        before = json.dumps([original, other])
        correction = receipt(
            outcome="no_op", run="2026-10-14T11:42:14+00:00", effects=[],
            invalidates_effects=[{"run": run, "ref": "file:///bogus"}],
        )
        now = dt.datetime(2026, 10, 14, 12, 0, tzinfo=dt.timezone.utc)
        state = loop.compute_state([original, other, correction], 7 * 86400, now=now)
        self.assertEqual(json.dumps([original, other]), before)
        self.assertEqual(original["effects"][0]["ref"], "file:///bogus")
        # The named effect is gone; the other ref on that run, and the same
        # ref on a different run, still count.
        self.assertEqual(state["effects_7d"], 2)
        self.assertEqual(state["last_effect_at"], "2026-10-14T01:00:00+00:00")
        self.assertFalse(state["stalled"])

    def test_receipt_accepts_correction_shape(self):
        parsed, problem = loop.validate_receipt(json.dumps(receipt(
            outcome="no_op",
            invalidates_effects=[{"run": "2026-10-13T12:31:27+00:00", "ref": "file:///bogus"}],
        )))
        self.assertIsNone(problem)
        self.assertEqual(len(parsed["invalidates_effects"]), 1)


class RetiredLoopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = durable_tempdir()
        self.dir = pathlib.Path(self.tmp.name)
        self.ledger = self.dir / "ledger" / "receipts.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def _retired(self, **extra):
        return write_manifest(
            self.dir,
            loop="retired-loop",
            retired=True,
            retired_at="2026-10-14T01:07:39+07:00",
            health={
                "metric": "canary_ok",
                "op": "gte",
                "threshold": 1,
                "max_age_seconds": 3600,
            },
            **extra,
        )

    def test_status_retired_overrides_failing_health_sample(self):
        self.ledger.parent.mkdir(parents=True)
        row = receipt(outcome="measured", metrics={"canary_ok": 0})
        self.ledger.write_text(json.dumps(row) + "\n")
        proc = run_loop("status", str(self._retired()))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        record = json.loads(proc.stdout.strip())
        self.assertTrue(record["retired"])
        self.assertFalse(record["stalled"])
        self.assertIsNone(record["healthy"])
        self.assertEqual(record["last_outcome"], "measured")
        self.assertNotIn("LOOP_STALLED", proc.stdout + proc.stderr)

    def test_status_retired_empty_ledger_is_not_stalled(self):
        proc = run_loop("status", str(self._retired()))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        record = json.loads(proc.stdout.strip())
        self.assertTrue(record["retired"])
        self.assertFalse(record["stalled"])
        self.assertIsNone(record["healthy"])
        self.assertIsNone(record["last_run"])

    def test_tick_retired_refuses_without_running_or_escalating(self):
        marker = self.dir / "ran"
        proc = run_loop("tick", str(self._retired()), "--", "touch", str(marker))
        self.assertEqual(proc.returncode, loop.EXIT_MANIFEST)
        self.assertFalse(marker.exists())
        self.assertFalse(self.ledger.exists())
        self.assertIn("refusing to tick retired loop retired-loop", proc.stderr)
        self.assertIn("2026-10-14T01:07:39+07:00", proc.stderr)
        self.assertNotIn("LOOP_STALLED", proc.stdout + proc.stderr)
        self.assertNotIn("PATH=", proc.stderr)

    def test_tick_retired_ignores_manifest_command(self):
        marker = self.dir / "ran"
        proc = run_loop("tick", str(self._retired(command=["touch", str(marker)])))
        self.assertEqual(proc.returncode, loop.EXIT_MANIFEST)
        self.assertFalse(marker.exists())
        self.assertNotIn("LOOP_STALLED", proc.stdout + proc.stderr)

    def test_validate_rejects_non_boolean_retired(self):
        proc = run_loop("validate", str(write_manifest(self.dir, retired="yes")))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("retired: must be a boolean", proc.stderr)


class GoalFieldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = durable_tempdir()
        self.dir = pathlib.Path(self.tmp.name)
        self.ledger = self.dir / "ledger" / "receipts.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, rows):
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.write_text("".join(loop.RECEIPT_PREFIX + json.dumps(row) + "\n" for row in rows))

    def test_status_reports_latest_goal_and_newest_receipt_notes(self):
        now = dt.datetime.now(dt.timezone.utc)
        older = (now - dt.timedelta(days=9)).isoformat(timespec="seconds")
        week = (now - dt.timedelta(days=7, hours=1)).isoformat(timespec="seconds")
        recent = (now - dt.timedelta(days=1)).isoformat(timespec="seconds")
        newest = now.isoformat(timespec="seconds")
        self._write([
            receipt(run=older, outcome="measured", goal_value=10, reason="old"),
            receipt(run=week, outcome="measured", goal_value=8),
            receipt(run=recent, outcome="measured", goal_value=4, reason="not newest"),
            receipt(run=newest, outcome="no_op", reason="queue empty", waiting_on="PR https://github.com/example/repo/pull/9 review"),
        ])
        # Pin "now" by calling the helper directly, then confirm status carries the fields.
        fields = loop.goal_fields(loop.read_ledger(self.ledger)[0], now)
        self.assertEqual(fields["goal_value"], 4)
        self.assertEqual(fields["goal_value_7d_ago"], 8)
        self.assertEqual(fields["last_reason"], "queue empty")
        self.assertIn("pull/9", fields["waiting_on"])
        manifest = write_manifest(self.dir, goal_unit="minutes", goal_direction="down", ledger=str(self.ledger))
        proc = run_loop("status", str(manifest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        record = json.loads(proc.stdout.strip().splitlines()[0])
        self.assertEqual(record["goal_value"], 4)
        self.assertEqual(record["goal_value_7d_ago"], 8)
        self.assertEqual(record["last_reason"], "queue empty")
        self.assertEqual(record["waiting_on"], fields["waiting_on"])
        self.assertEqual(record["last_outcome"], "no_op")
        self.assertFalse(record["stalled"] is None)

    def test_status_nulls_when_no_receipt_carried_a_goal(self):
        self._write([receipt(outcome="no_op")])
        manifest = write_manifest(self.dir, ledger=str(self.ledger))
        proc = run_loop("status", str(manifest))
        record = json.loads(proc.stdout.strip().splitlines()[0])
        self.assertIsNone(record["goal_value"])
        self.assertIsNone(record["goal_value_at"])
        self.assertIsNone(record["goal_value_7d_ago"])
        self.assertIsNone(record["last_reason"])
        self.assertIsNone(record["waiting_on"])
        self.assertEqual(record["effects_7d"], 0)

    def test_validate_rejects_non_numeric_goal_and_overlong_notes(self):
        bad_value = self.dir / "bad-value.json"
        bad_value.write_text(json.dumps(receipt(goal_value="12")))
        proc = run_loop("validate", str(bad_value))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("goal_value must be a finite number", proc.stderr)
        parsed, problem = loop.validate_receipt(json.dumps(receipt(goal_value=True)))
        self.assertIsNone(parsed)
        self.assertIn("goal_value", problem)
        long_reason = self.dir / "long-reason.json"
        long_reason.write_text(json.dumps(receipt(reason="x" * 201)))
        proc = run_loop("validate", str(long_reason))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("reason must be at most 200", proc.stderr)
        parsed, problem = loop.validate_receipt(json.dumps(receipt(waiting_on="y" * 201)))
        self.assertIsNone(parsed)
        self.assertIn("waiting_on", problem)
        ok = self.dir / "ok-receipt.json"
        ok.write_text(json.dumps(receipt(goal_value=1.5, reason="x" * 200, waiting_on="queue empty")))
        proc = run_loop("validate", str(ok))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)

    def test_huge_integer_goal_does_not_crash(self):
        fixture = pathlib.Path(__file__).resolve().parent / "fixtures" / "loop" / "huge-goal-receipt.json"
        huge = json.loads(fixture.read_text(encoding="utf-8"))["goal_value"]
        self.assertEqual(huge, 10 ** 1000)
        self.assertTrue(loop._is_finite_number(huge))
        self.assertFalse(loop._is_finite_number(float("inf")))
        self.assertFalse(loop._is_finite_number(float("nan")))
        parsed, problem = loop.validate_receipt(fixture.read_text(encoding="utf-8"))
        self.assertIsNone(problem)
        self.assertEqual(parsed["goal_value"], huge)
        proc = run_loop("validate", str(fixture))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)

    def test_future_receipt_is_left_out_of_goal_status(self):
        fixture = pathlib.Path(__file__).resolve().parent / "fixtures" / "loop" / "future-goal-receipts.json"
        spec = json.loads(fixture.read_text(encoding="utf-8"))
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        rows = []
        for item in spec:
            at = (now + dt.timedelta(seconds=item["offset_seconds"])).isoformat(timespec="seconds")
            rows.append(receipt(
                run=at, outcome="no_op", goal_value=item["goal_value"],
                reason=item["reason"], waiting_on=item["waiting_on"],
            ))
        self._write(rows)
        fields = loop.goal_fields(loop.read_ledger(self.ledger)[0], now)
        self.assertEqual(fields["goal_value"], 7)
        self.assertEqual(fields["last_reason"], "slightly ahead")
        self.assertEqual(fields["waiting_on"], "still valid")
        manifest = write_manifest(self.dir, ledger=str(self.ledger))
        proc = run_loop("status", str(manifest))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        record = json.loads(proc.stdout.strip().splitlines()[0])
        self.assertEqual(record["goal_value"], 7)
        self.assertEqual(record["last_reason"], "slightly ahead")
        self.assertEqual(record["waiting_on"], "still valid")
        self.assertNotEqual(record["goal_value"], 999)
        only_future = [receipt(
            run=(now + dt.timedelta(seconds=3600)).isoformat(timespec="seconds"),
            outcome="measured", goal_value=10 ** 1000, reason="from the future", waiting_on="ignore me",
        )]
        fields = loop.goal_fields(only_future, now)
        self.assertIsNone(fields["goal_value"])
        self.assertIsNone(fields["last_reason"])
        self.assertIsNone(fields["waiting_on"])

    def test_validate_rejects_bad_goal_direction(self):
        proc = run_loop("validate", str(write_manifest(self.dir, goal_direction="sideways")))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("goal_direction: must be up or down", proc.stderr)
        proc = run_loop("validate", str(write_manifest(self.dir, goal_unit="  ", goal_direction="up")))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("goal_unit", proc.stderr)
        proc = run_loop("validate", str(write_manifest(self.dir, goal_unit="GiB", goal_direction="down")))
        self.assertEqual(proc.returncode, 0, proc.stderr)


class CliHelpAndUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = durable_tempdir()
        self.dir = pathlib.Path(self.tmp.name)
        self.marker = self.dir / "ran"
        self.cmd = script_cmd(
            self.dir,
            f"#!/bin/sh\necho \"$@\" > {self.marker}\n" + receipt_echo_line() + "\n",
        )
        self.manifest = str(write_manifest(self.dir, command=self.cmd))

    def tearDown(self):
        self.tmp.cleanup()

    def assert_nothing_ran(self):
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.dir / "ledger").exists())

    def assert_usage_error(self, proc, token, next_command):
        self.assertEqual(proc.returncode, loop.EXIT_MANIFEST)
        self.assertEqual(proc.stdout, "")
        self.assertLessEqual(len(proc.stderr.encode()), 300)
        self.assertEqual(len(proc.stderr.splitlines()), 1)
        error = json.loads(proc.stderr)
        self.assertEqual(set(error), {"code", "message", "retryable", "write_sent", "next"})
        self.assertIn(token, error["message"])
        self.assertEqual(error["next"], next_command)
        self.assertFalse(error["retryable"])
        self.assertFalse(error["write_sent"])
        self.assert_nothing_ran()

    def test_root_help(self):
        for args in (["--help"], ["-h"], ["help"], ["help", "--help"]):
            with self.subTest(args=args):
                proc = run_loop(*args)
                self.assertEqual((proc.returncode, proc.stderr), (0, ""))
                self.assertEqual(proc.stdout, loop.HELP[""])
        self.assertLessEqual(len(proc.stdout.encode()), 2048)
        for code in (0, 1, loop.EXIT_INFRA, loop.EXIT_MISSING_BIN, loop.EXIT_MANIFEST):
            self.assertRegex(proc.stdout, rf"(?m)^  {code}  ")

    def test_subcommand_help(self):
        for name in ("tick", "status", "validate"):
            for args in ([name, "--help"], [name, "-h"], ["help", name],
                         [name, self.manifest, "--help"]):
                with self.subTest(args=args):
                    proc = run_loop(*args)
                    self.assertEqual((proc.returncode, proc.stderr), (0, ""))
                    self.assertTrue(proc.stdout.startswith(f"Usage: loop {name} "))
                    self.assertLessEqual(len(proc.stdout.encode()), 1536)
        self.assert_nothing_ran()

    def test_unknown_command(self):
        self.assert_usage_error(run_loop("bogus"), "bogus", "loop --help")
        self.assert_usage_error(run_loop("help", "bogus"), "bogus", "loop --help")
        self.assert_usage_error(run_loop("--bogus"), "unknown flag: --bogus", "loop --help")

    def test_error_is_bounded_for_hostile_tokens(self):
        for char in ("x", "\n", '"', "\\", "\U0001f600"):
            with self.subTest(char=char):
                self.assert_usage_error(run_loop(char * 500), "unknown command", "loop --help")

    def test_unknown_flag_never_runs(self):
        for name in ("tick", "status", "validate"):
            for args in ([name, "--bogus", self.manifest], [name, self.manifest, "--bogus"]):
                with self.subTest(args=args):
                    self.assert_usage_error(run_loop(*args), "--bogus", f"loop {name} --help")
        self.assert_usage_error(run_loop("tick", self.manifest, "--json"), "--json", "loop tick --help")
        self.assert_usage_error(run_loop("--json", "tick", self.manifest), "--json", "loop tick --help")

    def test_missing_arguments(self):
        for name in ("tick", "status", "validate"):
            self.assert_usage_error(run_loop(name), name, f"loop {name} --help")

    def test_status_json_flag_in_any_position(self):
        plain = run_loop("status", self.manifest)
        self.assertEqual(json.loads(plain.stdout)["loop"], "test-loop")
        for args in (["status", "--json", self.manifest], ["status", self.manifest, "--json"],
                     ["--json", "status", self.manifest]):
            with self.subTest(args=args):
                proc = run_loop(*args)
                self.assertEqual((proc.returncode, proc.stdout), (0, plain.stdout))
        self.assert_nothing_ran()

    def test_validate_json(self):
        bad = self.dir / "bad.json"
        bad.write_text(json.dumps({"schema_version": 1}))
        proc = run_loop("validate", self.manifest, str(bad), "--json")
        self.assertEqual((proc.returncode, proc.stderr), (1, ""))
        good_row, bad_row = map(json.loads, proc.stdout.splitlines())
        self.assertEqual(good_row, {"path": self.manifest, "ok": True})
        self.assertFalse(bad_row["ok"])
        self.assertTrue(bad_row["errors"])

    def test_tick_leaves_child_flags_alone(self):
        for separator in (["--"], []):
            with self.subTest(separator=separator):
                proc = run_loop("tick", self.manifest, *separator, *self.cmd, "--help", "--json")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.marker.read_text(), "--help --json\n")
                self.assertTrue(proc.stdout.startswith(loop.RECEIPT_PREFIX))


if __name__ == "__main__":
    unittest.main()
