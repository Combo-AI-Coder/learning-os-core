"""Exercise local learning against synthetic temporary Instance trees."""

from datetime import UTC, datetime
from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

from scripts.local_learning_os import LocalLearningOS
from scripts.validate_learning_os import validate_instance


CORE = Path(__file__).resolve().parents[1]
PROGRESS = "topics/geometry/subtopics/triangles/progress.yaml"
BINDING = dict(context_type="synthetic", core_repository_id=1, instance_repository_id=2,
               core_commit="1" * 40, topology="split", epoch=1, write_state="active")


class LocalLearningOSTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory) / "instance"
        self.engine = LocalLearningOS(self.root)

    def initialize(self):
        return self.engine.init_topic(
            "geometry", "Géométrie", "Explain geometric relationships",
            subtopic="triangles", domain="geometry",
            milestones=[{"id": "angles", "title": "Angles"}, {"id": "similarity", "title": "Similarity"}],
        )

    def test_blank_instance_lifecycle_and_validation(self):
        self.assertFalse(self.engine.list_learning_state()["initialized"])
        self.assertEqual(len(self.initialize()["changed_paths"]), 7)
        self.assertTrue(self.engine.list_learning_state()["initialized"])
        context = self.engine.get_learning_context("geometry")
        self.assertEqual(context["subtopic"], "triangles")
        self.assertTrue(context["teaching_guidance"])
        self.assertEqual(context["subtopic_progress"]["current"]["milestone"], ["angles"])
        with patch("scripts.local_learning_os.datetime") as clock:
            clock.now.side_effect = [datetime(2026, 1, 1, minute=m, tzinfo=UTC) for m in (0, 1)]
            first = self.engine.record_evidence("geometry", "triangles", summary="Used an angle comparison",
                                                concept="similarity", assistance="Used a diagram")["evidence_id"]
            second = self.engine.record_evidence("geometry", "triangles", summary="Compared two figures")["evidence_id"]
        self.assertRegex(first, r"^evi_\d{8}T\d{6}_[a-f0-9]+$")
        self.assertNotEqual(first, second)
        claim = self.engine.reconcile_knowledge(
            "geometry", "similarity", "explanation", state="provisional", confidence="low",
            basis_summary="One comparison", support_evidence_refs=[first, first],
        )
        self.assertEqual(claim["revision"], 1)
        checkpoint = self.engine.save_checkpoint(
            "geometry", "triangles", return_point={"kind": "resume", "milestone": "similarity", "focus": "Compare sides"},
            current_milestone="similarity", milestone_updates={"angles": "completed"}, ready_next=["Try a second example"],
        )
        self.assertEqual(checkpoint["revision"], 2)
        reloaded = LocalLearningOS(self.root)
        state = reloaded.list_learning_state()
        self.assertEqual(state["topics"][0]["subtopics"][0]["focus"], "Compare sides")
        self.assertTrue(state["knowledge"][0]["needs_attention"])
        self.assertEqual(state["evidence"], {"total_count": 2, "latest_ids": [second, first]})
        context = reloaded.get_learning_context("geometry", recent_evidence_limit=1, include_teaching_guidance=False)
        self.assertNotIn("teaching_guidance", context)
        self.assertEqual([record["id"] for record in context["recent_evidence"]], [second])
        claim = context["knowledge"]["geometry"]["concepts"]["similarity"]["capabilities"]["explanation"]
        self.assertEqual(claim["evidence_refs"]["support"], [first])
        first_read = reloaded.get_learning_context("geometry")["recent_evidence"][1]
        self.assertEqual(first_read["observation"]["assistance"], "Used a diagram")
        self.assertEqual(first_read["targets"][0]["domain"], "geometry")
        self.assertEqual(reloaded.validate_instance_local()["errors"], [])
        self.assertEqual(validate_instance(self.root, CORE, BINDING), [])
        self.assertTrue(validate_instance(self.root, CORE, None))
        for path in self.root.rglob("*.yaml"):
            content = path.read_bytes()
            content.decode("utf-8")
            self.assertFalse(content.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r", content)

    def test_existing_split_instance_preserves_progress_fields(self):
        self.initialize()
        progress = self.root / PROGRESS
        document = yaml.safe_load(progress.read_text(encoding="utf-8"))
        document.update(revision=9, watch=[{"note": "Observe an alternate explanation"}],
                        avoid_retesting=[{"concept": "angles"}])
        document["milestones"]["angles"]["note"] = "Retain this annotation"
        document["resume"]["ready_next"] = ["Use two figures"]
        progress.write_text(yaml.safe_dump(document), encoding="utf-8", newline="\n")
        result = self.engine.save_checkpoint("geometry", "triangles", return_point="Pick a figure",
                                             milestone_updates={"angles": "in_progress"})["progress"]
        self.assertEqual(result["schema_version"], "0.3")
        self.assertEqual(result["revision"], 10)
        self.assertEqual(result["watch"], document["watch"])
        self.assertEqual(result["avoid_retesting"], document["avoid_retesting"])
        self.assertEqual(result["milestones"]["similarity"], document["milestones"]["similarity"])
        self.assertEqual(result["milestones"]["angles"]["note"], "Retain this annotation")
        self.assertEqual(result["resume"]["ready_next"], ["Use two figures"])
        self.assertTrue(self.engine.validate_instance_local()["ok"])

    def test_adding_subtopic_keeps_existing_topic_documents(self):
        self.initialize()
        with self.assertRaisesRegex(ValueError, "Topic already exists"):
            self.initialize()
        goal = self.engine.get_learning_context("geometry")["goal"]
        self.engine.init_topic("geometry", "Ignored", "New objective", subtopic="circles", allow_existing_topic=True)
        context = self.engine.get_learning_context("geometry")
        self.assertIsNone(context["subtopic"])
        self.assertEqual(context["goal"], goal)
        self.assertEqual(context["topic_progress"]["active_subtopics"], ["triangles", "circles"])
        self.assertTrue(self.engine.validate_instance_local()["ok"])

    def test_rejects_invalid_slugs_and_missing_evidence_before_writing(self):
        for topic in ("../escape", "x/y", "Upper", "a" * 65, "a\n", "con"):
            with self.subTest(topic=topic), self.assertRaisesRegex(ValueError, "slug"):
                self.engine.init_topic(topic, "Title", "Purpose")
        with self.assertRaisesRegex(ValueError, "slug"):
            self.engine.init_topic("geometry", "Title", "Purpose", subtopic="..")
        with self.assertRaisesRegex(ValueError, "slug"):
            self.engine.init_topic("geometry", "Title", "Purpose", domain="a/b")
        self.assertFalse(self.root.exists())
        self.initialize()
        for reference in ("missing", "../other", r"..\other"):
            with self.subTest(reference=reference), self.assertRaisesRegex(ValueError, "Unknown evidence"):
                self.engine.reconcile_knowledge("geometry", "similarity", "explanation", state="provisional",
                                                confidence="medium", basis_summary="Synthetic",
                                                challenge_evidence_refs=[reference])
        self.assertFalse((self.root / "learner" / "knowledge").exists())

    def test_rejects_redirected_paths(self):
        self.root.mkdir()
        outside = self.root.parent / "outside"
        outside.mkdir()
        try:
            (self.root / "topics").symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "Redirected Instance path"):
            self.initialize()
        self.assertFalse(list(outside.iterdir()))
        self.assertFalse(self.engine.validate_instance_local()["ok"])

    def test_invalid_evidence_directory_reports_error(self):
        self.initialize()
        (self.root / "evidence").write_text("Synthetic obstruction", encoding="utf-8")
        with self.assertRaises(OSError):
            self.engine.record_evidence("geometry", "triangles", summary="Compare figures")

    @unittest.skipUnless(shutil.which("git"), "Git is required")
    def test_auto_commit_scopes_real_staging_and_returns_sha(self):
        self.initialize()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        readme = self.root / "README.md"
        readme.write_text("Synthetic unrelated staged change\n", encoding="utf-8")
        subprocess.run(["git", "add", "--", "README.md"], cwd=self.root, check=True, capture_output=True)
        run = subprocess.run
        sha = "a" * 40
        commit_calls = []

        def git(command, **options):
            # Exercise the real worktree and index while keeping the commit boundary stubbed.
            if command[2] == "commit":
                commit_calls.append(command[2:])
                staged = run(["git", "diff", "--cached", "--name-only"], cwd=self.root,
                             check=True, capture_output=True, text=True).stdout.splitlines()
                self.assertCountEqual(staged, ["README.md", PROGRESS])
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
            if command[2:] == ["rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(command, 0, stdout=sha + "\n", stderr="")
            return run(command, **options)

        with patch("scripts.local_learning_os.subprocess.run", side_effect=git):
            result = self.engine.save_checkpoint("geometry", "triangles", return_point="Compare sides", auto_commit=True)
        self.assertEqual(result["commit_sha"], sha)
        self.assertEqual(commit_calls, [["commit", "--only", "-m", "Save Learning OS checkpoint for geometry/triangles",
                                        "--", PROGRESS]])
        self.assertTrue(LocalLearningOS(self.root).validate_instance_local()["ok"])

    def test_cli_reads_and_writes_with_flags_on_either_side(self):
        def cli(*args):
            result = subprocess.run([sys.executable, "-X", "utf8", str(CORE / "scripts/los_cli.py"), *args],
                                    check=True, capture_output=True, encoding="utf-8", timeout=15)
            return json.loads(result.stdout)

        instance = ("--instance", str(self.root))
        cli(*instance, "--json", "init-topic", "geometry", "Geometry", "Compare figures", "--subtopic", "triangles")
        result = cli("checkpoint", "geometry", "triangles", "--return-point", "Compare angles", *instance, "--json")
        self.assertEqual(result["revision"], 2)
        evidence_id = cli(*instance, "--json", "evidence", "geometry", "triangles", "Explained an angle")["evidence_id"]
        cli(*instance, "--json", "knowledge", "geometry", "angles", "explanation", "--state", "provisional",
            "--confidence", "low", "--basis-summary", "One example", "--support-evidence-refs", json.dumps([evidence_id]))
        self.assertEqual(cli(*instance, "context", "geometry", "--json")["subtopic"], "triangles")
        self.assertEqual(cli(*instance, "list", "--json")["evidence"]["latest_ids"], [evidence_id])
        self.assertTrue(cli(*instance, "validate", "--json")["ok"])
