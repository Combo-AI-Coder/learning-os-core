"""Exercise local learning against synthetic temporary Instance trees."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile
from threading import Barrier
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
                                                concept="similarity", assistance="Used a diagram",
                                                direction="support")["evidence_id"]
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
            expected_revision=context["subtopic_progress"]["revision"],
            current_milestone="similarity", milestone_updates={"angles": "completed"}, ready_next=["Try a second example"],
        )
        self.assertEqual(checkpoint["revision"], 2)
        reloaded = LocalLearningOS(self.root)
        state = reloaded.list_learning_state()
        self.assertEqual(state["topics"][0]["subtopics"][0]["focus"], "Compare sides")
        self.assertEqual(state["topics"][0]["subtopics"][0]["progress_revision"], 2)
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
                                             expected_revision=9, milestone_updates={"angles": "in_progress"})["progress"]
        self.assertEqual(result["schema_version"], "0.3")
        self.assertEqual(result["revision"], 10)
        self.assertEqual(result["watch"], document["watch"])
        self.assertEqual(result["avoid_retesting"], document["avoid_retesting"])
        self.assertEqual(result["milestones"]["similarity"], document["milestones"]["similarity"])
        self.assertEqual(result["milestones"]["angles"]["note"], "Retain this annotation")
        self.assertEqual(result["resume"]["ready_next"], ["Use two figures"])
        self.assertTrue(self.engine.validate_instance_local()["ok"])

    def test_concurrent_checkpoints_reject_one_stale_writer(self):
        self.initialize()
        ready = Barrier(2, timeout=5)

        def checkpoint(focus):
            engine = LocalLearningOS(self.root)
            revision = engine.get_learning_context("geometry")["subtopic_progress"]["revision"]
            ready.wait()
            try:
                engine.save_checkpoint("geometry", "triangles", return_point=focus, expected_revision=revision)
            except ValueError as exc:
                return exc
            return focus

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(checkpoint, ["Compare angles", "Compare lengths"]))
        summary = self.engine.list_learning_state()["topics"][0]["subtopics"][0]
        self.assertEqual(summary["progress_revision"], 2)
        self.assertIn(summary["focus"], outcomes)
        rejected, = [result for result in outcomes if isinstance(result, ValueError)]
        self.assertRegex(str(rejected), "Stale progress revision: expected 1, found 2")
        before = (self.root / PROGRESS).read_bytes()
        for invalid in (False, True, 0, -1, 2.0, "2", None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "positive integer"):
                self.engine.save_checkpoint("geometry", "triangles", return_point="Invalid",
                                            expected_revision=invalid)
        self.assertEqual((self.root / PROGRESS).read_bytes(), before)

    def test_knowledge_revisions_and_new_evidence_relevance(self):
        self.initialize()
        support, challenge = [
            self.engine.record_evidence("geometry", "triangles", summary="Synthetic observation",
                                        concept="angles", direction=side)["evidence_id"]
            for side in ("support", "challenge")
        ]
        claim = dict(domain="geometry", concept="angles", capability="explanation",
                     state="provisional", confidence="medium", basis_summary="Synthetic judgment")
        for mismatch in (dict(domain="algebra"), dict(concept="sides"), dict(capability="derivation")):
            with self.subTest(mismatch=mismatch), self.assertRaisesRegex(ValueError, "does not exactly target"):
                self.engine.reconcile_knowledge(**(claim | mismatch), support_evidence_refs=[support])
        for refs in (dict(support_evidence_refs=[challenge]), dict(challenge_evidence_refs=[support])):
            with self.subTest(refs=refs), self.assertRaisesRegex(ValueError, "direction .* cannot populate"):
                self.engine.reconcile_knowledge(**claim, **refs)
        path = self.root / "learner/knowledge/geometry.yaml"
        self.assertFalse(path.exists())
        for invalid in (False, True, -1, 0.0, "0"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "nonnegative integer"):
                self.engine.reconcile_knowledge(**claim, expected_revision=invalid)
        with self.assertRaisesRegex(ValueError, "Stale knowledge revision: expected 1, found 0"):
            self.engine.reconcile_knowledge(**claim, expected_revision=1)
        created = self.engine.reconcile_knowledge(**claim, expected_revision=0,
                                                 support_evidence_refs=[support], challenge_evidence_refs=[challenge])
        self.assertEqual(created["revision"], 1)
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, "Stale knowledge revision: expected 0, found 1"):
            self.engine.reconcile_knowledge(**claim, expected_revision=0)
        with self.assertRaisesRegex(ValueError, "direction 'support' cannot populate challenge"):
            self.engine.reconcile_knowledge(**claim, expected_revision=1, challenge_evidence_refs=[support])
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.engine.reconcile_knowledge(**claim, expected_revision=1)["revision"], 2)

    def test_knowledge_retains_existing_legacy_citations(self):
        self.initialize()
        evidence = self.engine.record_evidence("geometry", "triangles", summary="Legacy observation")["evidence_id"]
        claim = dict(state="provisional", confidence="medium", basis_summary="Synthetic judgment")
        initial = self.engine.reconcile_knowledge("geometry", "angles", "explanation", **claim)
        knowledge = initial["knowledge"]
        record = knowledge["concepts"]["angles"]["capabilities"]["explanation"]
        record["evidence_refs"]["support"] = [evidence]
        path = self.root / initial["changed_paths"][0]
        path.write_text(yaml.safe_dump(knowledge), encoding="utf-8", newline="\n")
        updated = self.engine.reconcile_knowledge("geometry", "angles", "explanation", **claim,
                                                   support_evidence_refs=[evidence, evidence])
        self.assertEqual(updated["knowledge"]["concepts"]["angles"]["capabilities"]["explanation"]["evidence_refs"],
                         {"support": [evidence], "challenge": []})

    def test_adding_subtopic_keeps_existing_topic_documents(self):
        self.initialize()
        with self.assertRaisesRegex(ValueError, "Topic already exists"):
            self.initialize()
        before = self.engine.get_learning_context("geometry")
        result = self.engine.init_topic("geometry", "Ignored", "New objective", subtopic="circles",
                                        allow_existing_topic=True)
        context = self.engine.get_learning_context("geometry")
        self.assertIsNone(context["subtopic"])
        self.assertEqual(context["goal"], before["goal"])
        self.assertEqual(context["topic_plan"], before["topic_plan"])
        self.assertEqual(context["topic_progress"]["plan_revision"], 1)
        self.assertEqual(context["topic_progress"]["revision"], 2)
        self.assertIn("revision 1", result["message"])
        self.assertEqual(context["suggested_by_topic_milestones"], {"triangles": ["angles", "similarity"], "circles": []})
        self.assertEqual(context["topic_progress"]["active_subtopics"], ["triangles", "circles"])
        self.assertTrue(self.engine.validate_instance_local()["ok"])

    def test_append_requires_existing_topic_and_uses_current_plan_revision(self):
        args = ("geometry", "circles", "Circles", "Compare radii")
        with self.assertRaisesRegex(ValueError, "goal.yaml"):
            self.engine.append_subtopic(*args)
        self.assertFalse((self.root / "topics").exists())
        self.initialize()
        base = self.root / "topics/geometry"
        for file, key in (("plan.yaml", "revision"), ("progress.yaml", "plan_revision")):
            path = base / file
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            data[key] = 3
            path.write_text(yaml.safe_dump(data), encoding="utf-8")
        before = self.engine.get_learning_context("geometry")
        with self.assertRaisesRegex(ValueError, "completion_basis"):
            self.engine.append_subtopic(*args, milestones=[dict(id="a", title="A", completion_basis="Show work")])
        self.assertEqual(self.engine.get_learning_context("geometry"), before)
        self.engine.append_subtopic(*args)
        with self.assertRaisesRegex(ValueError, "Subtopic already exists"):
            self.engine.append_subtopic(*args)
        context = self.engine.get_learning_context("geometry", "circles")
        self.assertEqual(context["subtopic_plan"]["plan"]["based_on"]["topic_plan_revision"], 3)
        self.assertEqual(context["topic_plan"], before["topic_plan"])
        self.assertEqual(context["topic_progress"]["revision"], before["topic_progress"]["revision"] + 1)
        self.assertEqual(context["topic_progress"]["resume"], before["topic_progress"]["resume"])
        self.assertEqual(context["topic_progress"]["active_subtopics"], ["triangles", "circles"])
        self.assertTrue(self.engine.validate_instance_local()["ok"])

    def test_milestone_inputs_require_a_canonical_destination(self):
        args = ("models", "Models", "Compare predictions")
        ref = dict(type="curriculum_node", domain="modern-language-models", id="training.pretraining")
        milestone = dict(id="compare", title="Compare losses")
        for options, error in [
            (dict(subtopic_title="Comparison"), "subtopic_title"),
            (dict(milestones=[milestone | {"curriculum_refs": [ref]}]), "curriculum_refs"),
            (dict(milestones=None), "milestones"),
        ]:
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, error):
                self.engine.init_topic(*args, **options)
        for extra, error in [
            (dict(unknown_field=1), "unknown_field"),
            (dict(completion_basis=[]), "completion_basis"),
            (dict(completion_basis=None), "completion_basis"),
            (dict(completion_basis={"score": float("nan")}), "completion_basis"),
            (dict(completion_basis={"active_generation": 1}), "instance.lineage_key"),
            (dict(curriculum_refs=ref), "curriculum_refs"),
            (dict(curriculum_refs=[None]), "curriculum_refs"),
            (dict(curriculum_refs=[ref | {"type": "domain"}]), "curriculum_refs"),
            (dict(curriculum_refs=[ref | {"path": "other"}]), "curriculum_refs"),
            (dict(curriculum_refs=[ref | {"domain": "../other"}]), "curriculum_refs"),
            (dict(curriculum_refs=[ref | {"id": False}]), "curriculum_refs"),
        ]:
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, error):
                self.engine.init_topic(*args, subtopic="predictions", milestones=[milestone | extra])
        self.assertFalse(self.root.exists())
        basis = {"method": "Compare a new pair", "criteria": ["Explain the ranking"]}
        self.engine.init_topic(*args, milestones=[milestone | {"completion_basis": basis}])
        before = self.engine.get_learning_context("models")
        self.assertEqual(before["topic_plan"]["plan"]["milestones"][0]["completion_basis"], basis)
        with self.assertRaisesRegex(ValueError, "completion_basis"):
            self.engine.init_topic(*args, subtopic="compare", allow_existing_topic=True,
                                   milestones=[milestone | {"completion_basis": basis}])
        self.assertEqual(self.engine.get_learning_context("models"), before)
        self.assertFalse((self.root / "topics/models/subtopics").exists())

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

    def test_cited_evidence_is_bounded_and_support_cues_track_the_record(self):
        for topic in ("trace", "compute"):
            self.engine.init_topic(topic, "Tokens", "Compare two prompts", subtopic="tokens",
                                   domain="modern-language-models")
        target = dict(concept="representation.tokens_and_context", capability="conceptual_structure")
        support = self.engine.record_evidence(
            "trace", "tokens", **target, summary="A different earlier token can change the contextual representation.",
            assistance="Used a lookup table", direction="support", diagnosticity="medium", confidence="medium",
        )["evidence_id"]
        challenge = self.engine.record_evidence(
            "compute", "tokens", **target, summary="The same last token always yields the same representation.",
            direction="challenge", diagnosticity="medium", confidence="medium",
        )["evidence_id"]
        copied = self.engine.record_evidence(
            "trace", "tokens", **target, summary="Both red occurrences use ID 0 and the input has three positions.",
            assistance="Copied from the table",
        )["evidence_id"]
        for i in range(9):
            self.engine.record_evidence("trace", "tokens", summary=f"Synthetic note {i}")
        claim = dict(domain="modern-language-models", **target, confidence="medium", basis_summary="Scoped judgment")
        self.engine.reconcile_knowledge(**claim, state="conflicted",
                                        support_evidence_refs=[support], challenge_evidence_refs=[challenge])
        trace = self.engine.get_learning_context("trace")
        self.assertNotIn(support, [item["id"] for item in trace["recent_evidence"]])
        self.assertNotIn(challenge, [item["id"] for item in trace["recent_evidence"]])
        with patch.object(self.engine, "_read", wraps=self.engine._read) as reads:
            self.assertEqual(self.engine.read_evidence(support)["evidence"]["observation"]["assistance"],
                             "Used a lookup table")
            self.assertEqual(self.engine.read_evidence(challenge)["evidence"]["context"]["topic"], "compute")
            self.assertEqual([call.args[0] for call in reads.call_args_list],
                             [f"evidence/{support}.yaml", f"evidence/{challenge}.yaml"])
            reads.reset_mock()
            self.engine.get_learning_context("trace", recent_evidence_limit=0)
            self.assertFalse(any(call.args[0].startswith("evidence/") for call in reads.call_args_list))
        interpretation = self.engine.read_evidence(copied)["evidence"]["interpretation"]
        self.assertEqual(interpretation, dict(direction="deferred", diagnosticity="low", novelty="low", confidence="low"))
        with self.assertRaisesRegex(ValueError, "direction 'deferred' cannot populate support"):
            self.engine.reconcile_knowledge(**claim, state="supported", support_evidence_refs=[copied])
        self.assertTrue(self.engine.list_learning_state()["knowledge"][0]["needs_attention"])
        self.engine.reconcile_knowledge(**claim, state="supported", challenge_evidence_refs=[])
        positive = self.engine.list_learning_state()["knowledge"][0]
        self.assertFalse(positive["needs_attention"])
        self.assertEqual(positive["support_trace"], "classified_support")
        (self.root / "evidence" / f"{support}.yaml").unlink()
        self.assertEqual(self.engine.read_evidence(support), dict(evidence_id=support, found=False, evidence=None))
        partial = self.engine.list_learning_state()["knowledge"][0]
        self.assertTrue(partial["needs_attention"])
        self.assertEqual(partial["support_trace"], "missing_reference")
        weak = self.engine.record_evidence(
            "trace", "tokens", **target, summary="Followed the worked trace", direction="support",
            confidence="low",
        )["evidence_id"]
        for citations, status in (([weak], "weak_or_unclassified"), ([], "uncited")):
            self.engine.reconcile_knowledge(**claim, state="supported", support_evidence_refs=citations)
            summary = self.engine.list_learning_state()["knowledge"][0]
            self.assertEqual(summary["state"], "supported")
            self.assertTrue(summary["needs_attention"])
            self.assertEqual(summary["support_trace"], status)

    def test_curriculum_ref_resolves_to_core_node_and_opt_in_probe_pointer(self):
        self.engine.init_topic("models", "Models", "Compare two prompts",
                               subtopic="tokens", domain="modern-language-models")
        args = ("models", "tokens")
        self.assertNotIn("curriculum_assets", self.engine.get_learning_context(*args))
        relative = "topics/models/subtopics/tokens/plan.yaml"
        node = "representation.tokens_and_context"
        with (self.root / relative).open(encoding="utf-8") as file:
            plan = yaml.safe_load(file)
        plan["plan"]["milestones"][0]["curriculum_refs"] = [
            dict(type="curriculum_node", domain="modern-language-models", id=node),
            dict(type="curriculum_node", domain="modern-language-models", id="inference.decoding"),
        ]
        (self.root / relative).write_text(yaml.safe_dump(plan), encoding="utf-8")
        self.assertTrue(self.engine.validate_instance_local()["ok"])
        with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as reads:
            default = self.engine.get_learning_context(*args)["curriculum_assets"]
            self.assertFalse(any(call.args[0].name == "probes.md" for call in reads.call_args_list))
        self.assertEqual(default[0], dict(
            node_id=node, reference_id=node, domain="modern-language-models",
            title="Tokens, vocabulary, context, and embeddings",
            curriculum_path="domains/modern-language-models/curriculum.yaml",
        ))
        opted_in = self.engine.get_learning_context(*args, include_probe_pointers=True)["curriculum_assets"]
        self.assertEqual(opted_in[0]["probe_pointers"], [dict(
            path="domains/modern-language-models/probes.md",
            anchor="mlm.tokens-context.trace-and-change.v1", target_capability="conceptual_structure",
        )])
        self.assertEqual(opted_in[1]["probe_pointers"], [])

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
            result = self.engine.save_checkpoint("geometry", "triangles", return_point="Compare sides",
                                                 expected_revision=1, auto_commit=True)
        self.assertEqual(result["commit_sha"], sha)
        self.assertEqual(commit_calls, [["commit", "--only", "-m", "Save Learning OS checkpoint for geometry/triangles",
                                        "--", PROGRESS]])
        self.assertTrue(LocalLearningOS(self.root).validate_instance_local()["ok"])

    def test_cli_reads_and_writes_with_flags_on_either_side(self):
        def invoke(*args):
            return subprocess.run([sys.executable, "-X", "utf8", str(CORE / "scripts/los_cli.py"), *args],
                                  capture_output=True, encoding="utf-8", timeout=15)

        def cli(*args):
            result = invoke(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        instance = ("--instance", str(self.root))
        cli(*instance, "--json", "init-topic", "geometry", "Geometry", "Compare figures",
            "--subtopic", "triangles", "--domain", "geometry")
        result = cli("checkpoint", "geometry", "triangles", "--return-point", "Compare angles",
                     "--expected-revision", "1", *instance, "--json")
        self.assertEqual(result["revision"], 2)
        before = (self.root / PROGRESS).read_bytes()
        checkpoint = (*instance, "checkpoint", "geometry", "triangles", "--return-point", "Stale focus")
        stale = invoke(*checkpoint, "--expected-revision", "1")
        self.assertEqual(stale.returncode, 1)
        self.assertIn("Stale progress revision: expected 1, found 2", stale.stderr)
        missing = invoke(*checkpoint)
        self.assertEqual(missing.returncode, 2)
        self.assertIn("--expected-revision", missing.stderr)
        self.assertEqual((self.root / PROGRESS).read_bytes(), before)
        evidence_id = cli(*instance, "--json", "evidence", "geometry", "triangles", "Explained an angle",
                          "--concept", "angles", "--direction", "support")["evidence_id"]
        cli(*instance, "--json", "knowledge", "geometry", "angles", "explanation", "--state", "provisional",
            "--confidence", "low", "--basis-summary", "One example", "--expected-revision", "0",
            "--support-evidence-refs", json.dumps([evidence_id]))
        self.assertEqual(cli(*instance, "context", "geometry", "--json")["subtopic"], "triangles")
        self.assertEqual(cli(*instance, "list", "--json")["evidence"]["latest_ids"], [evidence_id])
        self.assertTrue(cli(*instance, "validate", "--json")["ok"])
        removal = (*instance, "--json", "remove-knowledge-claim", "geometry", "angles", "explanation")
        self.assertEqual(cli(*removal, "--expected-revision", "1")["knowledge"]["concepts"], {})
        self.assertIn("Stale knowledge revision", invoke(*removal, "--expected-revision", "1").stderr)
        self.assertTrue(cli(*instance, "--json", "read-evidence", evidence_id)["found"])

        progress = self.root / PROGRESS
        document = yaml.safe_load(before)
        document["schema_version"] = "0.5"
        progress.write_text(yaml.safe_dump(document), encoding="utf-8")
        unsupported = progress.read_bytes()
        self.assertIn("instance.state_schema_unsupported", str(invoke(*instance, "validate").stdout))
        refused = invoke(*checkpoint, "--expected-revision", "2")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("state schema_version '0.5' is unsupported", refused.stderr)
        self.assertEqual(progress.read_bytes(), unsupported)
        document["schema_version"] = "0.1"
        progress.write_text(yaml.safe_dump(document), encoding="utf-8")
        saved = cli(*checkpoint, "--expected-revision", "2", "--json")
        self.assertEqual((saved["revision"], saved["progress"]["schema_version"]), (3, "0.1"))
