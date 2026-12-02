"""Local product UX checks for the lost-checkpoint-acknowledgement path."""
from copy import copy, deepcopy
import json
import unittest
from unittest import mock

from scripts import first_use

PATH = "topics/example-topic/subtopics/example-unit/progress.yaml"
CHECKPOINT = {
    "milestone": ["compare"],
    "return_point": {"summary": "Finish comparing the second example."},
    "ready_next": ["Give one counterexample."],
}
READ = {"operation": "read_learning_context", "arguments": {"required_paths": [PATH]}}
SAVE = {
    "operation": "save_learning_checkpoint",
    "arguments": {"checkpoint": CHECKPOINT, "expected_version_token": "prior-token"},
}
UNKNOWN = {"ok": False, "error": {"code": "write_outcome_unknown", "retryable": False}}


def progress(checkpoint=CHECKPOINT, **overrides):
    return {
        "document_type": "subtopic_progress", "topic": "example-topic",
        "subtopic": "example-unit", "revision": 2,
        "milestones": {"compare": {"status": "in_progress"}},
        "current": {"milestone": checkpoint["milestone"]},
        "resume": {key: checkpoint[key] for key in ("return_point", "ready_next")},
        **overrides,
    }


def observed(document=None, *, path=PATH, token="current-token"):
    return {"ok": True, "result": {"documents": [{
        "path": path, "content": json.dumps(progress() if document is None else document),
        "version_token": token,
    }]}}


