"""Exercise local learning against synthetic temporary Instance trees."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch
import warnings

import yaml

from scripts.local_learning_os import LocalLearningOS, _atomic_write, _WINDOWS_LINK_UNAVAILABLE
from scripts.learning_os_mcp import _call
from tests.test_validator import valid_sequence_registry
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
        created = self.initialize()
        self.assertEqual(len(created["changed_paths"]), 7)
        self.assertEqual(created["mode"], "local")
        self.assertEqual(created["runtime_authority"], "not_checked")
        self.assertTrue(created["yaml_saved"])
        self.assertEqual(created["git_status"], "not_requested")
        self.assertTrue(self.engine.list_learning_state()["initialized"])
        context = self.engine.get_learning_context("geometry")
        self.assertEqual(context["subtopic"], "triangles")
        self.assertTrue(context["teaching_guidance"])
        self.assertEqual(context["subtopic_progress"]["current"]["milestone"], ["angles"])
        self.assertEqual(context["resume_hint"]["milestone"], "angles")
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
        self.assertEqual(context["knowledge_cues"], state["knowledge"])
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

    def test_resume_leaves_numbering_optional_and_preserves_historical_repairs(self):
        self.initialize()
        registry = self.root / "runtime/ui/conversation-sequences.yaml"
        self.assertFalse(registry.exists())
        old = yaml.safe_dump(valid_sequence_registry(with_repair=True)).encode()
        registry.parent.mkdir(parents=True)
        registry.write_bytes(old)
        self.engine.save_checkpoint("geometry", "triangles", expected_revision=1, return_point="Match angles")
        receipt = self.engine.record_evidence("geometry", "triangles", summary="Matched the labeled pair")
        reopened = LocalLearningOS(self.root)
        evidence, = reopened.get_learning_context("geometry")["recent_evidence"]
        self.assertEqual(evidence["id"], receipt["evidence_id"])
        self.assertIsNotNone(datetime.fromisoformat(evidence["observed_at"]).tzinfo)
        self.assertTrue(reopened.validate_instance_local()["ok"])
        self.assertEqual(registry.read_bytes(), old)

    def test_checkpoint_no_change_checks_version_and_schema_before_skipping_git(self):
        self.initialize()
        args = dict(topic="geometry", subtopic="triangles", return_point="Match angles", ready_next=["Compare sides"],
                    milestone_updates={"angles": "completed"}, current_milestone=["similarity"], blockers=[])
        saved = self.engine.save_checkpoint(**args, expected_revision=1)
        path = self.root / PROGRESS
        before = path.read_bytes()
        with patch("scripts.local_learning_os.subprocess.run") as git:
            same = self.engine.save_checkpoint(**args, expected_revision=2, auto_commit=True)
            git.assert_not_called()
        self.assertTrue(same["unchanged"])
        self.assertEqual(same["changed_paths"], [])
        self.assertEqual(same["progress"], saved["progress"])
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.engine.save_checkpoint(**args, expected_revision=1)
        self.assertEqual(path.read_bytes(), before)
        path.write_bytes(yaml.safe_dump(saved["progress"] | {"schema_version": "0.5"}).encode())
        with self.assertRaisesRegex(ValueError, "unsupported"):
            self.engine.save_checkpoint(**args, expected_revision=2)

    def test_editing_unsupported_state_preserves_all_documents(self):
        self.initialize()
        args = dict(domain="geometry", concept="angles", capability="explanation")
        claim = dict(**args, state="provisional", confidence="low", basis_summary="Example")
        self.engine.reconcile_knowledge(**claim, expected_revision=0)
        for target, operation in (
            ("topics/geometry/goal.yaml", lambda: self.engine.revise_goal("geometry", expected_revision=1, title="New")),
            ("topics/geometry/plan.yaml", lambda: self.engine.revise_plan("geometry", expected_revision=1,
                expected_progress_revision=1, suggested_sequence=["similarity", "angles"])),
            ("topics/geometry/progress.yaml", lambda: self.engine.append_subtopic("geometry", "arcs", "Arcs", "Draw")),
            ("learner/knowledge/geometry.yaml", lambda: self.engine.reconcile_knowledge(**claim, expected_revision=1)),
            ("learner/knowledge/geometry.yaml", lambda: self.engine.remove_knowledge_claim(**args, expected_revision=1)),
        ):
            with self.subTest(target=target):
                path = self.root / target
                original = path.read_bytes()
                path.write_bytes(yaml.safe_dump(yaml.safe_load(original) | {"schema_version": "0.5"}).encode())
                before = {p: p.read_bytes() for p in self.root.rglob("*.yaml")}
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    operation()
                self.assertEqual({p: p.read_bytes() for p in self.root.rglob("*.yaml")}, before)
                path.write_bytes(original)

    def test_two_consumers_cannot_blindly_replace_an_existing_knowledge_file(self):
        self.initialize()
        args = dict(domain="geometry", concept="angles", capability="explanation", state="provisional",
                    confidence="low", basis_summary="One diagram")
        self.engine.reconcile_knowledge(**args, expected_revision=0)
        other = LocalLearningOS(self.root)
        old = other.list_learning_state()["knowledge_revisions"]["geometry"]
        self.engine.reconcile_knowledge(**(args | {"confidence": "medium"}), expected_revision=old)
        with self.assertRaisesRegex(ValueError, "expected_revision"):
            other.reconcile_knowledge(**args)
        with self.assertRaisesRegex(ValueError, "Stale knowledge revision"):
            other.reconcile_knowledge(**args, expected_revision=old)
        latest = other.get_learning_context("geometry")["knowledge"]["geometry"]
        other.reconcile_knowledge(**(args | {"concept": "similarity"}), expected_revision=latest["revision"])
        claims = self.engine.get_learning_context("geometry")["knowledge"]["geometry"]["concepts"]
        self.assertEqual(claims["angles"]["capabilities"]["explanation"]["confidence"], "medium")
        self.assertIn("similarity", claims)

    def test_revise_route_preserves_earlier_learning_and_rejects_stale_edits(self):
        self.initialize()
        source = self.engine.record_evidence("geometry", "triangles", summary="Compared angles")["evidence_id"]
        self.engine.reconcile_knowledge("geometry", "angles", "explanation", state="provisional",
                                        confidence="low", basis_summary="One drawing")
        before = self.engine.get_learning_context("geometry")
        self.engine.revise_goal("geometry", expected_revision=1, title="Euclidean geometry", purpose="Explain similarity")
        after = self.engine.get_learning_context("geometry")
        for key in ("topic_plan", "topic_progress", "subtopic_plan", "knowledge", "recent_evidence"):
            self.assertEqual(after[key], before[key])
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.engine.revise_goal("geometry", expected_revision=1, title="Outdated title")
        route = dict(topic="geometry", expected_revision=1, expected_progress_revision=1,
                     add_milestones=[dict(id="scale", title="Compare two scales", completion_basis={"task": "draw"})],
                     drop_milestones=["angles"], suggested_sequence=["scale", "similarity"])
        with self.assertRaisesRegex(ValueError, "Stale parent"):
            self.engine.revise_plan(**route, expected_parent_revision=1)
        revised = self.engine.revise_plan(**route, expected_parent_revision=2)
        self.assertEqual(revised["progress"]["milestones"]["angles"]["status"], "dropped")
        self.assertEqual(revised["plan"]["plan"]["milestones"][0]["id"], "angles")
        self.assertEqual(revised["plan"]["plan"]["based_on"]["goal_revision"], 2)
        self.assertEqual(revised["plan"]["plan"]["suggested_sequence"], ["scale", "similarity"])
        self.assertEqual(revised["progress"]["plan_revision"], 2)
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.engine.revise_plan(**route)
        self.engine.append_subtopic("geometry", "scale", "Scale", "Check a second drawing")
        with self.assertRaisesRegex(ValueError, "Stale progress"):
            self.engine.revise_plan("geometry", expected_revision=2, expected_progress_revision=2,
                                    suggested_sequence=["similarity", "scale"])
        original = self.engine.get_learning_context("geometry", "triangles")
        self.assertEqual(original["subtopic_plan"], before["subtopic_plan"])
        self.assertEqual(original["recent_evidence"][0]["id"], source)
        self.assertEqual(original["knowledge"], before["knowledge"])
        self.assertTrue(self.engine.validate_instance_local()["ok"])

    def test_primary_unit_survives_detour_without_moving_any_checkpoint(self):
        self.initialize()
        for unit in ("circles", "arcs"):
            self.engine.append_subtopic("geometry", unit, unit.title(), "Compare measurements")
        for unit in ("triangles", "circles"):
            self.engine.save_checkpoint("geometry", unit, expected_revision=1, return_point=unit)
        rev = self.engine.list_learning_state()["topics"][0]["progress_revision"]
        self.engine.set_primary_subtopic("geometry", "circles", expected_revision=rev)
        self.engine.save_checkpoint("geometry", "arcs", expected_revision=1, return_point="arcs")
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.engine.set_primary_subtopic("geometry", "triangles", expected_revision=rev)
        fresh = LocalLearningOS(self.root)
        context = fresh.get_learning_context("geometry")
        self.assertEqual(context["primary_resume"]["return_point"]["focus"], "circles")
        self.assertEqual(context["resume_hint"]["basis"], "checkpoint")
        self.assertEqual(context["resume_hint"]["focus"], "circles")
        entries = fresh.list_learning_state()["topics"][0]["subtopics"]
        self.assertEqual({row["focus"] for row in entries}, {"triangles", "circles", "arcs"})
        self.assertTrue(all(row["progress_revision"] == 2 for row in entries))

    def test_route_edits_preserve_live_milestones_and_skip_dropped_or_completed_work(self):
        self.initialize()
        route = dict(topic="geometry", subtopic="triangles", expected_revision=1, expected_progress_revision=1)
        for change in (dict(drop_milestones=["angles"]), dict(suggested_sequence=["angles"]),
                       dict(add_milestones=[dict(id="angles", title="Duplicate")])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.engine.revise_plan(**route, **change)
        self.engine.revise_plan(**route, drop_milestones=["similarity"],
                                add_milestones=[dict(id="scale", title="Draw at half scale",
                                                     exit_criteria=["Explain the ratio"])])
        # A finished current item need not be studied again on a fresh read.
        progress = self.root / PROGRESS
        doc = yaml.safe_load(progress.read_bytes())
        doc["milestones"]["angles"]["status"] = "completed"
        progress.write_bytes(yaml.safe_dump(doc).encode())
        hint = self.engine.get_learning_context("geometry")["resume_hint"]
        self.assertEqual(hint["basis"], "suggested_sequence")
        self.assertEqual(hint["milestone"], "scale")
        self.assertEqual(hint["exit_criteria"], ["Explain the ratio"])
        self.assertEqual(self.engine.get_learning_context("geometry")["knowledge"], {})

    def test_partial_save_is_detectable_and_caught_replan_failure_restores_exact_bytes(self):
        def interrupt(path, text, *, create):
            if path.name == "progress.yaml":
                raise InterruptedError("Synthetic interruption")
            _atomic_write(path, text, create=create)

        self.initialize()
        before = {path: path.read_bytes() for path in self.root.rglob("*.yaml")}
        with patch("scripts.local_learning_os._atomic_write", side_effect=interrupt):
            with self.assertRaises(InterruptedError):
                self.engine.revise_plan("geometry", expected_revision=1, expected_progress_revision=1,
                                        suggested_sequence=["similarity", "angles"])
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.rglob("*.yaml")})
        self.assertEqual(self.engine.inspect_setup("geometry", "triangles")["status"], "complete")
        with patch("scripts.local_learning_os._atomic_write", side_effect=interrupt):
            with self.assertRaises(InterruptedError):
                self.engine.append_subtopic("geometry", "arcs", "Arcs", "Measure angles")
        self.assertFalse(any((self.root / "topics/geometry/subtopics/arcs").glob("*.yaml")))
        self.assertEqual(self.engine.inspect_setup("geometry", "arcs")["status"], "absent")
        self.assertEqual(self.engine.list_learning_state()["incomplete_setups"], [])
        # A process exit between publications cannot run the in-process rollback.
        def crash(path, text, *, create):
            if path.name == "progress.yaml":
                raise SystemExit
            _atomic_write(path, text, create=create)

        with patch("scripts.local_learning_os._atomic_write", side_effect=crash), self.assertRaises(SystemExit):
            self.engine.init_topic("shapes", "Shapes", "Compare diagrams", subtopic="arcs")
        reopened = LocalLearningOS(self.root)
        status = reopened.inspect_setup("shapes", "arcs")
        self.assertEqual(status["status"], "incomplete")
        self.assertIn("topics/shapes/goal.yaml", status["missing"])
        self.assertIn("topics/shapes/plan.yaml", status["present"])
        self.assertIn("shapes", {row["topic"] for row in reopened.list_learning_state()["incomplete_setups"]})
        partial = self.root / "topics/shapes/plan.yaml"
        contents = partial.read_bytes()
        with self.assertRaises(FileExistsError):
            reopened.init_topic("shapes", "Other", "Do not overwrite")
        self.assertEqual(partial.read_bytes(), contents)
        partial.write_text("invalid", encoding="utf-8")
        self.assertEqual(reopened.inspect_setup("shapes")["status"], "needs_review")

    def test_changed_file_during_rollback_is_preserved_and_mixed_plan_blocks_checkpoint(self):
        self.initialize()
        plan = self.root / "topics/geometry/subtopics/triangles/plan.yaml"
        foreign = yaml.safe_load(plan.read_bytes())
        foreign.update(revision=3)
        other_bytes = yaml.safe_dump(foreign).encode()

        def change_before_failure(path, text, *, create):
            if path.name == "progress.yaml":
                plan.write_bytes(other_bytes)
                raise InterruptedError("Synthetic interruption")
            _atomic_write(path, text, create=create)

        with patch("scripts.local_learning_os._atomic_write", side_effect=change_before_failure):
            with self.assertRaisesRegex(ValueError, "Partial save"):
                self.engine.revise_plan("geometry", subtopic="triangles", expected_revision=1,
                                        expected_progress_revision=1, suggested_sequence=["similarity", "angles"])
        self.assertEqual(plan.read_bytes(), other_bytes)
        self.assertEqual(self.engine.inspect_setup("geometry", "triangles")["status"], "needs_review")
        self.assertNotIn("resume_hint", self.engine.get_learning_context("geometry"))
        with self.assertRaisesRegex(ValueError, "linked plan"):
            self.engine.save_checkpoint("geometry", "triangles", expected_revision=1, return_point="Review")
        self.assertFalse(self.engine.validate_instance_local()["ok"])

    def test_interrupted_unit_and_topic_replans_agree_across_all_resume_views(self):
        self.initialize()
        self.engine.append_subtopic("geometry", "circles", "Circles", "Draw")
        self.engine.save_checkpoint("geometry", "triangles", expected_revision=1, return_point="Match angles")
        self.assertIn("primary_resume", self.engine.get_learning_context("geometry"))
        for base in ("topics/geometry/subtopics/triangles", "topics/geometry"):
            with self.subTest(base=base):
                path = self.root / base / "plan.yaml"
                old = path.read_bytes()
                path.write_bytes(yaml.safe_dump(yaml.safe_load(old) | {"revision": 2}).encode())
                fresh = LocalLearningOS(self.root)
                self.assertEqual(fresh.inspect_setup("geometry", "triangles")["status"], "needs_review")
                issue, = fresh.list_learning_state()["incomplete_setups"]
                self.assertEqual(issue["status"], "needs_review")
                for unit in (None, "triangles"):
                    context = fresh.get_learning_context("geometry", unit)
                    self.assertIn(base, context["setup_issue"])
                    self.assertNotIn("primary_resume", context)
                    self.assertNotIn("resume_hint", context)
                    if unit:
                        self.assertEqual(context["subtopic_progress"]["resume"]["return_point"]["focus"], "Match angles")
                self.assertFalse(fresh.validate_instance_local()["ok"])
                path.write_bytes(old)
        self.assertEqual(self.engine.list_learning_state()["incomplete_setups"], [])

    def test_scalar_current_milestone_keeps_the_whole_id_on_resume(self):
        self.initialize()
        path = self.root / PROGRESS
        state = yaml.safe_load(path.read_bytes())
        for position in ("similarity", ["similarity"]):
            with self.subTest(position=position):
                state["current"]["milestone"] = position
                stored = yaml.safe_dump(state).encode()
                path.write_bytes(stored)
                fresh = LocalLearningOS(self.root)
                self.assertTrue(fresh.validate_instance_local()["ok"])
                hint = fresh.get_learning_context("geometry")["resume_hint"]
                self.assertEqual((hint["basis"], hint["milestone"]), ("current_milestone", "similarity"))
                unit = fresh.list_learning_state()["topics"][0]["subtopics"][0]
                self.assertEqual(unit["current_milestone"], ["similarity"])
                self.assertEqual(path.read_bytes(), stored)

    def test_dropped_milestone_does_not_become_a_current_or_suggested_checkpoint(self):
        self.initialize()
        self.engine.append_subtopic("geometry", "circles", "Circles", "Draw")
        self.engine.revise_plan("geometry", subtopic="triangles", expected_revision=1, expected_progress_revision=1,
                                drop_milestones=["similarity"])
        path = self.root / PROGRESS
        before = path.read_bytes()
        args = dict(topic="geometry", subtopic="triangles", expected_revision=2, return_point="Review")
        for override in ({"current_milestone": "similarity"}, {"milestone_updates": {"angles": "dropped"}},
                         {"return_point": {"milestone": "similarity", "focus": "Review"}},
                         {"milestone_updates": {"similarity": "planned"}, "current_milestone": "similarity"}):
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "dropped"):
                self.engine.save_checkpoint(**(args | override))
            self.assertEqual(path.read_bytes(), before)
        historical = yaml.safe_load(before)
        historical["resume"]["return_point"] = {"milestone": "similarity", "focus": "Prior focus"}
        path.write_bytes(yaml.safe_dump(historical).encode())
        fresh = LocalLearningOS(self.root)
        overview = fresh.get_learning_context("geometry")
        self.assertNotIn("primary_resume", overview)
        self.assertNotIn("resume_hint", overview)
        self.assertIn("dropped", overview["setup_issue"])
        self.assertEqual(fresh.get_learning_context("geometry", "triangles")["subtopic_progress"], historical)
        self.assertEqual(fresh.list_learning_state()["incomplete_setups"][0]["status"], "needs_review")
        self.assertIn("reference.dropped_checkpoint", {f["code"] for f in fresh.validate_instance_local()["errors"]})
        fresh.save_checkpoint(**args, current_milestone="angles")
        self.assertTrue(fresh.validate_instance_local()["ok"])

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
                                                   expected_revision=1, support_evidence_refs=[evidence, evidence])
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
        self.assertEqual(result["topic_plan_revision"], before["topic_plan"]["revision"])
        self.assertEqual(result["checkpoint_target"], {"topic": "geometry", "subtopic": "circles"})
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
        added = self.engine.append_subtopic(*args)
        self.assertEqual(added["topic_plan_revision"], 3)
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

    def test_windows_reserved_names_in_slugs_paths_and_evidence_domains(self):
        with warnings.catch_warnings(action="error", category=DeprecationWarning):
            with self.assertRaisesRegex(ValueError, "slug"):
                self.engine.init_topic("lpt1", "Title", "Purpose")
            with self.assertRaisesRegex(ValueError, "Invalid Instance path"):
                self.engine._path("learner/knowledge/AUX.yaml")
            self.initialize()
            key = self.engine.record_evidence(
                "geometry", "triangles", summary="Compare figures", concept="similarity",
            )["evidence_id"]
            path = self.root / "evidence" / f"{key}.yaml"
            record = yaml.safe_load(path.read_text(encoding="utf-8"))
            record["targets"] = [dict(record["targets"][0], domain=name) for name in ("com1", "com10")]
            path.write_text(yaml.safe_dump(record), encoding="utf-8")
            with patch.object(self.engine, "_read", wraps=self.engine._read) as read:
                self.engine.get_learning_context("geometry")
            reads = [call.args[0] for call in read.call_args_list]
            self.assertNotIn("learner/knowledge/com1.yaml", reads)
            self.assertIn("learner/knowledge/com10.yaml", reads)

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
        self.assertEqual(trace["knowledge_cues"], self.engine.list_learning_state()["knowledge"])
        self.assertTrue(trace["knowledge_cues"][0]["needs_attention"])
        self.assertEqual(trace["knowledge_cues"][0]["support_trace"], "classified_support")
        self.assertNotIn(support, [item["id"] for item in trace["recent_evidence"]])
        self.assertNotIn(challenge, [item["id"] for item in trace["recent_evidence"]])
        with patch.object(self.engine, "_read", wraps=self.engine._read) as reads:
            self.assertEqual(self.engine.read_evidence(support)["evidence"]["observation"]["assistance"],
                             "Used a lookup table")
            self.assertEqual(self.engine.read_evidence(challenge)["evidence"]["context"]["topic"], "compute")
            self.assertEqual([call.args[0] for call in reads.call_args_list],
                             [f"evidence/{support}.yaml", f"evidence/{challenge}.yaml"])
            reads.reset_mock()
            skipped = self.engine.get_learning_context("trace", recent_evidence_limit=0)
            self.assertFalse(any(call.args[0].startswith("evidence/") for call in reads.call_args_list))
            self.assertEqual(skipped["knowledge_cues"][0]["support_trace"], "not_checked")
            self.assertTrue(skipped["knowledge_cues"][0]["needs_attention"])
            self.assertEqual(skipped["knowledge"], trace["knowledge"])
        interpretation = self.engine.read_evidence(copied)["evidence"]["interpretation"]
        self.assertEqual(interpretation, dict(direction="deferred", diagnosticity="low", novelty="low", confidence="low"))
        with self.assertRaisesRegex(ValueError, "direction 'deferred' cannot populate support"):
            self.engine.reconcile_knowledge(**claim, state="supported", expected_revision=1, support_evidence_refs=[copied])
        self.assertTrue(self.engine.list_learning_state()["knowledge"][0]["needs_attention"])
        self.engine.reconcile_knowledge(**claim, state="supported", expected_revision=1)
        challenged = self.engine.get_learning_context("trace")["knowledge_cues"]
        self.assertEqual(challenged, self.engine.list_learning_state()["knowledge"])
        self.assertTrue(challenged[0]["needs_attention"])
        self.engine.reconcile_knowledge(**claim, state="supported", expected_revision=2, challenge_evidence_refs=[])
        positive = self.engine.list_learning_state()["knowledge"][0]
        self.assertFalse(positive["needs_attention"])
        self.assertEqual(positive["support_trace"], "classified_support")
        self.assertEqual(self.engine.get_learning_context("compute", "tokens")["knowledge_cues"], [positive])
        (self.root / "evidence" / f"{support}.yaml").unlink()
        self.assertEqual(self.engine.read_evidence(support), dict(evidence_id=support, found=False, evidence=None))
        partial = self.engine.list_learning_state()["knowledge"][0]
        self.assertTrue(partial["needs_attention"])
        self.assertEqual(partial["support_trace"], "missing_reference")
        self.assertEqual(self.engine.get_learning_context("trace")["knowledge_cues"], [partial])
        weak = self.engine.record_evidence(
            "trace", "tokens", **target, summary="Followed the worked trace", direction="support",
            confidence="low",
        )["evidence_id"]
        for revision, (citations, status) in enumerate((([weak], "weak_or_unclassified"), ([], "uncited")), 3):
            self.engine.reconcile_knowledge(**claim, state="supported", expected_revision=revision,
                                            support_evidence_refs=citations)
            summary = self.engine.list_learning_state()["knowledge"][0]
            self.assertEqual(summary["state"], "supported")
            self.assertTrue(summary["needs_attention"])
            self.assertEqual(summary["support_trace"], status)
            self.assertEqual(self.engine.get_learning_context("trace")["knowledge_cues"], [summary])
        uncited = self.engine.get_learning_context("trace", recent_evidence_limit=0)
        self.assertEqual(uncited["knowledge_cues"][0]["support_trace"], "uncited")

    def test_curriculum_links_are_checked_before_save_and_can_be_repaired(self):
        ref = dict(type="curriculum_node", domain="modern-language-models", id="training.pretraining")
        created = self.engine.init_topic("models", "Models", "Compare two prompts", subtopic="tokens",
                                         milestones=[dict(id="compare", title="Compare", curriculum_refs=[ref])])
        self.assertEqual(created["curriculum_check"], "resolved")
        self.assertTrue(self.engine.validate_instance_local()["ok"])
        path = self.root / "topics/models/subtopics/tokens/plan.yaml"
        plan = yaml.safe_load(path.read_text(encoding="utf-8"))
        plan["plan"]["milestones"][0]["curriculum_refs"][0]["id"] = "missing"
        path.write_text(yaml.safe_dump(plan), encoding="utf-8")
        validation = self.engine.validate_instance_local()
        self.assertFalse(validation["ok"])
        self.assertEqual(validation["mode"], "local")
        self.assertEqual(validation["runtime_authority"], "not_checked")
        self.assertIn("reference.curriculum_node", {issue["code"] for issue in validation["errors"]})
        context = self.engine.get_learning_context("models")
        self.assertEqual(context["unresolved_curriculum_refs"][0]["reference_id"], "missing")
        self.engine.revise_plan("models", subtopic="tokens", expected_revision=1, expected_progress_revision=1,
                                curriculum_refs={"compare": [ref]})
        self.assertTrue(self.engine.validate_instance_local()["ok"])
        context = self.engine.get_learning_context("models")
        self.assertEqual(context["subtopic_progress"]["plan_revision"], 2)
        self.assertEqual(context["curriculum_assets"][0]["node_id"], ref["id"])

    def test_bad_links_are_rejected_before_materializing_any_topic_or_unit(self):
        def route(domain, key):
            return [dict(id="step", title="Explain", curriculum_refs=[dict(type="curriculum_node", domain=domain, id=key)])]

        for domain in ("missing", "modern-language-models"):
            with self.subTest(domain=domain), self.assertRaisesRegex(ValueError, "reference.curriculum"):
                self.engine.init_topic("models", "Models", "Compare", subtopic="tokens",
                                       milestones=route(domain, "unknown"))
            self.assertFalse(self.root.exists())
        self.initialize()
        with self.assertRaisesRegex(ValueError, "reference.curriculum"):
            self.engine.append_subtopic("geometry", "arcs", "Arcs", "Compare", milestones=route("math", "missing"))
        self.assertEqual(self.engine.get_learning_context("geometry")["topic_progress"]["revision"], 1)
        self.assertFalse((self.root / "topics/geometry/subtopics/arcs").exists())

    def test_effective_curriculum_matches_local_validation_with_aliases_and_extension(self):
        def put(path, data):
            path = self.root / path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(yaml.safe_dump(data).encode())

        domain = "modern-language-models"
        put("curriculum/local/logic/curriculum.yaml", dict(
            schema_version="0.3", document_type="curriculum", domain={"id": "logic"}, curriculum_version="1.0",
            nodes={"step": {"title": "One step", "kind": "concept"}}, aliases={"first": "step"},
        ))
        extension = dict(schema_version="0.4", document_type="curriculum_extension", domain=domain,
                         base_version="0.2", extension_revision=1, nodes={"extra": {"kind": "skill", "title": "Compare"}},
                         aliases={"compare": {"to": "extra"}})
        put("curriculum/extensions/extra.yaml", extension)
        links = [dict(type="curriculum_node", domain=d, id=key) for d, key in [(domain, "compare"), ("logic", "first")]]
        milestones = [dict(id="check", title="Test a premise", curriculum_refs=links)]
        self.engine.init_topic("task", "Task", "Check a premise", subtopic="test", milestones=milestones)
        assets = self.engine.get_learning_context("task", include_probe_pointers=True)["curriculum_assets"]
        self.assertEqual([item["node_id"] for item in assets], ["extra", "step"])
        self.assertTrue(all(item["curriculum_source"] == "instance" for item in assets))
        self.assertTrue(self.engine.validate_instance_local()["ok"])
        put("curriculum/extensions/extra.yaml", extension | {"base_version": "old"})
        with self.assertRaisesRegex(ValueError, "extension_base_version"):
            self.engine.append_subtopic("task", "later", "Later", "Revisit", milestones=milestones)

    def test_old_extension_cannot_block_reading_a_checkpoint_or_relax_link_validation(self):
        domain = "modern-language-models"
        ref = dict(type="curriculum_node", domain=domain, id="training.pretraining")
        milestones = [dict(id="task", title="Compare", curriculum_refs=[ref])]
        self.engine.init_topic("models", "Models", "Compare", subtopic="loss", milestones=milestones)
        self.engine.save_checkpoint("models", "loss", expected_revision=1, return_point="Compare losses")
        extension = self.root / "curriculum/extensions/old.yaml"
        extension.parent.mkdir(parents=True)
        extension.write_bytes(yaml.safe_dump(dict(schema_version="0.4", document_type="curriculum_extension",
            domain=domain, base_version="old", extension_revision=1)).encode())
        for limit in (0, 1):
            context = LocalLearningOS(self.root).get_learning_context("models", recent_evidence_limit=limit)
            self.assertEqual(context["resume_hint"]["focus"], "Compare losses")
            issue, = context["curriculum_issues"]
            self.assertEqual(issue["code"], "instance.extension_base_version")
            self.assertEqual(issue["path"], "curriculum/extensions/old.yaml")
            self.assertEqual(context["subtopic_plan"]["plan"]["milestones"], [milestones[0] | {"exit_criteria": []}])
        with self.assertRaisesRegex(ValueError, "extension_base_version"):
            self.engine.append_subtopic("models", "second", "Next", "Try", milestones=milestones)
        self.assertFalse((self.root / "topics/models/subtopics/second").exists())
        self.engine.revise_plan("models", subtopic="loss", expected_revision=1, expected_progress_revision=2,
                                curriculum_refs={"task": []})
        self.assertNotIn("curriculum_issues", self.engine.get_learning_context("models"))
        self.assertFalse(self.engine.validate_instance_local()["ok"])

    def test_scoped_reports_survive_removal_of_the_only_curriculum_link(self):
        target = dict(domain="modern-language-models", concept="loss", capability="explanation")
        ref = dict(type="curriculum_node", domain=target["domain"], id="training.pretraining")
        self.engine.init_topic("models", "Models", "Compare", subtopic="loss",
                               milestones=[dict(id="task", title="Compare", curriculum_refs=[ref])])
        source = self.engine.record_evidence("models", "loss", **target, summary="Compared predictions",
            direction="support", diagnosticity="high", confidence="high")["evidence_id"]
        self.engine.reconcile_knowledge(**target, state="supported", confidence="high", basis_summary="One task",
                                        support_evidence_refs=[source])
        report = self.engine.reinterpret_evidence(source, **target, summary="The solution was visible",
            direction="neutral", diagnosticity="low", confidence="high")
        self.engine.record_evidence("models", "loss", summary="Later activity")
        self.engine.revise_plan("models", subtopic="loss", expected_revision=1, expected_progress_revision=1,
                                curriculum_refs={"task": []})
        fresh = LocalLearningOS(self.root)
        for _ in range(2):
            context = fresh.get_learning_context("models", recent_evidence_limit=1)
            self.assertEqual(context["knowledge_cues"], fresh.list_learning_state()["knowledge"])
            cue, = context["knowledge_cues"]
            self.assertTrue(cue["needs_attention"])
            self.assertEqual(cue["related_interpretation_ids"], [report["evidence_id"]])
        fresh.init_topic("other", "Other", "Another task", subtopic="start")
        self.assertEqual(fresh.get_learning_context("other")["knowledge"], {})

    def test_reinterpretation_links_one_performance_and_reopens_reliance_after_new_information(self):
        self.initialize()
        target = dict(domain="geometry", concept="angles", capability="explanation")
        original = self.engine.record_evidence("geometry", "triangles", **target,
                                               summary="Explained an angle pair")["evidence_id"]
        path = self.root / f"evidence/{original}.yaml"
        before = path.read_bytes()
        args = dict(**target, summary="Justified both angles before feedback", direction="support",
                    diagnosticity="medium", confidence="medium")
        with self.assertRaisesRegex(ValueError, "does not exactly target"):
            self.engine.reinterpret_evidence(original, **(args | {"concept": "sides"}))
        review = self.engine.reinterpret_evidence(original, **args)
        self.assertFalse(review["independent_performance"])
        self.assertFalse(review["knowledge_updated"])
        report = review["evidence_id"]
        self.assertRegex(report, r"^evi_\d{8}T\d{6}_[a-f0-9]{32}$")
        with patch("scripts.local_learning_os.datetime") as clock:
            clock.now.return_value = datetime(2099, 1, 1, tzinfo=UTC)
            retry = LocalLearningOS(self.root).reinterpret_evidence(original, **args)
        self.assertTrue(retry["unchanged"])
        self.assertEqual(retry["evidence_id"], report)
        with self.assertRaisesRegex(ValueError, "original observation"):
            self.engine.reinterpret_evidence(report, **args)
        judgment = dict(**target, state="supported", confidence="medium", basis_summary="Comparison explained")
        with self.assertRaisesRegex(ValueError, "direction"):
            self.engine.reconcile_knowledge(**judgment, challenge_evidence_refs=[report])
        self.engine.reconcile_knowledge(**judgment, support_evidence_refs=[report])
        context = self.engine.get_learning_context("geometry")
        self.assertFalse(context["knowledge_cues"][0]["needs_attention"])
        self.assertEqual(self.engine.read_evidence(report)["evidence"]["observation"]["source_evidence_id"], original)
        corrected = self.engine.reinterpret_evidence(original, **(args | dict(
            direction="neutral", summary="The learner reported seeing a hint in the diagram.")))
        for i in range(2):
            self.engine.record_evidence("geometry", "triangles", summary=f"Another activity {i}")
        after = LocalLearningOS(self.root).get_learning_context("geometry", recent_evidence_limit=1)
        self.assertEqual(after["knowledge"], context["knowledge"])
        cue, = after["knowledge_cues"]
        self.assertTrue(cue["needs_attention"])
        self.assertEqual(cue["related_interpretation_ids"], [corrected["evidence_id"]])
        duplicate = self.engine.reinterpret_evidence(original, **(args | {"summary": "Same drawing, same response"}))
        with self.assertRaisesRegex(ValueError, "one observation"):
            self.engine.reconcile_knowledge(**judgment, expected_revision=1,
                                            support_evidence_refs=[report, duplicate["evidence_id"]])
        self.engine.remove_knowledge_claim(**target, expected_revision=1)
        self.assertEqual(self.engine.get_learning_context("geometry")["knowledge_cues"], [])
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(self.engine.validate_instance_local()["ok"])

    def test_imported_duplicate_and_orphan_reports_remain_readable_but_are_flagged(self):
        self.initialize()
        target = dict(domain="geometry", concept="angles", capability="explanation")
        quality = dict(direction="support", confidence="high", diagnosticity="medium")
        original = self.engine.record_evidence("geometry", "triangles", **target, **quality,
                                               summary="Named angles")["evidence_id"]
        report = self.engine.reinterpret_evidence(original, **target, **quality, summary="Justified angles")["evidence_id"]
        claim = dict(**target, state="supported", confidence="medium", basis_summary="One drawing")
        self.engine.reconcile_knowledge(**claim, support_evidence_refs=[report])
        knowledge = self.root / "learner/knowledge/geometry.yaml"
        doc = yaml.safe_load(knowledge.read_bytes())
        doc["concepts"]["angles"]["capabilities"]["explanation"]["evidence_refs"]["support"].append(original)
        knowledge.write_bytes(yaml.safe_dump(doc).encode())
        fresh = LocalLearningOS(self.root)
        def assert_problem(trace):
            self.assertIn("reference." + trace, {i["code"] for i in fresh.validate_instance_local()["errors"]})
            cue, = fresh.get_learning_context("geometry")["knowledge_cues"]
            self.assertEqual(cue["support_trace"], trace)
            self.assertTrue(cue["needs_attention"])
            self.assertEqual(fresh.list_learning_state()["knowledge"], [cue])
            self.assertTrue(fresh.read_evidence(report)["found"])
        assert_problem("duplicate_source")
        fresh.reconcile_knowledge(**claim, support_evidence_refs=[report], expected_revision=1)
        self.assertTrue(fresh.validate_instance_local()["ok"])
        original_path = self.root / "evidence" / (original + ".yaml")
        raw = original_path.read_bytes()
        original_path.unlink()
        assert_problem("missing_reference")
        fresh.remove_knowledge_claim(**target, expected_revision=2)
        self.assertFalse(fresh.validate_instance_local()["ok"])
        original_path.write_bytes(raw)
        self.assertTrue(fresh.validate_instance_local()["ok"])

    def test_exact_legacy_fixture_can_be_replanned_without_normalizing_its_other_files(self):
        from tests import test_instance_validator as fixture

        core = fixture.make_core(self.root.parent / "core")
        fixture.make_instance(self.root)
        spec = fixture.InstanceValidationTests()
        fixture.write_full_state(self.root, curriculum_refs=spec.valid_refs(f"{fixture.DOMAIN}.foundation"),
                                 provenance=spec.valid_legacy_provenance(), handoff_ref=spec.handoff_ref_ok())
        engine = LocalLearningOS(self.root, core_root=core)
        before = {path: path.read_bytes() for path in self.root.rglob("*.yaml")}
        self.assertTrue(engine.validate_instance_local()["ok"])
        topic, unit = "modern-language-models", "language-modeling"
        engine.set_primary_subtopic(topic, unit, expected_revision=1)
        engine.revise_plan(topic, expected_revision=1, expected_progress_revision=2,
                           add_milestones=[{"id": "route", "title": "Route"}])
        engine.revise_plan(topic, subtopic=unit, expected_revision=1, expected_progress_revision=1,
                           curriculum_refs={"m1": spec.valid_refs(f"{fixture.DOMAIN}.alias")})
        fresh = LocalLearningOS(self.root, core_root=core)
        context = fresh.get_learning_context(topic)
        self.assertEqual(context["curriculum_assets"][0]["node_id"], f"{fixture.DOMAIN}.foundation")
        self.assertEqual(context["subtopic_progress"]["milestones"], {})
        self.assertTrue(fresh.validate_instance_local()["ok"])
        for path, original in before.items():
            if path.name not in ("plan.yaml", "progress.yaml"):
                self.assertEqual(path.read_bytes(), original)

    def test_old_text_observation_is_still_discoverable_and_can_receive_a_linked_interpretation(self):
        self.initialize()
        observed = self.engine.record_evidence("geometry", "triangles", summary="Named two sides")["evidence_id"]
        path = self.root / "evidence" / (observed + ".yaml")
        doc = yaml.safe_load(path.read_bytes())
        doc["observation"] = "Named two sides"
        path.write_bytes(yaml.safe_dump(doc).encode())
        self.assertEqual(self.engine.list_learning_state()["evidence"]["latest_ids"], [observed])
        self.assertEqual(self.engine.get_learning_context("geometry")["recent_evidence"][0]["observation"],
                         "Named two sides")
        review = self.engine.reinterpret_evidence(observed, domain="geometry", concept="sides",
            capability="recognition", summary="Identified both without labels",
            direction="support", confidence="medium", diagnosticity="medium")
        self.assertEqual(review["source_evidence_id"], observed)

    def test_recent_reads_reuse_only_unchanged_scope_and_order_metadata(self):
        self.initialize()
        self.engine.init_topic("other", "Other", "Practice", subtopic="steps")
        for i in range(12):
            topic, unit = ("geometry", "triangles") if i % 3 == 0 else ("other", "steps")
            self.engine.record_evidence(topic, unit, summary=f"Observation {i}")
        full = self.engine.get_learning_context("geometry", recent_evidence_limit=20)["recent_evidence"]
        self.assertEqual(len(full), 4)
        with patch.object(self.engine, "_read", wraps=self.engine._read) as reads:
            actual = self.engine.get_learning_context("geometry", recent_evidence_limit=1)["recent_evidence"]
        self.assertEqual(actual, full[:1])
        self.assertEqual(sum(call.args[0].startswith("evidence/") for call in reads.call_args_list), 1)
        latest = self.root / "evidence" / (actual[0]["id"] + ".yaml")
        latest.unlink()
        item = full[-1]
        path = self.root / "evidence" / (item["id"] + ".yaml")
        item["observed_at"] = "2099-01-01T00:00:00+00:00"
        path.write_bytes(yaml.safe_dump(item).encode())
        self.assertEqual(self.engine.get_learning_context("geometry", recent_evidence_limit=1)["recent_evidence"], [item])
        self.assertEqual(self.engine.list_learning_state(), LocalLearningOS(self.root).list_learning_state())

    def test_create_without_link_support_never_exposes_an_incomplete_file(self):
        for code in (1, 5, 17, 50, 1314):
            path = self.root / f"document-{code}.yaml"
            error = OSError("hard links unavailable")
            error.winerror = code
            with (self.subTest(code=code), patch("scripts.local_learning_os.os.link", side_effect=error),
                  patch("scripts.local_learning_os.os.rename", wraps=os.rename) as rename):
                with patch.object(Path, "unlink", side_effect=PermissionError("no cleanup")):
                    self.assertTrue(_atomic_write(path, "complete: true\n", create=True))
                self.assertEqual(path.read_bytes(), b"complete: true\n")
                source, target = rename.call_args.args
                self.assertEqual((source.parent, target), (path.parent, path))
                self.assertFalse(list(path.parent.glob(".los-*")))

    def test_create_cannot_replace_a_file_published_during_link_failure(self):
        path = self.root / "winner.yaml"

        def competing_writer(temporary, target):
            self.assertEqual(Path(temporary).read_bytes(), b"second")
            Path(target).write_bytes(b"first")
            error = PermissionError("hard links denied")
            error.winerror = 5
            raise error

        with patch("scripts.local_learning_os.os.link", side_effect=competing_writer):
            with self.assertRaises(FileExistsError):
                _atomic_write(path, "second", create=True)
        self.assertEqual(path.read_bytes(), b"first")
        self.assertFalse(list(path.parent.glob(".los-*")))

    def test_non_windows_platform_is_rejected_without_writing(self):
        existing = self.root / "existing.yaml"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_bytes(b"keep: true\n")
        target = self.root / "new.yaml"
        with (patch("scripts.local_learning_os.os.name", "posix"),
              patch("scripts.local_learning_os.os.link") as link,
              patch("scripts.local_learning_os.os.rename") as rename):
            with self.assertRaisesRegex(NotImplementedError, "Windows"):
                _atomic_write(target, "new: true\n", create=True)
            with self.assertRaisesRegex(NotImplementedError, "Windows"):
                _atomic_write(existing, "replace: true\n", create=False)
            with self.assertRaisesRegex(NotImplementedError, "Windows"):
                self.engine.record_evidence("geometry", "triangles", summary="Blocked")
            link.assert_not_called()
            rename.assert_not_called()
        self.assertFalse(target.exists())
        self.assertEqual(existing.read_bytes(), b"keep: true\n")
        self.assertFalse((self.root / "evidence").exists())
        self.assertFalse(list(self.root.glob(".los-*")))

    def test_attempt_id_replays_matches_rejects_conflicts_and_separates_attempts(self):
        self.initialize()
        self.engine.append_subtopic("geometry", "circles", "Circles", "Compare radii", domain="geometry")
        unrelated = self.engine.record_evidence("geometry", "triangles", summary="Earlier observation")["evidence_id"]
        args = dict(topic="geometry", subtopic="triangles", summary="Explained matching angles",
                    domain="geometry", concept="angles", capability="explanation",
                    assistance="Used a diagram", direction="support", diagnosticity="medium", confidence="medium")
        first = self.engine.record_evidence(**args, attempt_id="try-001")
        self.assertTrue(first["yaml_saved"])
        self.assertRegex(first["evidence_id"], r"^evi_\d{8}T\d{6}_[a-f0-9]{32}$")
        path = self.root / f"evidence/{first['evidence_id']}.yaml"
        before = path.read_bytes()

        reopened = LocalLearningOS(self.root)
        with (patch("scripts.local_learning_os.datetime") as clock,
              patch("scripts.local_learning_os.subprocess.run") as git,
              patch.object(reopened, "_read_evidence", wraps=reopened._read_evidence) as reads):
            clock.now.return_value = datetime(2099, 1, 1, tzinfo=UTC)
            replay = reopened.record_evidence(**args, attempt_id="try-001", auto_commit=True)
            inferred = reopened.record_evidence(**(args | {"domain": None}), attempt_id="try-001", auto_commit=True)
            git.assert_not_called()
            self.assertNotIn(unrelated, [call.args[0] for call in reads.call_args_list])
        for result in (replay, inferred):
            self.assertTrue(result["unchanged"])
            self.assertFalse(result["yaml_saved"])
            self.assertEqual(result["changed_paths"], [])
            self.assertEqual(result["git_status"], "unchanged")
            self.assertEqual(result["evidence_id"], first["evidence_id"])

        for override in (
            {"summary": "Changed summary"},
            {"subtopic": "circles"},
            {"direction": "challenge"},
            {"assistance": None},
            {"objective": "Different objective"},
            {"concept": "similarity"},
            {"diagnosticity": "high"},
        ):
            with (self.subTest(override=override),
                  patch("scripts.local_learning_os.subprocess.run") as git):
                with self.assertRaisesRegex(ValueError, "Conflicting evidence for attempt_id"):
                    reopened.record_evidence(**(args | override), attempt_id="try-001", auto_commit=True)
                git.assert_not_called()
        self.assertEqual(path.read_bytes(), before)

        second = reopened.record_evidence(**args, attempt_id="try-002")
        self.assertNotEqual(second["evidence_id"], first["evidence_id"])
        unnumbered = reopened.record_evidence(**args)
        self.assertNotIn(unnumbered["evidence_id"], {first["evidence_id"], second["evidence_id"]})
        self.assertEqual(reopened.list_learning_state()["evidence"]["total_count"], 4)

        for bad in ("", "   ", "../escape", "a/b", r"a\b", "a:b", "a..b", "a" * 129, 123, True):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "attempt_id"):
                reopened.record_evidence(**args, attempt_id=bad)

        self.assertTrue(reopened.validate_instance_local()["ok"])

    def test_concurrent_same_attempt_id_writes_once(self):
        self.initialize()
        ready = Barrier(2, timeout=5)
        args = dict(topic="geometry", subtopic="triangles", summary="Matched both angles", attempt_id="race-001")

        def submit(_):
            engine = LocalLearningOS(self.root)
            ready.wait()
            return engine.record_evidence(**args)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(submit, range(2)))
        self.assertEqual(outcomes[0]["evidence_id"], outcomes[1]["evidence_id"])
        self.assertEqual(sum(bool(item["yaml_saved"]) for item in outcomes), 1)
        self.assertEqual(sum(bool(item.get("unchanged")) for item in outcomes), 1)
        self.assertEqual(self.engine.list_learning_state()["evidence"]["total_count"], 1)

    def test_attempt_id_ignores_unnumbered_pending_hard_link(self):
        self.initialize()
        probe = self.root / "hard-link-fixture"
        try:
            os.link(self.root / "config/instance.yaml", probe)
        except OSError as error:
            if getattr(error, "winerror", None) not in _WINDOWS_LINK_UNAVAILABLE:
                raise
            self.skipTest("Hard links unavailable on this volume")
        probe.unlink()
        args = dict(topic="geometry", subtopic="triangles", summary="Same description")
        with patch.object(Path, "unlink", side_effect=PermissionError("Synthetic cleanup failure")):
            unnumbered = self.engine.record_evidence(**args)
        self.assertEqual(unnumbered["cleanup_status"], "incomplete")
        numbered = LocalLearningOS(self.root).record_evidence(**args, attempt_id="fresh-attempt")
        self.assertNotEqual(numbered["evidence_id"], unnumbered["evidence_id"])
        self.assertEqual(self.engine.list_learning_state()["evidence"]["total_count"], 2)

    def test_numbered_attempt_and_unnumbered_residuals_stay_separate(self):
        self.initialize()
        args = dict(topic="geometry", subtopic="triangles", summary="Same description")
        with (patch("scripts.local_learning_os.os.link", side_effect=AssertionError("must not hard-link")),
              patch.object(Path, "unlink", side_effect=PermissionError("Synthetic cleanup failure"))):
            numbered = self.engine.record_evidence(**args, attempt_id="fixed-001")
        self.assertTrue(numbered["yaml_saved"])
        self.assertNotIn("cleanup_status", numbered)
        self.assertFalse(list((self.root / "evidence").glob(".los-*")))
        unnumbered = LocalLearningOS(self.root).record_evidence(**args)
        self.assertNotEqual(unnumbered["evidence_id"], numbered["evidence_id"])
        self.assertEqual(self.engine.list_learning_state()["evidence"]["total_count"], 2)

        # Even if a fixed-prefix temp hard link exists for the numbered record,
        # unnumbered recovery ignores it and records an independent attempt.
        evidence_path = self.root / f"evidence/{numbered['evidence_id']}.yaml"
        fixed_link = self.root / f"evidence/.los-fixed-{numbered['evidence_id']}.yaml.tmp-abc123"
        try:
            os.link(evidence_path, fixed_link)
        except OSError as error:
            if getattr(error, "winerror", None) not in _WINDOWS_LINK_UNAVAILABLE:
                raise
        else:
            try:
                second_unnumbered = LocalLearningOS(self.root).record_evidence(**args)
                self.assertNotIn(second_unnumbered["evidence_id"], {numbered["evidence_id"], unnumbered["evidence_id"]})
                self.assertTrue(fixed_link.exists())
                self.assertEqual(self.engine.list_learning_state()["evidence"]["total_count"], 3)
            finally:
                fixed_link.unlink(missing_ok=True)

        # Exclusive rename never overwrites a competing file and cleans up its temp file.
        winner = self.root / "evidence/winner.yaml"
        winner.write_bytes(b"winner: true\n")
        with self.assertRaises(FileExistsError):
            _atomic_write(winner, "second: true\n", create=True, exclusive_rename=True)
        self.assertEqual(winner.read_bytes(), b"winner: true\n")
        self.assertFalse(list((self.root / "evidence").glob(".los-fixed-winner*")))

        # Deterministic reinterpretations also publish via exclusive rename without os.link.
        with patch("scripts.local_learning_os.os.link", side_effect=AssertionError("must not hard-link")):
            review = self.engine.reinterpret_evidence(
                numbered["evidence_id"], domain="geometry", concept="angles", capability="explanation",
                summary="Independent review", direction="neutral", diagnosticity="low", confidence="medium",
            )
        self.assertEqual(review["source_evidence_id"], numbered["evidence_id"])

    def test_attempt_id_rejects_ambiguous_duplicates_and_incomplete_target(self):
        self.initialize()
        for bad_kwargs in (
            dict(domain="geometry"),
            dict(capability="derivation"),
            dict(capability=None),
            dict(capability=""),
        ):
            with self.subTest(bad_kwargs=bad_kwargs), self.assertRaisesRegex(ValueError, "require a concept"):
                self.engine.record_evidence("geometry", "triangles", summary="No concept",
                                            attempt_id="incomplete-001", **bad_kwargs)
        self.assertFalse((self.root / "evidence").exists())

        # Legacy unnumbered calls keep accepting domain or non-default capability without concept.
        legacy_a = self.engine.record_evidence("geometry", "triangles", summary="Legacy", domain="geometry")
        legacy_b = self.engine.record_evidence("geometry", "triangles", summary="Legacy", capability="derivation")
        self.assertNotEqual(legacy_a["evidence_id"], legacy_b["evidence_id"])

        # Numbered call without concept succeeds with omitted domain and default capability.
        plain = self.engine.record_evidence("geometry", "triangles", summary="No target", attempt_id="plain-001")
        replay = self.engine.record_evidence("geometry", "triangles", summary="No target", attempt_id="plain-001")
        self.assertTrue(replay["unchanged"])
        self.assertEqual(replay["evidence_id"], plain["evidence_id"])

        # Duplicate files sharing the same attempt_id suffix must fail as ambiguous.
        first_id = plain["evidence_id"]
        suffix = first_id.rsplit("_", 1)[1]
        dup_id = f"evi_20990101T000000_{suffix}"
        dup_doc = yaml.safe_load((self.root / f"evidence/{first_id}.yaml").read_text(encoding="utf-8"))
        dup_doc.update(id=dup_id, observed_at="2099-01-01T00:00:00+00:00")
        (self.root / f"evidence/{dup_id}.yaml").write_text(yaml.safe_dump(dup_doc, sort_keys=False), encoding="utf-8")
        before = set(p.name for p in (self.root / "evidence").glob("*.yaml"))
        with self.assertRaisesRegex(ValueError, "Ambiguous evidence for attempt_id"):
            self.engine.record_evidence("geometry", "triangles", summary="No target", attempt_id="plain-001")
        dup_doc["observation"]["summary"] = "Different"
        (self.root / f"evidence/{dup_id}.yaml").write_text(yaml.safe_dump(dup_doc, sort_keys=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Ambiguous evidence for attempt_id"):
            self.engine.record_evidence("geometry", "triangles", summary="No target", attempt_id="plain-001")
        self.assertEqual(set(p.name for p in (self.root / "evidence").glob("*.yaml")), before)

        # Duplicate files sharing the same reinterpretation suffix must also fail as ambiguous.
        review_args = dict(domain="geometry", concept="angles", capability="explanation",
                           summary="Reviewed", direction="neutral", diagnosticity="low", confidence="medium")
        review_id = self.engine.reinterpret_evidence(legacy_a["evidence_id"], **review_args)["evidence_id"]
        r_suffix = review_id.rsplit("_", 1)[1]
        r_dup_id = f"evi_20990101T000001_{r_suffix}"
        r_dup = yaml.safe_load((self.root / f"evidence/{review_id}.yaml").read_text(encoding="utf-8"))
        r_dup.update(id=r_dup_id, observed_at="2099-01-01T00:00:01+00:00")
        (self.root / f"evidence/{r_dup_id}.yaml").write_text(yaml.safe_dump(r_dup, sort_keys=False), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Ambiguous interpretation"):
            self.engine.reinterpret_evidence(legacy_a["evidence_id"], **review_args)

    def test_attempt_id_lost_git_confirmation_replays_without_catchup_commit(self):
        self.initialize()
        request = dict(name="record_evidence", arguments=dict(
            topic="geometry", subtopic="triangles", summary="Explained angles", attempt_id="lost-001",
        ))
        inside = subprocess.CompletedProcess([], 0, stdout="true", stderr="")
        failed = subprocess.CalledProcessError(1, ["git"], stderr="Synthetic commit failure")
        with patch("scripts.local_learning_os.subprocess.run", side_effect=[inside, inside, failed]):
            first = _call(self.engine, request, True)
        self.assertTrue(first.get("isError"), first)
        receipt = json.loads(first["content"][0]["text"])
        self.assertTrue(receipt["yaml_saved"])
        self.assertEqual(receipt["git_status"], "unconfirmed")
        self.assertEqual(receipt["changed_paths"], [f"evidence/{receipt['evidence_id']}.yaml"])

        with patch("scripts.local_learning_os.subprocess.run") as git:
            replayed = _call(LocalLearningOS(self.root), request, True)
            git.assert_not_called()
        self.assertFalse(replayed.get("isError"), replayed)
        data = json.loads(replayed["content"][0]["text"])
        self.assertTrue(data["unchanged"])
        self.assertFalse(data["yaml_saved"])
        self.assertEqual(data["changed_paths"], [])
        self.assertEqual(data["git_status"], "unchanged")
        self.assertEqual(data["evidence_id"], receipt["evidence_id"])
        self.assertEqual(self.engine.list_learning_state()["evidence"]["total_count"], 1)

    def test_unrelated_link_failure_is_not_retried_as_a_rename(self):
        path = self.root / "failed.yaml"
        error = OSError("write failure")
        error.winerror = 112
        with (patch("scripts.local_learning_os.os.link", side_effect=error),
              patch("scripts.local_learning_os.os.rename") as rename):
            with self.assertRaisesRegex(OSError, "write failure"):
                _atomic_write(path, "second", create=True)
            rename.assert_not_called()
        self.assertFalse(path.exists())
        self.assertFalse(list(path.parent.glob(".los-*")))

    def test_published_observation_survives_cleanup_failure_and_exact_retry(self):
        self.initialize()
        # Only a successful hard link leaves a second name after publication.
        probe = self.root / "hard-link-fixture"
        try:
            os.link(self.root / "config/instance.yaml", probe)
        except OSError as error:
            if os.name != "nt" or getattr(error, "winerror", None) not in _WINDOWS_LINK_UNAVAILABLE:
                raise
            self.skipTest("This cleanup fixture requires a second hard link to the same file")
        probe.unlink()
        request = dict(name="record_evidence", arguments=dict(topic="geometry", subtopic="triangles",
                                                             summary="Matched two angles"))
        def record():
            result = _call(LocalLearningOS(self.root), request, False)
            self.assertFalse(result.get("isError"), result)
            return json.loads(result["content"][0]["text"])

        with patch.object(Path, "unlink", side_effect=PermissionError("Synthetic cleanup failure")):
            receipt = record()
            self.assertTrue(receipt["yaml_saved"])
            self.assertEqual(receipt["cleanup_status"], "incomplete")
            self.assertEqual(receipt["cleanup_pending"], receipt["changed_paths"])
            self.assertEqual(record()["evidence_id"], receipt["evidence_id"])
        saved = self.engine.read_evidence(receipt["evidence_id"])["evidence"]
        self.assertEqual(saved["observation"]["summary"], "Matched two angles")
        recovered = record()
        self.assertEqual(recovered["evidence_id"], receipt["evidence_id"])
        self.assertTrue(recovered["recovered"])
        self.assertNotIn("cleanup_pending", recovered)
        self.assertEqual(self.engine.list_learning_state()["evidence"]["total_count"], 1)
        self.assertFalse(list((self.root / "evidence").glob("*.tmp-*")))
        self.assertNotEqual(record()["evidence_id"], receipt["evidence_id"])
        self.assertTrue(self.engine.validate_instance_local()["ok"])

    def test_cleanup_failure_does_not_mask_a_failed_publication(self):
        self.initialize()
        with patch("scripts.local_learning_os.os.link", side_effect=OSError("publish failed")), \
                patch.object(Path, "unlink", side_effect=PermissionError("cleanup failed")):
            with self.assertRaisesRegex(OSError, "publish failed"):
                self.engine.record_evidence("geometry", "triangles", summary="One comparison")
        self.assertEqual(self.engine.list_learning_state()["evidence"]["total_count"], 0)

    def test_saved_yaml_is_distinct_from_git_outcome(self):
        self.initialize()
        outside = subprocess.CompletedProcess([], 128, stdout="", stderr="")
        with patch("scripts.local_learning_os.subprocess.run", return_value=outside) as git:
            saved = self.engine.save_checkpoint("geometry", "triangles", expected_revision=1,
                                                return_point="Compare sides", auto_commit=True)
            git.assert_called_once()
        self.assertTrue(saved["yaml_saved"])
        self.assertEqual(saved["git_status"], "skipped")
        self.assertNotIn("commit_sha", saved)
        inside = subprocess.CompletedProcess([], 0, stdout="true", stderr="")
        failed = subprocess.CalledProcessError(1, ["git"], stderr="Synthetic failure")
        with patch("scripts.local_learning_os.subprocess.run", side_effect=[inside, inside, failed]):
            with self.assertRaises(ValueError) as error:
                self.engine.record_evidence("geometry", "triangles", summary="Compared sides", auto_commit=True)
        reopened = LocalLearningOS(self.root)
        evidence_id, = reopened.list_learning_state()["evidence"]["latest_ids"]
        self.assertIn(f"evidence_id={evidence_id}", str(error.exception))
        self.assertIn("read-evidence", str(error.exception))
        self.assertEqual(error.exception.receipt["evidence_id"], evidence_id)
        self.assertEqual(error.exception.receipt["changed_paths"], [f"evidence/{evidence_id}.yaml"])
        self.assertTrue(error.exception.receipt["yaml_saved"])
        self.assertTrue(reopened.read_evidence(evidence_id)["found"])
        self.assertEqual(reopened.get_learning_context("geometry")["subtopic_progress"], saved["progress"])

    def test_git_readback_failure_leaves_checkpoint_available(self):
        self.initialize()
        inside = subprocess.CompletedProcess([], 0, stdout="true", stderr="")
        failed = subprocess.CalledProcessError(1, ["git"], stderr="Synthetic readback failure")
        with patch("scripts.local_learning_os.subprocess.run", side_effect=[inside, inside, inside, failed]):
            with self.assertRaises(ValueError) as error:
                self.engine.save_checkpoint("geometry", "triangles", expected_revision=1,
                                            return_point="Compare sides", auto_commit=True)
        self.assertIn("revision=2", str(error.exception))
        self.assertIn("yaml_saved=true", str(error.exception))
        self.assertIn("git_status=unconfirmed", str(error.exception))
        progress = LocalLearningOS(self.root).get_learning_context("geometry")["subtopic_progress"]
        self.assertEqual(progress["revision"], 2)
        self.assertEqual(progress["resume"]["return_point"]["focus"], "Compare sides")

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
        with patch("scripts.local_learning_os._probe_pointers", side_effect=OSError("Unavailable example")):
            result = self.engine.get_learning_context(*args, include_probe_pointers=True)
        self.assertEqual(result["curriculum_issues"][0]["code"], "curriculum.probes_unavailable")
        self.assertEqual(result["curriculum_assets"][0]["node_id"], node)
        self.assertEqual(result["resume_hint"]["subtopic"], "tokens")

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
        self.assertEqual(result["git_status"], "committed")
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
        validation = cli(*instance, "validate", "--json")
        self.assertTrue(validation["ok"])
        self.assertEqual(validation["mode"], "local")
        self.assertEqual(validation["runtime_authority"], "not_checked")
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
