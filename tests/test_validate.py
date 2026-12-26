from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest


ROOT = pathlib.Path(__file__).resolve().parent.parent
VALIDATOR = ROOT / "scripts" / "validate.py"
INITIALIZER = ROOT / "scripts" / "init-ecosystem.sh"
INSTALL_AVO = ROOT / "scripts" / "install-avo-lite.sh"
BRIDGE = ROOT / "scripts" / "avo-to-event.py"


class ValidateTests(unittest.TestCase):
    def initialized(self, root: pathlib.Path) -> pathlib.Path:
        target = root / "example-system"
        subprocess.check_call([str(INITIALIZER), str(target), "example-system"])
        ecosystem_path = target / "ecosystem.json"
        ecosystem = json.loads(ecosystem_path.read_text(encoding="utf-8"))
        ecosystem["owner"] = "test-owner"
        ecosystem["state"]["offsite_backup"] = "test-backup"
        ecosystem["health"]["deadman"] = "test-external-deadman"
        ecosystem_path.write_text(json.dumps(ecosystem, indent=2) + "\n", encoding="utf-8")
        return target

    def run_validator(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(VALIDATOR), *args],
            text=True, encoding="utf-8", capture_output=True, env=env,
        )

    def test_initialized_scaffold_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            result = self.run_validator(str(target))
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_duplicate_role_state_root_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            path = target / "ecosystem.json"
            data = json.loads(path.read_text())
            data["roles"]["builder"]["state_root"] = data["roles"]["observer"]["state_root"]
            path.write_text(json.dumps(data))
            result = subprocess.run([sys.executable, str(VALIDATOR), str(target)], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("share state_root", result.stderr)

    def test_accepted_event_without_correctness_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            event_path = target / "events.jsonl"
            event = json.loads(event_path.read_text())
            event.update({"event_id": "accepted-0001", "type": "candidate_accepted", "candidate_id": "candidate-1"})
            event["result"].update({"correct": False, "objective": 10})
            event_path.write_text(json.dumps(event) + "\n")
            result = subprocess.run([sys.executable, str(VALIDATOR), str(target)], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("accepted candidate must be correct", result.stderr)

    def test_schema_required_fields_and_enums_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            path = target / "ecosystem.json"
            data = json.loads(path.read_text())
            del data["owner"]
            data["loops"][0]["mode"] = "anything-goes"
            data["loops"][0]["budgets"]["max_cost_per_day"] = -1
            path.write_text(json.dumps(data))
            result = subprocess.run([sys.executable, str(VALIDATOR), str(target)], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("missing required field owner", result.stderr)
            self.assertIn("invalid value 'anything-goes'", result.stderr)
            self.assertIn("must be >= 0", result.stderr)

    def test_event_schema_required_fields_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            event_path = target / "events.jsonl"
            event = json.loads(event_path.read_text())
            del event["actor"]
            del event["authority"]
            event_path.write_text(json.dumps(event) + "\n")
            result = subprocess.run([sys.executable, str(VALIDATOR), str(target)], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("missing required field actor", result.stderr)
            self.assertIn("missing required field authority", result.stderr)

    def test_discover_accept_may_have_null_objective(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            manifest_path = target / "ecosystem.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["loops"][0]["mode"] = "discover"
            manifest_path.write_text(json.dumps(manifest))
            event_path = target / "events.jsonl"
            event = json.loads(event_path.read_text())
            event.update({"event_id": "accepted-0002", "type": "candidate_accepted", "candidate_id": "candidate-1"})
            event["result"].update({"correct": True, "objective": None})
            event_path.write_text(json.dumps(event) + "\n")
            result = subprocess.run([sys.executable, str(VALIDATOR), str(target)], text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_local_profile_does_not_require_offsite_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = pathlib.Path(tmp) / "local-system"
            subprocess.check_call([str(INITIALIZER), str(target), "local-system", "local"])
            ecosystem_path = target / "ecosystem.json"
            ecosystem = json.loads(ecosystem_path.read_text())
            ecosystem["owner"] = "test-owner"
            ecosystem_path.write_text(json.dumps(ecosystem, indent=2) + "\n")
            result = subprocess.run([sys.executable, str(VALIDATOR), str(target), "--allow-placeholders"], text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertTrue((target / "MISSION.md").exists())

    def test_live_loop_without_progress_budget_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            path = target / "ecosystem.json"
            data = json.loads(path.read_text())
            data["profile"] = "live"
            del data["loops"][0]["progress_budget_seconds"]
            path.write_text(json.dumps(data))
            result = subprocess.run([sys.executable, str(VALIDATOR), str(target)], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("progress_budget_seconds", result.stderr)

    def test_human_decision_event_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            event_path = target / "events.jsonl"
            event = json.loads(event_path.read_text())
            event.update({"event_id": "decision-0001", "type": "human_decision_recorded",
                          "candidate_id": "candidate-1", "idempotency_key": "decision:candidate-1"})
            event["authority"].update({"level": "publish", "decision": "approved_by_human", "approver": "reviewer"})
            event["result"].update({"reason": "approved with edits"})
            event_path.write_text(json.dumps(event) + "\n")
            result = subprocess.run([sys.executable, str(VALIDATOR), str(target)], text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_avo_bridge_emits_valid_idempotent_accept_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            target = self.initialized(base)
            avo = base / "avo"
            run = avo / "runs" / "000001"
            run.mkdir(parents=True)
            (run / "score.json").write_text(json.dumps({"correct": True, "objective": 1, "metrics": {}}))
            (run / "diff.patch").write_text("patch")
            ledger = avo / "ledger.jsonl"
            ledger.write_text(json.dumps({
                "tick": 1, "action": "accept", "correct": True, "objective": 1,
                "note": "improved", "parent": "base123", "commit": "commit456",
                "diff_hash": "abc123", "metrics": {}, "run_dir": "runs/000001"
            }) + "\n")
            output = target / "events.jsonl"
            subprocess.check_call([
                sys.executable, str(BRIDGE), "--ledger", str(ledger),
                "--ecosystem", str(target / "ecosystem.json"), "--loop", "improve",
                "--evaluator-revision", "eval-v1", "--output", str(output),
            ])
            event = json.loads(output.read_text())
            self.assertEqual(event["type"], "candidate_accepted")
            self.assertEqual(event["lineage"]["accepted_revision"], "commit456")
            self.assertEqual(event["lineage"]["evaluator_revision"], "eval-v1")
            result = subprocess.run([sys.executable, str(VALIDATOR), str(target)], text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_templates_validate_with_allow_placeholders(self) -> None:
        templates = ROOT / "templates"
        result = subprocess.run(
            [sys.executable, str(VALIDATOR), str(templates), "--allow-placeholders"],
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_avo_bridge_maps_error_to_candidate_failed_and_keeps_ledger_ts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            target = self.initialized(base)
            avo = base / "avo"
            run = avo / "runs" / "000002"
            run.mkdir(parents=True)
            (run / "score.json").write_text("{}")
            ledger = avo / "ledger.jsonl"
            ledger.write_text(json.dumps({
                "tick": 2, "action": "error", "ts": "2026-02-03T04:05:06Z",
                "note": "scorer timeout", "parent": "base123",
                "diff_hash": "def456", "metrics": {}, "run_dir": "runs/000002",
            }) + "\n")
            output = target / "bridged.jsonl"
            subprocess.check_call([
                sys.executable, str(BRIDGE), "--ledger", str(ledger),
                "--ecosystem", str(target / "ecosystem.json"), "--loop", "improve",
                "--evaluator-revision", "eval-v1", "--output", str(output),
            ])
            event = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(event["type"], "candidate_failed")
            self.assertEqual(event["result"]["status"], "failed")
            self.assertEqual(event["occurred_at"], "2026-02-03T04:05:06Z")

    def test_validator_handles_utf8_under_c_locale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            eco_path = target / "ecosystem.json"
            eco = json.loads(eco_path.read_text(encoding="utf-8"))
            eco["description"] = "UTF-8 — café loop"
            eco_path.write_text(json.dumps(eco, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            env = dict(os.environ, LC_ALL="C", PYTHONUTF8="0")
            result = self.run_validator(str(target), env=env)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_validator_rejects_invalid_utf8_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            (target / "events.jsonl").write_bytes(b"\xff\xfe\n")
            result = self.run_validator(str(target))
            self.assertEqual(result.returncode, 1)
            self.assertIn("cannot read events.jsonl", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_schema_const_rejects_boolean_for_integer_and_vice_versa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            eco_path = target / "ecosystem.json"
            eco = json.loads(eco_path.read_text(encoding="utf-8"))
            eco["schema_version"] = True
            eco_path.write_text(json.dumps(eco), encoding="utf-8")
            pol_path = target / "policy.json"
            pol = json.loads(pol_path.read_text(encoding="utf-8"))
            pol["policy_change"]["requires_human_review"] = 1
            pol_path.write_text(json.dumps(pol), encoding="utf-8")
            result = self.run_validator(str(target))
            self.assertEqual(result.returncode, 1)
            self.assertIn("ecosystem.json.schema_version: must equal 1", result.stderr)
            self.assertIn("policy.json.policy_change.requires_human_review: must equal True", result.stderr)

    def test_malformed_types_and_huge_int_do_not_crash_validator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            eco_path = target / "ecosystem.json"
            eco = json.loads(eco_path.read_text(encoding="utf-8"))
            eco["state"] = None
            eco["loops"][0]["schedule"]["max_concurrency"] = "bad"
            eco["loops"][0]["evaluator"]["minimum_samples"] = True
            eco["loops"][0]["sensors"] = None
            eco_path.write_text(json.dumps(eco), encoding="utf-8")
            pol_path = target / "policy.json"
            pol = json.loads(pol_path.read_text(encoding="utf-8"))
            pol["human_only"] = [{"nested": 1}]
            pol["policy_change"] = None
            pol_path.write_text(json.dumps(pol), encoding="utf-8")
            event_path = target / "events.jsonl"
            event = json.loads(event_path.read_text(encoding="utf-8"))
            event["type"] = ["unhashable"]
            event["loop"] = ["unhashable"]
            event["actor"]["role"] = ["unhashable"]
            event_path.write_text(json.dumps(event) + "\n", encoding="utf-8")
            result = self.run_validator(str(target))
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("Traceback", result.stderr)

            # Huge integer objective must not trigger float OverflowError.
            target2 = self.initialized(pathlib.Path(tmp) / "huge")
            ev2_path = target2 / "events.jsonl"
            ev2 = json.loads(ev2_path.read_text(encoding="utf-8"))
            ev2.update({"event_id": "accepted-huge", "type": "candidate_accepted", "candidate_id": "c1"})
            ev2["result"].update({"correct": True, "objective": 10 ** 1000})
            ev2_path.write_text(json.dumps(ev2) + "\n", encoding="utf-8")
            res2 = self.run_validator(str(target2))
            self.assertEqual(res2.returncode, 0, res2.stderr + res2.stdout)

    def test_avo_bridge_rejects_traversal_symlinks_and_bad_ticks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            target = self.initialized(base)
            avo = base / "avo"
            run = avo / "runs" / "000001"
            run.mkdir(parents=True)
            outside = base / "secret.json"
            outside.write_text('{"secret": true}\n', encoding="utf-8")
            (run / "score.json").symlink_to(outside)

            for label, row in (
                ("escape", {"tick": 1, "action": "accept", "run_dir": "../outside"}),
                ("absolute", {"tick": 1, "action": "accept", "run_dir": str(base)}),
                ("symlink", {"tick": 1, "action": "accept", "run_dir": "runs/000001"}),
                ("bool-tick", {"tick": True, "action": "accept"}),
            ):
                with self.subTest(label=label):
                    ledger = avo / f"{label}.jsonl"
                    ledger.write_text(json.dumps(row) + "\n", encoding="utf-8")
                    out = target / f"{label}.out.jsonl"
                    proc = subprocess.run(
                        [
                            sys.executable, str(BRIDGE), "--ledger", str(ledger),
                            "--ecosystem", str(target / "ecosystem.json"), "--loop", "improve",
                            "--evaluator-revision", "eval-v1", "--output", str(out),
                        ],
                        text=True, encoding="utf-8", capture_output=True,
                    )
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertFalse(out.exists())

    def test_avo_bridge_handles_utf8_under_c_locale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            target = self.initialized(base)
            avo = base / "avo"
            avo.mkdir()
            ledger = avo / "ledger.jsonl"
            ledger.write_text(json.dumps({
                "tick": 1, "action": "accept", "correct": True, "objective": 2,
                "note": "café — faster", "diff_hash": "aaa111", "metrics": {},
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            out = target / "utf8.jsonl"
            env = dict(os.environ, LC_ALL="C", PYTHONUTF8="0")
            proc = subprocess.run(
                [
                    sys.executable, str(BRIDGE), "--ledger", str(ledger),
                    "--ecosystem", str(target / "ecosystem.json"), "--loop", "improve",
                    "--evaluator-revision", "eval-v1", "--output", str(out),
                ],
                text=True, encoding="utf-8", capture_output=True, env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            event = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(event["result"]["reason"], "café — faster")

    def test_init_ecosystem_rejects_multiline_name_and_file_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            bad = subprocess.run(
                [str(INITIALIZER), str(root / "eco"), "good-name\ninjected"],
                text=True, encoding="utf-8", capture_output=True,
            )
            self.assertEqual(bad.returncode, 2)
            file_target = root / "not-a-dir"
            file_target.write_text("occupied", encoding="utf-8")
            bad_target = subprocess.run(
                [str(INITIALIZER), str(file_target), "good-name"],
                text=True, encoding="utf-8", capture_output=True,
            )
            self.assertEqual(bad_target.returncode, 1)
            self.assertIn("non-directory", bad_target.stderr)

            # Trailing slash on a symlink target must still be refused.
            real_dir = root / "real-dir"
            real_dir.mkdir()
            sym = root / "sym-dir"
            sym.symlink_to(real_dir)
            sym_res = subprocess.run(
                [str(INITIALIZER), str(sym) + "/", "good-name"],
                text=True, encoding="utf-8", capture_output=True,
            )
            self.assertEqual(sym_res.returncode, 1)
            self.assertIn("symlink", sym_res.stderr)

            # Non-empty directory with only a hidden file must be refused.
            hidden_dir = root / "hidden-dir"
            hidden_dir.mkdir()
            (hidden_dir / ".keep").write_text("", encoding="utf-8")
            nonempty_res = subprocess.run(
                [str(INITIALIZER), str(hidden_dir), "good-name"],
                text=True, encoding="utf-8", capture_output=True,
            )
            self.assertEqual(nonempty_res.returncode, 1)
            self.assertIn("non-empty", nonempty_res.stderr)

    def test_validator_checks_driver_role_overflow_ts_nul_event_store_and_u2028(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            eco_path = target / "ecosystem.json"
            eco = json.loads(eco_path.read_text(encoding="utf-8"))
            eco["loops"][0]["driver"]["role"] = "ghost-role"
            eco_path.write_text(json.dumps(eco), encoding="utf-8")
            res = self.run_validator(str(target))
            self.assertEqual(res.returncode, 1)
            self.assertIn("unknown role 'ghost-role'", res.stderr)

            # Fix driver role; test U+2028 in event reason validates cleanly.
            eco["loops"][0]["driver"]["role"] = "builder"
            eco_path.write_text(json.dumps(eco), encoding="utf-8")
            ev_path = target / "events.jsonl"
            ev = json.loads(ev_path.read_text(encoding="utf-8"))
            ev["result"]["reason"] = "line1\u2028line2"
            ev_path.write_text(json.dumps(ev, ensure_ascii=False) + "\n", encoding="utf-8")
            ok_res = self.run_validator(str(target))
            self.assertEqual(ok_res.returncode, 0, ok_res.stderr)

            # Overflowing datetime offset rejected cleanly.
            ev["occurred_at"] = "9999-12-31T23:59:59-05:00"
            ev_path.write_text(json.dumps(ev) + "\n", encoding="utf-8")
            ov_res = self.run_validator(str(target))
            self.assertEqual(ov_res.returncode, 1)
            self.assertNotIn("Traceback", ov_res.stderr)

            # NUL byte in state.event_store rejected without traceback.
            eco["state"]["event_store"] = "bad\x00.jsonl"
            eco_path.write_text(json.dumps(eco), encoding="utf-8")
            nul_res = self.run_validator(str(target))
            self.assertEqual(nul_res.returncode, 1)
            self.assertNotIn("Traceback", nul_res.stderr)

    def test_avo_bridge_rejects_bad_fields_and_handles_u2028(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            target = self.initialized(base)
            avo = base / "avo"
            avo.mkdir()
            for label, row in (
                ("nan-obj", {"tick": 1, "action": "accept", "objective": float("nan"), "correct": True}),
                ("bad-ts", {"tick": 1, "action": "accept", "ts": "9999-12-31T23:59:59-05:00"}),
                ("dict-diff", {"tick": 1, "action": "accept", "diff_hash": {"a": 1}}),
                ("bad-correct", {"tick": 1, "action": "accept", "correct": "yes"}),
            ):
                with self.subTest(label=label):
                    ledger = avo / f"{label}.jsonl"
                    ledger.write_text(json.dumps(row) + "\n", encoding="utf-8")
                    out = target / f"{label}.jsonl"
                    proc = subprocess.run(
                        [
                            sys.executable, str(BRIDGE), "--ledger", str(ledger),
                            "--ecosystem", str(target / "ecosystem.json"), "--loop", "improve",
                            "--evaluator-revision", "eval-v1", "--output", str(out),
                        ],
                        text=True, encoding="utf-8", capture_output=True,
                    )
                    self.assertEqual(proc.returncode, 2)
                    self.assertNotIn("Traceback", proc.stderr)
                    self.assertFalse(out.exists())

            u2028_ledger = avo / "u2028.jsonl"
            u2028_ledger.write_text(json.dumps({
                "tick": 1, "action": "accept", "correct": True, "objective": 2,
                "note": "a\u2028b", "diff_hash": "abc123", "metrics": {},
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            u2028_out = target / "u2028.jsonl"
            ok = subprocess.run(
                [
                    sys.executable, str(BRIDGE), "--ledger", str(u2028_ledger),
                    "--ecosystem", str(target / "ecosystem.json"), "--loop", "improve",
                    "--evaluator-revision", "eval-v1", "--output", str(u2028_out),
                ],
                text=True, encoding="utf-8", capture_output=True,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(json.loads(u2028_out.read_text(encoding="utf-8"))["result"]["reason"], "a\u2028b")

    def test_generated_stubs_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = self.initialized(pathlib.Path(tmp))
            for rel in (
                "sensors/collect.sh",
                "adapters/agent.sh",
                "promotion/reconcile.sh",
                "promotion/rollback.sh",
                "health/export.sh",
            ):
                with self.subTest(stub=rel):
                    proc = subprocess.run(
                        [str(target / rel)],
                        text=True, encoding="utf-8", capture_output=True,
                    )
                    self.assertEqual(proc.returncode, 2)
                    if rel == "health/export.sh":
                        payload = json.loads(proc.stdout)
                        self.assertEqual(payload["status"], "unconfigured")

    def test_install_avo_lite_sh_local_repo_and_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            src = root / "avo-src"
            src.mkdir()
            (src / "README.md").write_text("# AVO-lite\n", encoding="utf-8")
            home = root / "home"
            home.mkdir()
            git_env = dict(os.environ, HOME=str(home), GIT_CONFIG_NOSYSTEM="1")
            subprocess.run(["git", "init", "-b", "main", str(src)], check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "-C", str(src), "config", "user.email", "t@example.com"], check=True, env=git_env)
            subprocess.run(["git", "-C", str(src), "config", "user.name", "T"], check=True, env=git_env)
            subprocess.run(["git", "-C", str(src), "add", "."], check=True, env=git_env)
            subprocess.run(["git", "-C", str(src), "commit", "-m", "init"], check=True, capture_output=True, env=git_env)
            sha = subprocess.check_output(["git", "-C", str(src), "rev-parse", "HEAD"], text=True, env=git_env).strip()

            base = root / "installs"
            base.mkdir()
            dest = base / "avo-pinned"
            ok = subprocess.run(
                ["sh", str(INSTALL_AVO), "--repo", src.as_uri(), "--ref", sha.upper(), "--prefix", str(dest)],
                text=True, encoding="utf-8", capture_output=True, env=git_env,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual([p.name for p in base.iterdir()], ["avo-pinned"])
            self.assertIn(sha, ok.stdout)

            # Reject dangling symlink with trailing slash, refspec ':', and ext:: repo.
            dangling = base / "dangling"
            dangling.symlink_to(root / "missing")
            bad_sym = subprocess.run(
                ["sh", str(INSTALL_AVO), "--repo", src.as_uri(), "--prefix", str(dangling) + "/"],
                text=True, encoding="utf-8", capture_output=True, env=git_env,
            )
            self.assertEqual(bad_sym.returncode, 1)

            bad_ref = subprocess.run(
                ["sh", str(INSTALL_AVO), "--repo", src.as_uri(), "--ref", "main:refs/heads/x",
                 "--prefix", str(base / "badref")],
                text=True, encoding="utf-8", capture_output=True, env=git_env,
            )
            self.assertEqual(bad_ref.returncode, 2)

            bad_repo = subprocess.run(
                ["sh", str(INSTALL_AVO), "--repo", "ext::sh -c false", "--prefix", str(base / "badrepo")],
                text=True, encoding="utf-8", capture_output=True, env=git_env,
            )
            self.assertEqual(bad_repo.returncode, 2)


if __name__ == "__main__":
    unittest.main()
