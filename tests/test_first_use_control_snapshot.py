"""First-use Control snapshot checks using the synthetic local Git fixture."""
import unittest
from unittest import mock

from scripts.first_use import FirstUseRejected
from scripts.runtime_adapter import MaterializedRepository, ResolutionError
from tests import test_first_use as fixture


class FirstUseControlSnapshotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.FirstUseTests.setUpClass()
        cls.addClassCleanup(fixture.FirstUseTests.tearDownClass)

    def setUp(self):
        self.case = fixture.FirstUseTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def test_prepare_reads_the_recorded_snapshot_and_rechecks_live_control(self):
        provider = self.case.provider
        with (
            mock.patch.object(provider, "read_materialized_text", wraps=provider.read_materialized_text) as read,
            mock.patch.object(provider, "read_text", wraps=provider.read_text) as live,
            mock.patch.object(provider, "_checkout", wraps=provider._checkout) as checkout,
            mock.patch.object(provider, "resolve_ref", wraps=provider.resolve_ref) as resolve,
        ):
            self.assertEqual("prepared", self.case.prepare().status)

        read.assert_called_once()
        control, path = read.call_args.args
        self.assertEqual((fixture.RC_ID, "deployment.yaml"), (control.repository_id, path))
        self.assertEqual(self.case.store.read()["control_head"], control.commit_sha)
        self.assertFalse(control.root.exists())
        live.assert_called_once_with(fixture.RC_ID, "main", path)
        resolve.assert_any_call(fixture.RC_ID, "main")
        # One snapshot plus the live guard, with no extra checkout by commit.
        self.assertEqual(["main", "main"], [
            call.args[1] for call in checkout.call_args_list if call.args[0].repository_id == fixture.RC_ID
        ])

    def test_new_control_head_with_equal_contract_cannot_reserve_a_stale_slot(self):
        provider = self.case.provider
        original = provider.read_text
        resolve = provider.resolve_ref
        changed = "c" * 40

        def newer_control(repo, ref, path):
            text, blob, head = original(repo, ref, path)
            return text, blob, changed if repo == fixture.RC_ID else head

        def newer_head(repo, ref):
            return changed if repo == fixture.RC_ID else resolve(repo, ref)

        with (
            mock.patch.object(provider, "read_text", side_effect=newer_control),
            mock.patch.object(provider, "resolve_ref", side_effect=newer_head),
            self.assertRaisesRegex(FirstUseRejected, "stale_deployment"),
        ):
            self.case.prepare()
        self.assertIsNone(self.case.store.read())
        self.assertEqual(self.case.prepare().status, "prepared")

    def test_invalid_control_is_released_without_a_fallback_read(self):
        provider = self.case.provider
        for repo, commit, error, reason in (
            (fixture.INSTANCE_ID, "a" * 40, FirstUseRejected, "target_identity_conflict"),
            (fixture.RC_ID, "main", FirstUseRejected, "stale_deployment"),
            (fixture.RC_ID, None, FirstUseRejected, "stale_deployment"),
            (fixture.RC_ID, "a" * 40, ResolutionError, "lacks blob identity"),
        ):
            snapshot = MaterializedRepository(self.case.root, repo, commit)
            with (
                self.subTest(repo=repo, commit=commit),
                mock.patch.object(provider, "materialize", return_value=snapshot),
                mock.patch.object(provider, "read_text") as live,
                mock.patch.object(provider, "release_materialization") as release,
            ):
                with self.assertRaisesRegex(error, reason):
                    self.case.service._validate([])
                live.assert_not_called()
                release.assert_called_once_with(snapshot)
