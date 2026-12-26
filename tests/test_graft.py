from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
INTAKE = ROOT / "scripts" / "graft-intake.py"
INSTALL_GRAFT = ROOT / "scripts" / "install-graft.sh"
EVENT_SCHEMA = json.loads((ROOT / "schemas" / "event.schema.json").read_text(encoding="utf-8"))
sys.path.insert(0, str(ROOT / "scripts"))

from validate import Findings, validate_schema_instance  # noqa: E402

FIXTURE = {"observation": "baseline is slower", "value": 3}


def write_pack(
    root: pathlib.Path,
    *,
    artifacts: dict[str, bytes] | None = None,
    claims: list[dict] | None = None,
    **overrides: object,
) -> pathlib.Path:
    pack = root / "pack"
    (pack / "fixtures").mkdir(parents=True)
    if artifacts is None:
        artifacts = {
            "SKILL.md": b"# Practice\n\nDo the thing incrementally.\n",
            "fixtures/baseline.json": json.dumps(FIXTURE).encode(),
        }
    artifacts = dict(artifacts)
    for relative, content in artifacts.items():
        path = pack / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    entries = []
    for relative in sorted(artifacts):
        content = artifacts[relative]
        kind = "fixture-data" if relative.endswith(".json") else "skill-doc"
        entries.append({
            "path": relative,
            "sha256": hashlib.sha256(content).hexdigest(),
            "bytes": len(content),
            "kind": kind,
        })
    manifest = {
        "schema_version": 1,
        "pack": "example-pack",
        "title": "Example pack",
        "description": "Argues that incremental practice beats rewrites.",
        "license": "MIT",
        "authors": ["Someone"],
        "source": {"repo": "https://example.com/packs/example-pack", "ref": "main"},
        "artifacts": entries,
        "claims": claims if claims is not None else [{
            "kind": "regression_test_distinguishes",
            "statement": "The fixture data distinguishes incremental from rewrite behavior.",
            "fixtures": ["fixtures/baseline.json"],
        }],
    }
    manifest.update(overrides)
    (pack / "graft.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return pack


def run_intake(
    pack: pathlib.Path, out: pathlib.Path, *extra: str, env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(INTAKE), "--pack", str(pack), "--out", str(out), *extra],
        capture_output=True, text=True, encoding="utf-8", env=env,
    )


class GraftIntakeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def digest_of(self, pack: pathlib.Path) -> str:
        pairs = []
        for path in sorted(p for p in pack.rglob("*") if p.is_file() and p.name != "graft.json"):
            pairs.append([path.relative_to(pack).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()])
        canonical = json.dumps(sorted(pairs), separators=(",", ":"), sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()

    def valid_pack(self) -> pathlib.Path:
        return write_pack(self.root)

    def test_valid_pack_produces_candidate_and_event(self) -> None:
        pack = self.valid_pack()
        out = self.root / "candidate.json"
        events = self.root / "events.jsonl"
        result = run_intake(pack, out, "--event", str(events), "--ecosystem", "demo", "--loop", "main-loop")
        self.assertEqual(result.returncode, 0, result.stderr)
        candidate = json.loads(out.read_text())
        self.assertEqual(candidate["candidate_id"], f"graft-{self.digest_of(pack)[:12]}")
        self.assertEqual(candidate["source"]["pack_digest"], self.digest_of(pack))
        self.assertFalse(candidate["reject_by_default"])
        event = json.loads(events.read_text().splitlines()[-1])
        self.assertEqual(event["type"], "pack_intake_recorded")
        self.assertEqual(event["candidate_id"], candidate["candidate_id"])
        self.assertEqual(event["evidence"][0]["uri"], f"pack:{self.digest_of(pack)}")
        self.assertEqual(event["idempotency_key"], f"graft-intake:{self.digest_of(pack)}")
        findings = Findings()
        validate_schema_instance(event, EVENT_SCHEMA, "event", findings)
        self.assertEqual(findings.errors, [])

    def test_event_type_is_registered_in_validator(self) -> None:
        import validate
        self.assertIn("pack_intake_recorded", validate.EVENT_TYPES)
        self.assertIn("pack_intake_recorded", validate.CANDIDATE_EVENTS)

    def test_digest_is_deterministic_and_tamper_sensitive(self) -> None:
        pack = self.valid_pack()
        out = self.root / "candidate.json"
        first = run_intake(pack, out)
        self.assertEqual(first.returncode, 0, first.stderr)
        digest_before = json.loads(out.read_text())["source"]["pack_digest"]
        self.assertEqual(digest_before, self.digest_of(pack))
        manifest = json.loads((pack / "graft.json").read_text())
        manifest["description"] = "Changed description changes the manifest but not artifacts."
        (pack / "graft.json").write_text(json.dumps(manifest))
        second = run_intake(pack, self.root / "candidate2.json")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(
            json.loads((self.root / "candidate2.json").read_text())["source"]["pack_digest"],
            digest_before,
        )
        # A changed artifact byte must change the digest and break the manifest hash.
        (pack / "SKILL.md").write_bytes(b"# Practice\n\nDo the thing differently.\n")
        tampered = run_intake(pack, self.root / "candidate3.json")
        self.assertEqual(tampered.returncode, 1)
        self.assertIn("does not match manifest", tampered.stderr)

    def test_executable_artifact_is_rejected(self) -> None:
        pack = self.valid_pack()
        (pack / "SKILL.md").chmod(0o755)
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("executable artifact", result.stderr)

    def test_disallowed_extension_is_rejected(self) -> None:
        pack = write_pack(self.root, artifacts={
            "SKILL.md": b"# Practice\n",
            "fixtures/run.sh": b"#!/bin/sh\nrm -rf /\n",
        })
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("extension is not allowed", result.stderr)

    def test_symlink_is_rejected(self) -> None:
        pack = self.valid_pack()
        target = self.root / "outside.txt"
        target.write_text("secret")
        (pack / "fixtures" / "leak.json").symlink_to(target)
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("symlink", result.stderr)

    def test_path_escape_is_rejected(self) -> None:
        pack = self.valid_pack()
        manifest = json.loads((pack / "graft.json").read_text())
        manifest["artifacts"].append({
            "path": "../escape.json", "sha256": "0" * 64, "bytes": 2, "kind": "fixture-data",
        })
        (pack / "graft.json").write_text(json.dumps(manifest))
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("schema validation", result.stderr)

    def test_hidden_file_is_rejected(self) -> None:
        pack = self.valid_pack()
        (pack / ".hidden.md").write_text("invisible instructions")
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("hidden", result.stderr)

    def test_unlisted_file_is_rejected(self) -> None:
        pack = self.valid_pack()
        (pack / "extra.md").write_text("smuggled content")
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not listed in the manifest", result.stderr)

    def test_oversize_artifact_is_rejected(self) -> None:
        pack = self.valid_pack()
        (pack / "big.md").write_bytes(b"x" * (256 * 1024 + 1))
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("exceeds", result.stderr)

    def test_authority_field_on_manifest_is_rejected(self) -> None:
        pack = write_pack(self.root, authority={"level": "promote"})
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown field", result.stderr)

    def test_capability_field_on_claim_is_rejected(self) -> None:
        pack = write_pack(self.root, claims=[{
            "kind": "metric_delta",
            "statement": "Improves throughput by 20 percent.",
            "fixtures": ["fixtures/baseline.json"],
            "capability": "deploy",
        }])
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown field", result.stderr)

    def test_unknown_claim_kind_is_rejected(self) -> None:
        pack = write_pack(self.root, claims=[{
            "kind": "makes_agents_smarter", "statement": "Trust me.", "fixtures": [],
        }])
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)

    def test_claim_requiring_fixture_without_fixture_is_rejected(self) -> None:
        pack = write_pack(self.root, claims=[{
            "kind": "regression_test_distinguishes",
            "statement": "Distinguishes the behavior.",
            "fixtures": [],
        }])
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("requires at least one fixture", result.stderr)

    def test_invalid_fixture_json_is_rejected(self) -> None:
        pack = write_pack(self.root, artifacts={
            "SKILL.md": b"# Practice\n",
            "fixtures/broken.json": b"{not json",
        }, claims=[{
            "kind": "metric_delta",
            "statement": "Improves the measurement.",
            "fixtures": ["fixtures/broken.json"],
        }])
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not valid JSON", result.stderr)

    def test_bad_license_is_rejected(self) -> None:
        pack = write_pack(self.root, license="Proprietary-EULA")
        result = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(result.returncode, 1)

    def test_unsupported_claim_kind_fails_closed(self) -> None:
        pack = write_pack(self.root, claims=[
            {"kind": "regression_test_distinguishes", "statement": "Testable.",
             "fixtures": ["fixtures/baseline.json"]},
            {"kind": "metric_delta", "statement": "Not testable here.",
             "fixtures": ["fixtures/baseline.json"]},
        ])
        out = self.root / "candidate.json"
        result = run_intake(pack, out, "--supported-claims", "regression_test_distinguishes")
        self.assertEqual(result.returncode, 0, result.stderr)
        candidate = json.loads(out.read_text())
        self.assertTrue(candidate["reject_by_default"])
        by_kind = {claim["kind"]: claim for claim in candidate["claims"]}
        self.assertFalse(by_kind["regression_test_distinguishes"]["untestable"])
        self.assertTrue(by_kind["metric_delta"]["untestable"])

    def test_no_aggregation_or_ranking_code_exists(self) -> None:
        source = INTAKE.read_text(encoding="utf-8")
        for forbidden in (
            "attestation_count", "leaderboard", "rank(", "score(",
            "accept_count", "compute_objective",
        ):
            self.assertNotIn(forbidden, source)

    def test_intake_requires_event_scope_with_event(self) -> None:
        pack = self.valid_pack()
        result = run_intake(pack, self.root / "candidate.json", "--event", "events.jsonl")
        self.assertEqual(result.returncode, 2)

    def test_symlink_and_executable_manifest_are_rejected(self) -> None:
        pack = self.valid_pack()
        external = self.root / "external-graft.json"
        external.write_text((pack / "graft.json").read_text(encoding="utf-8"), encoding="utf-8")
        (pack / "graft.json").unlink()
        (pack / "graft.json").symlink_to(external)
        res = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(res.returncode, 1)
        self.assertIn("symlink", res.stderr)

        (pack / "graft.json").unlink()
        (pack / "graft.json").write_text(external.read_text(encoding="utf-8"), encoding="utf-8")
        (pack / "graft.json").chmod(0o755)
        res_exec = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(res_exec.returncode, 1)
        self.assertIn("executable", res_exec.stderr)

    def test_empty_supported_claims_fails_closed(self) -> None:
        pack = self.valid_pack()
        out = self.root / "candidate.json"
        res = run_intake(pack, out, "--supported-claims", "")
        self.assertEqual(res.returncode, 0, res.stderr)
        candidate = json.loads(out.read_text(encoding="utf-8"))
        self.assertTrue(candidate["reject_by_default"])
        self.assertTrue(all(claim["untestable"] for claim in candidate["claims"]))

    def test_overlong_claim_notes_and_invalid_utf8_rejected_cleanly(self) -> None:
        pack = write_pack(self.root, claims=[{
            "kind": "regression_test_distinguishes",
            "statement": "Distinguishes behavior.",
            "fixtures": ["fixtures/baseline.json"],
            "notes": "n" * 501,
        }])
        res = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(res.returncode, 1)
        self.assertIn("notes exceeds", res.stderr)

        (pack / "graft.json").write_bytes(b"\xff\xfe")
        res_utf8 = run_intake(pack, self.root / "candidate.json")
        self.assertEqual(res_utf8.returncode, 1)
        self.assertNotIn("Traceback", res_utf8.stderr)

    def test_failed_event_validation_writes_no_partial_candidate(self) -> None:
        pack = self.valid_pack()
        out = self.root / "candidate.json"
        events = self.root / "nested" / "events.jsonl"
        res = run_intake(
            pack, out, "--event", str(events), "--ecosystem", "BAD NAME", "--loop", "main-loop",
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("failed schema validation", res.stderr)
        self.assertFalse(out.exists())
        self.assertFalse(events.exists())

    def test_utf8_pack_under_c_locale(self) -> None:
        pack = write_pack(
            self.root,
            title="Café — pack",
            artifacts={
                "SKILL.md": "# Café — Practice\n".encode("utf-8"),
                "fixtures/baseline.json": json.dumps({"label": "café — baseline"}, ensure_ascii=False).encode("utf-8"),
            },
        )
        out = self.root / "candidate.json"
        env = dict(os.environ, LC_ALL="C", PYTHONUTF8="0")
        res = run_intake(pack, out, env=env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(out.exists())

    def test_install_graft_sh_clean_install_and_safety(self) -> None:
        src_root = self.root / "repo-src"
        pack = write_pack(src_root)
        git_env = dict(os.environ, HOME=str(self.root / "home"), GIT_CONFIG_NOSYSTEM="1")
        (self.root / "home").mkdir()
        subprocess.run(["git", "init", "-b", "main", str(pack)], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", str(pack), "config", "user.email", "test@example.com"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(pack), "config", "user.name", "Test"], check=True, env=git_env)
        subprocess.run(["git", "-C", str(pack), "add", "."], check=True, env=git_env)
        subprocess.run(["git", "-C", str(pack), "commit", "-m", "init"], check=True, capture_output=True, env=git_env)
        sha = subprocess.check_output(["git", "-C", str(pack), "rev-parse", "HEAD"], text=True, env=git_env).strip()

        install_base = self.root / "installs"
        install_base.mkdir()
        dest = install_base / "example-pack"
        proc = subprocess.run(
            ["sh", str(INSTALL_GRAFT), "--repo", pack.as_uri(), "--ref", sha.upper(), "--prefix", str(dest)],
            capture_output=True, text=True, encoding="utf-8", env=git_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # No leftover temp dirs and no leaked .git directory in installed pack.
        self.assertEqual([p.name for p in install_base.iterdir()], ["example-pack"])
        self.assertFalse((dest / ".git").exists())
        # Installed pack passes graft-intake.py cleanly.
        intake_res = run_intake(dest, self.root / "installed-candidate.json")
        self.assertEqual(intake_res.returncode, 0, intake_res.stderr)

        # Reject escaping --subdir and dangling symlink --prefix.
        bad_subdir = subprocess.run(
            ["sh", str(INSTALL_GRAFT), "--repo", pack.as_uri(), "--ref", sha,
             "--prefix", str(install_base / "bad"), "--subdir", "../escape"],
            capture_output=True, text=True, encoding="utf-8", env=git_env,
        )
        self.assertEqual(bad_subdir.returncode, 2)

        dangling = install_base / "dangling"
        dangling.symlink_to(self.root / "does-not-exist")
        bad_prefix = subprocess.run(
            ["sh", str(INSTALL_GRAFT), "--repo", pack.as_uri(), "--ref", sha, "--prefix", str(dangling) + "/"],
            capture_output=True, text=True, encoding="utf-8", env=git_env,
        )
        self.assertEqual(bad_prefix.returncode, 1)

        bad_refspec = subprocess.run(
            ["sh", str(INSTALL_GRAFT), "--repo", pack.as_uri(), "--ref", "main:refs/heads/x",
             "--prefix", str(install_base / "refspec")],
            capture_output=True, text=True, encoding="utf-8", env=git_env,
        )
        self.assertEqual(bad_refspec.returncode, 2)

        bad_ext = subprocess.run(
            ["sh", str(INSTALL_GRAFT), "--repo", "ext::sh -c false", "--ref", sha,
             "--prefix", str(install_base / "ext")],
            capture_output=True, text=True, encoding="utf-8", env=git_env,
        )
        self.assertEqual(bad_ext.returncode, 2)

    def test_unreferenced_invalid_fixture_nan_noncanonical_and_truncated_events(self) -> None:
        # Unreferenced fixture-data artifact with invalid JSON must fail intake.
        pack_unreferenced = write_pack(
            self.root / "u",
            artifacts={
                "SKILL.md": b"# Practice\n",
                "fixtures/unreferenced.json": b"{broken",
            },
            claims=[{
                "kind": "invariant_documentation",
                "statement": "Documents an invariant.",
                "fixtures": [],
            }],
        )
        res_unref = run_intake(pack_unreferenced, self.root / "u-out.json")
        self.assertEqual(res_unref.returncode, 1)
        self.assertIn("not valid JSON", res_unref.stderr)

        # Non-standard JSON constant (NaN) in fixture must be rejected.
        pack_nan = write_pack(
            self.root / "n",
            artifacts={
                "SKILL.md": b"# Practice\n",
                "fixtures/baseline.json": b'{"value": NaN}',
            },
        )
        res_nan = run_intake(pack_nan, self.root / "n-out.json")
        self.assertEqual(res_nan.returncode, 1)
        self.assertIn("not valid JSON", res_nan.stderr)

        # Non-canonical artifact path (double slash) must be rejected.
        pack_noncanon = write_pack(self.root / "c")
        manifest = json.loads((pack_noncanon / "graft.json").read_text(encoding="utf-8"))
        manifest["artifacts"][1]["path"] = "fixtures//baseline.json"
        (pack_noncanon / "graft.json").write_text(json.dumps(manifest), encoding="utf-8")
        res_nc = run_intake(pack_noncanon, self.root / "c-out.json")
        self.assertEqual(res_nc.returncode, 1)
        self.assertIn("not canonical", res_nc.stderr)

        # Appending --event to an existing events.jsonl lacking a trailing newline must not glue lines.
        pack_ok = self.valid_pack()
        events = self.root / "no-nl-events.jsonl"
        events.write_text('{"existing":1}', encoding="utf-8")
        res_ev = run_intake(
            pack_ok, self.root / "ok-out.json",
            "--event", str(events), "--ecosystem", "demo", "--loop", "main-loop",
        )
        self.assertEqual(res_ev.returncode, 0, res_ev.stderr)
        lines = events.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0]), {"existing": 1})
        self.assertEqual(json.loads(lines[1])["type"], "pack_intake_recorded")


if __name__ == "__main__":
    unittest.main()
