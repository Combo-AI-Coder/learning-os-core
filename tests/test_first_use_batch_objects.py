"""Synthetic first-use object export, preflight and independent recovery checks."""
import base64
import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts.runtime_adapter import (
    GitRepositoryBinding, MAX_SNAPSHOT_BLOB_BYTES, ResolutionError, SyntheticPreparedGitProvider,
)
from tests.test_batch_tree_walk import FakeBatchProcess, response

REPO_ID = 9900000801
PATHS = [f"topics/sample/{index}.yaml" for index in range(9)]
PATHS.append(PATHS[7])


class SyntheticBatchObjectReadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        binding = GitRepositoryBinding(REPO_ID, str(self.repo), "synthetic/instance", writable=True)
        self.provider = SyntheticPreparedGitProvider([binding], prepared_store=root / "prepared")
        self.addCleanup(self.provider.close)
        self.git("init", "-q")

    def git(self, *args, raw=None):
        return self.provider._git_bytes(*args, cwd=self.repo, input_bytes=raw).decode("ascii").strip()

    def initial_commit(self):
        return self.git("-c", "user.name=Synthetic", "-c", "user.email=synthetic@learning-os.invalid",
                        "commit-tree", self.git("write-tree"), raw=b"synthetic baseline\n")

    def checkout(self, commit):
        return tempfile.TemporaryDirectory(), self.repo, commit, "refs/heads/main", 0, None

    def test_mixed_batch_preserves_empty_and_binary_blobs_and_checks_exit(self):
        bodies = [b"", b"line one\r\nline two\x00\xff\n"]
        blobs = [self.git("hash-object", "-w", "--stdin", raw=raw) for raw in bodies]
        commit = self.initial_commit()
        with mock.patch("scripts.runtime_adapter.subprocess.Popen", wraps=subprocess.Popen) as spawn:
            with self.provider._object_batch(self.repo) as read:
                root = self.provider._commit_tree_from_raw(read(commit, "commit"))
                self.assertEqual(b"", read(root, "tree"))
                self.assertEqual(bodies, [read(sha, "blob") for sha in blobs])
        self.assertEqual(1, spawn.call_count)
        process = FakeBatchProcess(response(b"", sha=blobs[0], kind="blob"))
        process.returncode = 1
        with mock.patch("scripts.runtime_adapter.subprocess.Popen", return_value=process):
            with self.assertRaisesRegex(ResolutionError, "batch read failed"):
                with self.provider._object_batch(self.repo) as read:
                    read(blobs[0], "blob")
        self.assertTrue(process.waited)

    def test_export_charges_previous_objects_before_reading_the_next_body(self):
        first = hashlib.sha1(b"blob 3\0abc").hexdigest()
        second = "2" * 40
        frames = response(b"abc", sha=first, kind="blob") + f"{second} blob 3\n".encode()
        process = FakeBatchProcess(frames)
        with mock.patch.object(self.provider, "FIRST_USE_ARTIFACT_LIMIT", 5), \
                mock.patch("scripts.runtime_adapter.subprocess.Popen", return_value=process), \
                self.assertRaisesRegex(ResolutionError, "prepared first-use objects exceed budget"):
            self.provider._first_use_export(self.repo, {first: "blob", second: "blob"})
        self.assertEqual([first, second], process.stdin.requests)
        self.assertTrue(process.terminated and process.waited)

    def test_object_type_and_limits_precede_body_read(self):
        sha = "1" * 40
        for expected, actual, size, pattern in (
            ("commit", "blob", 1, "not a commit"),
            ("blob", "tree", 1, "not a blob"),
            ("blob", "blob", MAX_SNAPSHOT_BLOB_BYTES + 1, "snapshot blob exceeds"),
        ):
            process = FakeBatchProcess(f"{sha} {actual} {size}\n".encode())
            with self.subTest(expected=expected, actual=actual, size=size), \
                    mock.patch("scripts.runtime_adapter.subprocess.Popen", return_value=process), \
                    self.assertRaisesRegex(ResolutionError, pattern):
                with self.provider._object_batch(self.repo) as read:
                    read(sha, expected)
            self.assertTrue(process.terminated and process.waited)

    def test_prepare_export_and_recovery_on_empty_root_chain(self):
        parent = self.initial_commit()
        blobs = {}
        for index, path in enumerate(PATHS):
            self.git("reset", "-q", "--mixed", parent)
            with mock.patch.object(self.provider, "_checkout_branch", return_value=self.checkout(parent)), \
                    mock.patch("scripts.runtime_adapter.subprocess.Popen", wraps=subprocess.Popen) as spawn:
                step = self.provider.prepare_first_use_step(
                    repository_id=REPO_ID, branch="main", path=path, content=f"step: {index}\n",
                    expected_parent=parent, expected_blob=blobs.get(path), operation_id="synthetic",
                    step_index=index, intent_digest="a" * 64, manifest_digest="b" * 64,
                    timestamp="1700000000 +0000")
            # One parent lookup, two independent tree walks and one export, regardless of tree size.
            commands = [call.args[0][2:] for call in spawn.call_args_list
                        if call.args[0][:2] == ["git", "cat-file"]]
            self.assertEqual(4, commands.count(["--batch"]))
            self.assertEqual([["commit", step.candidate], ["commit", parent]],
                             [cmd for cmd in commands if not cmd[0].startswith("--")])
            artifact = self.provider._first_use_load(step)
            for sha, (kind, encoded) in artifact["objects"].items():
                raw = base64.b64decode(encoded, validate=True)
                self.assertEqual(sha, hashlib.sha1(f"{kind} {len(raw)}\0".encode() + raw).hexdigest())
            if index in (0, 9):
                with self.provider._first_use_restore(step) as restored:
                    self.assertTrue((restored / ".git" / "shallow").is_file())
                with mock.patch.object(self.provider, "resolve_ref", return_value=step.candidate), \
                        mock.patch.object(self.provider, "_checkout",
                                          side_effect=lambda _, ref: self.checkout(ref)[:3]):
                    self.assertEqual("applied", self.provider.inspect_first_use_step(step))
                    with mock.patch.object(self.provider, "_commit_tree_sha", return_value="0" * 40):
                        self.assertEqual("outcome_unknown", self.provider.inspect_first_use_step(step))
                with mock.patch.object(self.provider, "resolve_ref", return_value=step.candidate), \
                        mock.patch.object(self.provider, "_checkout", return_value=self.checkout(parent)[:3]), \
                        mock.patch.object(self.provider, "_commit_tree_sha") as tree:
                    self.assertEqual("outcome_unknown", self.provider.inspect_first_use_step(step))
                    tree.assert_not_called()
            blobs[path] = step.descriptor["new_blob"]
            parent = step.candidate

    def test_preflight_reads_commit_and_tree_together_then_checks_exact_sizes(self):
        blob = self.git("hash-object", "-w", "--stdin", raw=b"# Synthetic\n")
        self.git("update-index", "-z", "--index-info", raw=f"100644 {blob}\tREADME.md\0".encode())
        tree = self.git("write-tree")
        commit = self.initial_commit()
        documents = [(path, f"doc: {i}\n") for i, path in enumerate(PATHS)]

        def preflight():
            with mock.patch.object(self.provider, "_checkout_branch", return_value=self.checkout(commit)):
                return self.provider.preflight_first_use(REPO_ID, "main", documents, operation_id="synthetic")

        with mock.patch("scripts.runtime_adapter.subprocess.Popen", wraps=subprocess.Popen) as spawn:
            result = preflight()
        self.assertEqual((commit, tree), (result["head"], result["tree"]))
        self.assertEqual([["git", "cat-file", "--batch"],
                          ["git", "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"]],
                         [call.args[0] for call in spawn.call_args_list if call.args[0][1] == "cat-file"])
        rows = f"{commit} commit 10\n{tree} tree 10\n{blob} blob 10\n"
        for invalid in (rows.replace("blob 10", "missing"), rows.splitlines()[0] + "\n",
                        rows.replace(commit, "0" * 40), rows.replace("commit", "tree"),
                        rows.replace("blob 10", "blob 1048576")):
            with self.subTest(invalid=invalid), \
                    mock.patch.object(self.provider, "_git_bytes", return_value=invalid.encode()), \
                    self.assertRaisesRegex(ResolutionError, "header is invalid|baseline objects exceed"):
                preflight()