class CheckpointUnknownReadbackTests(unittest.TestCase):
    def attempt(self, read, *, checkpoint=CHECKPOINT, write=None, prior=None, active=False):
        host = mock.Mock()
        host.invoke.side_effect = [deepcopy(UNKNOWN if write is None else write), read]
        with (
            mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=True),
            mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
        ):
            result = first_use.save_and_verify_learning_checkpoint(
                host, progress_path=PATH, checkpoint=checkpoint, expected_version_token="prior-token",
            )
            ux = first_use.assess_first_use_ux(
                first_use.FirstUseResult("active", host) if active else None,
                host=host, checkpoint_result=result, progress_document=prior,
            )
        request = {**SAVE, "arguments": {**SAVE["arguments"], "checkpoint": checkpoint}}
        expected = [mock.call(request)]
        if (write is None or write.get("ok") is True
                or write.get("error", {}).get("code") == "write_published_cleanup_failed"):
            expected.append(mock.call(READ))
        self.assertEqual(expected, host.invoke.call_args_list)
        return result, ux

    def assert_unknown(self, result, ux, *, visible):
        self.assertEqual("outcome_unknown", result.status)
        self.assertEqual("write_outcome_unknown", result.error_code)
        self.assertIs(visible, result.resume_position_observed)
        self.assertFalse(result.saved or result.verified or result.applied or result.retryable)
        self.assertFalse(ux.auto_overwrite_allowed or ux.requires_recreation or ux.mastery_established)
        self.assertTrue(ux.can_continue_teaching)
        self.assertEqual("resume_position_observed" if visible else "unknown", ux.learning_position_state)
        self.assertEqual("checkpoint_resume_observed" if visible else "checkpoint_outcome_unknown", ux.phase)

    def test_matching_current_position_allows_resume_without_claiming_the_write(self):
        result, ux = self.attempt(observed())
        self.assert_unknown(result, ux, visible=True)
        self.assertEqual("checkpoint_resume_observed", ux.phase)
        self.assertEqual((2, "current-token"), (result.revision, result.version_token))

    def test_matching_preexisting_position_never_attests_an_application(self):
        result, ux = self.attempt(observed(token="prior-token"))
        self.assert_unknown(result, ux, visible=True)
        self.assertEqual("prior-token", result.version_token)

    def test_missing_denied_unreadable_and_ambiguous_results_stay_unknown(self):
        duplicated = observed()
        duplicated["result"]["documents"] *= 2
        for read in (
            {"ok": False, "error": {"code": "guard_rejected", "retryable": False}},
            OSError("synthetic readback unavailable"),
            {"ok": True, "result": {"documents": []}},
            duplicated,
            observed(token=""),
            observed(path="topics/other/subtopics/example-unit/progress.yaml"),
            {"ok": 1, "result": observed()["result"]},
        ):
            with self.subTest(read=read):
                result, ux = self.attempt(read)
                self.assert_unknown(result, ux, visible=False)
                self.assertIsNone(result.version_token)

    def test_wrong_owner_and_changed_field_do_not_recover_the_requested_place(self):
        changed = progress()
        changed["resume"]["ready_next"] = ["Continue elsewhere."]
        unparsable = observed()
        unparsable["result"]["documents"][0]["content"] = "not a progress document"
        for read in (observed(progress(topic="other")), observed(changed), unparsable):
            with self.subTest(read=read):
                self.assert_unknown(*self.attempt(read), visible=False)

    def test_starter_only_is_not_a_recovered_learning_position(self):
        starter = {**CHECKPOINT, "return_point": None}
        result, ux = self.attempt(
            observed(progress(starter, revision=1, milestones={"compare": {"status": "planned"}})),
            checkpoint=starter,
        )
        self.assert_unknown(result, ux, visible=False)

    def test_confirmed_prepublication_failures_do_not_read(self):
        for code, retryable in (("write_cleanup_failed", False), ("cas_conflict", True)):
            with self.subTest(code=code):
                result, ux = self.attempt(observed(), write={
                    "ok": False, "error": {"code": code, "retryable": retryable},
                })
                self.assertFalse(result.resume_position_observed or result.saved or result.verified)
                self.assertIs(retryable, result.retryable)

    def test_unbound_or_unavailable_checkpoint_never_reads_or_writes(self):
        for allowed, bound, path in (
            (False, PATH, PATH),
            (True, PATH, "topics/other/subtopics/example-unit/progress.yaml"),
        ):
            with self.subTest(allowed=allowed, path=path):
                host = mock.Mock()
                with (
                    mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=allowed),
                    mock.patch.object(first_use, "_bound_progress_path", return_value=bound),
                ):
                    result = first_use.save_and_verify_learning_checkpoint(
                        host, progress_path=path, checkpoint=CHECKPOINT, expected_version_token="prior-token",
                    )
                host.invoke.assert_not_called()
                self.assertEqual("rejected", result.status)
                self.assertFalse(result.resume_position_observed or result.saved)

    def test_unknown_checkpoint_uses_only_its_own_authorized_observation(self):
        previous = deepcopy(CHECKPOINT)
        previous["return_point"]["summary"] = "Older checkpoint before this attempt."
        previous["ready_next"] = ["Begin comparing the first example."]
        older = progress(previous, revision=4)
        starter = progress(
            {**previous, "return_point": None}, revision=1,
            milestones={"compare": {"status": "planned"}},
        )
        denied = {"ok": False, "error": {"code": "guard_rejected", "retryable": False}}
        for active in (False, True):
            for name, prior, read, visible in (
                ("older_saved_read_denied", older, denied, False),
                ("older_saved_read_drift", older, observed(progress(previous, revision=7)), False),
                ("older_starter_read_denied", starter, denied, False),
                ("older_saved_current_matches", older, observed(), True),
                ("no_old_document_read_denied", None, denied, False),
            ):
                with self.subTest(name=name, explicit_active_result=active):
                    result, ux = self.attempt(read, prior=prior, active=active)
                    self.assert_unknown(result, ux, visible=visible)
                    self.assertEqual("established", ux.starter_setup_state)
                    self.assertIs(visible, result.version_token is not None)

    def test_invalid_cached_progress_cannot_mask_the_current_checkpoint(self):
        malformed_priors = (
            "resume: [",
            {"document_type": "subtopic_progress", "revision": 0},
        )
        denied = {"ok": False, "error": {"code": "guard_rejected", "retryable": False}}
        for prior in malformed_priors:
            for active in (False, True):
                for read, visible in ((observed(), True), (denied, False)):
                    with self.subTest(prior=prior, explicit_active=active, readable=visible):
                        result, ux = self.attempt(read, prior=prior, active=active)
                        self.assert_unknown(result, ux, visible=visible)
                        self.assertEqual("established", ux.starter_setup_state)
                        self.assertIs(visible, result.version_token is not None)

    def test_invalid_progress_still_raises_when_assessing_history_alone(self):
        for prior in ("resume: [", {"document_type": "subtopic_progress", "revision": 0}):
            with self.subTest(prior=prior):
                with self.assertRaises(first_use.FirstUseRejected) as rejected:
                    first_use.assess_first_use_ux(progress_document=prior)
                self.assertEqual("invalid_progress_document", rejected.exception.code)

    def save_and_assess(self, host, *, setup, prior="resume: [", path=PATH):
        return first_use.save_and_assess_learning_checkpoint(
            host, progress_path=path, checkpoint=CHECKPOINT, expected_version_token="prior-token",
            setup=setup, progress_document=prior,
        )

    def test_same_call_verified_checkpoint_can_ignore_broken_cache(self):
        for applied in (False, True):
            for prior in ("resume: [", {"document_type": "subtopic_progress", "revision": 0}):
                with self.subTest(applied=applied, prior=prior):
                    host = mock.Mock()
                    host.invoke.side_effect = [{"ok": True, "result": {"applied": applied}}, observed()]
                    setup = first_use.FirstUseResult("active", host)
                    with (
                        mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=True) as guard,
                        mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
                    ):
                        outcome = self.save_and_assess(host, setup=setup, prior=prior)
                    self.assertIsNone(outcome.history_error_code)
                    self.assertEqual("checkpoint_saved_verified", outcome.assessment.phase)
                    self.assertEqual("saved_verified", outcome.assessment.learning_position_state)
                    self.assertIs(applied, outcome.checkpoint_result.applied)
                    status = "saved_verified" if applied else "already_saved_verified"
                    self.assertEqual(status, outcome.checkpoint_result.status)
                    self.assertEqual(status, outcome.current_attempt_state)
                    self.assertIsNone(outcome.cached_learning_position_state)
                    self.assertEqual([mock.call(SAVE), mock.call(READ)], host.invoke.call_args_list)
                    self.assertEqual([mock.call(host), mock.call(host)], guard.call_args_list)

    def test_other_setup_or_main_cannot_supply_this_attempt(self):
        host, other = mock.Mock(), mock.Mock()
        with self.assertRaises(first_use.FirstUseRejected) as wrong_setup:
            self.save_and_assess(host, setup=first_use.FirstUseResult("active", other))
        self.assertEqual("invalid_state", wrong_setup.exception.code)
        with (
            mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=True),
            mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
        ):
            outcome = self.save_and_assess(
                host, setup=first_use.FirstUseResult("active", host),
                path="topics/other-topic/subtopics/other-unit/progress.yaml",
            )
        self.assertEqual("rejected", outcome.checkpoint_result.status)
        self.assertEqual("invalid_progress_document", outcome.history_error_code)
        self.assertIsNone(outcome.assessment)
        host.invoke.assert_not_called()
        other.invoke.assert_not_called()

    def test_old_or_copied_result_cannot_replace_this_attempt(self):
        host = mock.Mock()
        host.invoke.side_effect = [{"ok": True, "result": {"applied": True}}, observed()]
        setup = first_use.FirstUseResult("active", host)
        with (
            mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=True),
            mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
        ):
            old = self.save_and_assess(host, setup=setup).checkpoint_result
            self.assertTrue(old.saved and old.verified)
            for prior_result in (old, copy(old), deepcopy(old)):
                with self.assertRaises(first_use.FirstUseRejected) as rejected:
                    first_use.assess_first_use_ux(setup, host=host, checkpoint_result=prior_result,
                                                  progress_document="resume: [")
                self.assertEqual("invalid_progress_document", rejected.exception.code)
                with self.assertRaises(TypeError):
                    first_use.save_and_assess_learning_checkpoint(
                        host, progress_path=PATH, checkpoint=CHECKPOINT, expected_version_token="prior-token",
                        checkpoint_result=prior_result,
                    )
            self.assertEqual([mock.call(SAVE), mock.call(READ)], host.invoke.call_args_list)
            host.invoke.reset_mock()
            host.invoke.side_effect = [
                {"ok": False, "error": {"code": "cas_conflict", "retryable": True}},
            ]
            outcome = self.save_and_assess(host, setup=setup)
        self.assertEqual("conflict", outcome.checkpoint_result.status)
        self.assertEqual("invalid_progress_document", outcome.history_error_code)
        self.assertIsNone(outcome.assessment)
        self.assertEqual([mock.call(SAVE)], host.invoke.call_args_list)

    def test_post_read_guard_loss_or_unverified_read_keeps_history_rejection(self):
        for read, guard_values, verified in (
            (observed(), [True, False], True),  # Existing guard rejects an epoch/generation change.
            ({"ok": False, "error": {"code": "guard_rejected"}}, [True, True], False),
        ):
            with self.subTest(verified=verified):
                host = mock.Mock()
                host.invoke.side_effect = [{"ok": True, "result": {"applied": True}}, read]
                with (
                    mock.patch.object(first_use, "_host_can_save_checkpoint", side_effect=guard_values) as guard,
                    mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
                ):
                    outcome = self.save_and_assess(host, setup=first_use.FirstUseResult("active", host))
                self.assertIs(verified, outcome.checkpoint_result.verified)
                self.assertEqual("invalid_progress_document", outcome.history_error_code)
                self.assertIsNone(outcome.assessment)
                self.assertEqual([mock.call(SAVE), mock.call(READ)], host.invoke.call_args_list)
                self.assertEqual([mock.call(host), mock.call(host)], guard.call_args_list)

    def test_combined_unknown_checkpoint_retains_r3_distinction(self):
        denied = {"ok": False, "error": {"code": "guard_rejected"}}
        for read, visible in ((observed(), True), (denied, False)):
            with self.subTest(visible=visible):
                host = mock.Mock()
                host.invoke.side_effect = [deepcopy(UNKNOWN), read]
                with (
                    mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=True),
                    mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
                ):
                    outcome = self.save_and_assess(host, setup=first_use.FirstUseResult("active", host))
                self.assertIsNone(outcome.history_error_code)
                self.assert_unknown(outcome.checkpoint_result, outcome.assessment, visible=visible)
                self.assertEqual("outcome_unknown", outcome.current_attempt_state)
                self.assertIsNone(outcome.cached_learning_position_state)
                self.assertEqual([mock.call(SAVE), mock.call(READ)], host.invoke.call_args_list)

    def test_cas_conflict_never_takes_credit_for_valid_saved_cache(self):
        previous = deepcopy(CHECKPOINT)
        previous["ready_next"] = ["Review the earlier material."]
        history = progress(previous, revision=4)
        host = mock.Mock()
        host.invoke.side_effect = [
            {"ok": False, "error": {"code": "cas_conflict", "retryable": True}},
        ]
        with (
            mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=True),
            mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
        ):
            outcome = self.save_and_assess(
                host, setup=first_use.FirstUseResult("active", host), prior=history,
            )
        self.assertEqual("conflict", outcome.checkpoint_result.status)
        self.assertFalse(outcome.checkpoint_result.saved or outcome.checkpoint_result.verified)
        self.assertEqual("conflict", outcome.current_attempt_state)
        self.assertEqual("checkpoint_conflict", outcome.assessment.phase)
        self.assertEqual("unknown", outcome.assessment.learning_position_state)
        self.assertEqual("cached_position_present", outcome.cached_learning_position_state)
        self.assertEqual(PATH, outcome.cached_progress_path)
        self.assertIsNone(outcome.history_error_code)
        self.assertEqual([mock.call(SAVE)], host.invoke.call_args_list)
        independent = first_use.assess_first_use_ux(progress_document=history)
        self.assertEqual("saved_verified", independent.learning_position_state)

    def test_raw_success_under_lost_capability_or_missing_token_is_not_current_success(self):
        for read, capability in (
            (observed(), [True, False, True]),
            (observed(token=""), [True, True, True]),
        ):
            for prior in (progress(revision=4), None):
                with self.subTest(read=read, capability=capability, prior=prior):
                    host = mock.Mock()
                    host.invoke.side_effect = [{"ok": True, "result": {"applied": True}}, read]
                    with (
                        mock.patch.object(first_use, "_host_can_save_checkpoint", side_effect=capability),
                        mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
                    ):
                        outcome = self.save_and_assess(
                            host, setup=first_use.FirstUseResult("active", host), prior=prior,
                        )
                    self.assertEqual("saved_verified", outcome.checkpoint_result.status)
                    self.assertEqual("unverified", outcome.current_attempt_state)
                    self.assertEqual("checkpoint_unverified", outcome.assessment.phase)
                    self.assertEqual("unknown", outcome.assessment.learning_position_state)
                    self.assertEqual("cached_position_present" if prior is not None else None,
                                     outcome.cached_learning_position_state)
                    self.assertEqual([mock.call(SAVE), mock.call(READ)], host.invoke.call_args_list)

    def test_rejected_write_or_unverified_read_does_not_turn_valid_cache_into_success(self):
        denied = {"ok": False, "error": {"code": "guard_rejected", "retryable": False}}
        for replies, expected_status, calls in (
            ([denied], "rejected", [mock.call(SAVE)]),
            ([{"ok": True, "result": {"applied": True}}, denied],
             "saved_unverified", [mock.call(SAVE), mock.call(READ)]),
        ):
            with self.subTest(expected_status=expected_status):
                host = mock.Mock()
                host.invoke.side_effect = replies
                with (
                    mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=True),
                    mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
                ):
                    outcome = self.save_and_assess(
                        host, setup=first_use.FirstUseResult("active", host), prior=progress(revision=4),
                    )
                self.assertEqual(expected_status, outcome.checkpoint_result.status)
                self.assertEqual(expected_status, outcome.current_attempt_state)
                self.assertNotEqual("checkpoint_saved_verified", outcome.assessment.phase)
                self.assertNotEqual("saved_verified", outcome.assessment.learning_position_state)
                self.assertEqual("cached_position_present", outcome.cached_learning_position_state)
                self.assertEqual(calls, host.invoke.call_args_list)

    def test_unavailable_host_with_valid_history_does_not_report_current_success(self):
        result = self.save_and_assess(None, setup=None, prior=progress(revision=4))
        self.assertEqual("host_unavailable", result.checkpoint_result.status)
        self.assertEqual("host_unavailable", result.current_attempt_state)
        self.assertFalse(result.assessment.can_save_checkpoint)
        self.assertNotEqual("checkpoint_saved_verified", result.assessment.phase)
        self.assertNotEqual("saved_verified", result.assessment.learning_position_state)
        self.assertEqual("cached_position_present", result.cached_learning_position_state)

    def test_valid_foreign_or_unbound_cache_is_not_shown_for_current_subtopic(self):
        for changes in (
            {"topic": "another-topic"},
            {"subtopic": "another-unit"},
            {"topic": None},
            {"subtopic": None},
            {"subtopic": {"id": "another-unit"}},
        ):
            with self.subTest(changes=changes):
                history = progress(revision=4, **changes)
                host = mock.Mock()
                host.invoke.side_effect = [
                    {"ok": False, "error": {"code": "cas_conflict", "retryable": True}},
                ]
                with (
                    mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=True),
                    mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
                ):
                    outcome = self.save_and_assess(
                        host, setup=first_use.FirstUseResult("active", host), prior=history,
                    )
                self.assertEqual("conflict", outcome.checkpoint_result.status)
                self.assertEqual("conflict", outcome.current_attempt_state)
                self.assertEqual("checkpoint_conflict", outcome.assessment.phase)
                self.assertEqual("unknown", outcome.assessment.learning_position_state)
                self.assertIsNone(outcome.cached_learning_position_state)
                self.assertIsNone(outcome.cached_progress_path)
                self.assertEqual("cached_progress_subject_mismatch", outcome.history_error_code)
                self.assertEqual([mock.call(SAVE)], host.invoke.call_args_list)

    def test_cache_labels_use_canonical_subject_and_path_without_host_approval(self):
        history = progress(revision=3, topic={"id": "example-topic"}, subtopic={"id": "example-unit"})
        matching = self.save_and_assess(None, setup=None, prior=history)
        self.assertEqual("host_unavailable", matching.current_attempt_state)
        self.assertEqual("cached_position_present", matching.cached_learning_position_state)
        self.assertEqual(PATH, matching.cached_progress_path)
        self.assertIsNone(matching.history_error_code)
        for wrong_path in ("topics/example-topic/progress.yaml", PATH.replace("/progress", "//progress")):
            with self.subTest(wrong_path=wrong_path):
                rejected = self.save_and_assess(None, setup=None, prior=history, path=wrong_path)
                self.assertEqual("host_unavailable", rejected.current_attempt_state)
                self.assertIsNone(rejected.cached_learning_position_state)
                self.assertIsNone(rejected.cached_progress_path)
                self.assertEqual("cached_progress_subject_mismatch", rejected.history_error_code)
        # The independent consumer may intentionally examine a different subject.
        independent = first_use.assess_first_use_ux(progress_document=progress(revision=3, topic="another-topic"))
        self.assertEqual("saved_verified", independent.learning_position_state)

    def test_nul_in_matching_mapping_cache_paths_is_not_a_git_subject(self):
        for topic, subtopic in (
            ("example-topic\x00", "example-unit"),
            ("example-topic", "example-unit\x00suffix"),
        ):
            with self.subTest(topic=topic, subtopic=subtopic):
                path = f"topics/{topic}/subtopics/{subtopic}/progress.yaml"
                history = progress(revision=3, topic=topic, subtopic=subtopic)
                outcome = self.save_and_assess(None, setup=None, prior=history, path=path)
                self.assertEqual("host_unavailable", outcome.checkpoint_result.status)
                self.assertEqual("host_unavailable", outcome.current_attempt_state)
                self.assertIsNotNone(outcome.assessment)
                self.assertFalse(outcome.assessment.can_save_checkpoint)
                self.assertIsNone(outcome.cached_progress_path)
                self.assertIsNone(outcome.cached_learning_position_state)
                self.assertEqual("cached_progress_subject_mismatch", outcome.history_error_code)

    def test_valid_lexical_cache_path_is_not_a_windows_checkout_claim(self):
        for topic in ("example-topic", "con"):
            with self.subTest(topic=topic):
                # Windows rules are enforced by the actual provider, not by this cache label.
                path = f"topics/{topic}/subtopics/example-unit/progress.yaml"
                outcome = self.save_and_assess(None, setup=None, prior=progress(revision=3, topic=topic), path=path)
                self.assertEqual("host_unavailable", outcome.current_attempt_state)
                self.assertFalse(outcome.assessment.can_save_checkpoint)
                self.assertEqual("cached_position_present", outcome.cached_learning_position_state)
                self.assertEqual(path, outcome.cached_progress_path)
                self.assertIsNone(outcome.history_error_code)

    def test_foreign_cache_does_not_override_current_verified_or_unknown_result(self):
        wrong_cache = progress(revision=4, topic="another-topic")
        for write, expected in (
            ({"ok": True, "result": {"applied": True}}, "saved_verified"),
            (deepcopy(UNKNOWN), "outcome_unknown"),
        ):
            with self.subTest(expected=expected):
                host = mock.Mock()
                host.invoke.side_effect = [write, observed()]
                with (
                    mock.patch.object(first_use, "_host_can_save_checkpoint", return_value=True),
                    mock.patch.object(first_use, "_bound_progress_path", return_value=PATH),
                ):
                    outcome = self.save_and_assess(
                        host, setup=first_use.FirstUseResult("active", host), prior=wrong_cache,
                    )
                self.assertEqual(expected, outcome.current_attempt_state)
                self.assertIsNone(outcome.cached_learning_position_state)
                self.assertIsNone(outcome.cached_progress_path)
                self.assertIsNone(outcome.history_error_code)
                self.assertEqual([mock.call(SAVE), mock.call(READ)], host.invoke.call_args_list)

    def test_acknowledged_checkpoint_and_history_without_attempt_keep_their_meaning(self):
        older = progress(revision=4)
        starter = progress(
            {**CHECKPOINT, "return_point": None}, revision=1,
            milestones={"compare": {"status": "planned"}},
        )
        result, ux = self.attempt(observed(), prior=starter, write={
            "ok": True, "result": {"applied": True},
        })
        self.assertTrue(result.saved and result.applied and result.verified)
        self.assertFalse(result.retryable or result.resume_position_observed)
        self.assertEqual("checkpoint_saved_verified", ux.phase)
        self.assertEqual("saved_verified", ux.learning_position_state)

        historical_saved = first_use.assess_first_use_ux(progress_document=older)
        historical_starter = first_use.assess_first_use_ux(progress_document=starter)
        self.assertEqual(("saved_verified", "checkpoint_saved_verified"),
                         (historical_saved.learning_position_state, historical_saved.phase))
        self.assertEqual(("not_saved", "starter_setup_established"),
                         (historical_starter.learning_position_state, historical_starter.phase))

    def test_acknowledged_publication_cleanup_error_remains_a_distinct_result(self):
        result, ux = self.attempt(observed(), write={
            "ok": False, "error": {"code": "write_published_cleanup_failed", "retryable": False},
        })
        self.assertEqual("saved_verified", result.status)
        self.assertTrue(result.saved and result.applied and result.verified)
        self.assertFalse(result.resume_position_observed)
        self.assertEqual("checkpoint_saved_verified", ux.phase)


if __name__ == "__main__":
    unittest.main()
