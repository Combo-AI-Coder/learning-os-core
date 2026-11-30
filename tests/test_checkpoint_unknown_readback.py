"""Local product UX checks for the lost-checkpoint-acknowledgement path."""
from copy import deepcopy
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
