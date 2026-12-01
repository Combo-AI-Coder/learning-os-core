"""Structural CI workflow contract tests."""
import copy
import re
from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
HEX40 = re.compile(r"@[0-9a-f]{40}\b")


def check_workflow(document):
    # BaseLoader keeps YAML's `on` key as a string, unlike YAML 1.1 booleans.
    expected_on = {
        "push": {"branches": ["main"], "tags": ["**"]},
        "pull_request": "",
        "workflow_dispatch": "",
    }
    if document.get("on") != expected_on:
        raise ValueError("CI must retain main/all-tag pushes, default PR events, and manual dispatch")
    if document.get("permissions") != {"contents": "read"}:
        raise ValueError("CI permissions must remain read-only")
    if document.get("concurrency") != {
        "group": "validate-core-${{ github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }:
        raise ValueError("CI must group runs by ref and cancel in-progress PR checks only")

    jobs = document.get("jobs") or {}
    if set(jobs) != {"validate", "validate-windows-shard", "validate-windows"}:
        raise ValueError("CI must define Linux validation, Windows shards, and their aggregate")
    if jobs["validate"].get("runs-on") != "ubuntu-latest":
        raise ValueError("Linux validation job must target ubuntu-latest")
    if jobs["validate"].get("name", "validate") != "validate":
        raise ValueError("Linux validation must report the required check name validate")

    windows_shards = jobs["validate-windows-shard"]
    if "if" in jobs["validate"]:
        raise ValueError("Linux validation must run on every workflow event")
    if windows_shards.get("if") != "github.event_name != 'pull_request'":
        raise ValueError("Windows validation shards must skip pull requests")
    if windows_shards.get("runs-on") != "windows-latest":
        raise ValueError("Windows validation shards must target windows-latest")
    if windows_shards.get("strategy") != {
        "fail-fast": "false",
        "matrix": {"shard": ["1", "2", "3", "4"]},
    }:
        raise ValueError("Windows validation must run shards 1..4 with fail-fast disabled")

    if jobs["validate-windows"] != {
        "runs-on": "ubuntu-latest",
        "needs": ["validate-windows-shard"],
        "if": "always() && github.event_name != 'pull_request'",
        "timeout-minutes": "5",
        "steps": [
            {
                "name": "Require all Windows validation shards to pass",
                "env": {"SHARD_RESULT": "${{ needs.validate-windows-shard.result }}"},
                "run": 'test "$SHARD_RESULT" = "success"',
            },
        ],
    }:
        raise ValueError("validate-windows must skip pull requests and report shard failures on other events")

    pytest_commands = {
        "validate": "python -m pytest -p no:cacheprovider -n auto --dist worksteal tests/",
        "validate-windows-shard": (
            "python -m pytest -p no:cacheprovider -p scripts.pytest_shard "
            "--shard-index=${{ matrix.shard }} --shard-count=4 -n auto --dist worksteal tests/"
        ),
    }
    for name, pytest_command in pytest_commands.items():
        job = jobs[name]
        if job.get("continue-on-error", "false") != "false":
            raise ValueError(f"Job {name} cannot be allowed to fail")
        timeout = int(job.get("timeout-minutes", "0"))
        if not 1 <= timeout <= 90:
            raise ValueError(f"Job {name} timeout-minutes must remain bounded (1..90)")
        steps = job.get("steps") or []
        runs = [step.get("run", "") for step in steps]
        for required in (
            "python -m pip install -r requirements-dev.txt",
            "python scripts/validate_learning_os.py . --core",
            pytest_command,
        ):
            if required not in runs:
                raise ValueError(f"Job {name} must run {required}")
        setup_python = next(
            (step for step in steps if step.get("uses", "").startswith("actions/setup-python@")),
            {},
        )
        setup_options = setup_python.get("with") or {}
        if (
            setup_options.get("cache") != "pip"
            or setup_options.get("cache-dependency-path") != "requirements-dev.txt"
        ):
            raise ValueError(f"Job {name} must cache pip using requirements-dev.txt")
        if not any(step.get("uses", "").startswith("actions/checkout@") for step in steps):
            raise ValueError(f"Job {name} must use actions/checkout")
        for step in steps:
            if "if" in step or step.get("continue-on-error", "false") != "false":
                raise ValueError(f"Steps in {name} cannot be skipped or allowed to fail")
            uses = step.get("uses")
            if uses and not HEX40.search(uses):
                raise ValueError(f"Action {uses} must be pinned to a full 40-hex commit SHA")
            if uses and uses.startswith("actions/checkout@"):
                if (step.get("with") or {}).get("persist-credentials") != "false":
                    raise ValueError("actions/checkout must set persist-credentials: false")

    linux_runs = "\n".join(s.get("run", "") for s in jobs["validate"]["steps"])
    for flag in ("--instance", "--deployment"):
        if flag not in linux_runs:
            raise ValueError(f"Linux job must exercise {flag} CLI surface")
    win_runs = [step.get("run", "") for step in windows_shards["steps"]]
    if "git diff --check" not in win_runs:
        raise ValueError("Windows job must run git diff --check")


class CIWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.load(
            (ROOT / ".github/workflows/validate.yml").read_text(encoding="utf-8"),
            Loader=yaml.BaseLoader,
        )

    def test_current_workflow_satisfies_structural_contract(self):
        check_workflow(self.workflow)

    def test_event_contract(self):
        events = self.workflow["on"]
        self.assertEqual(set(events), {"push", "pull_request", "workflow_dispatch"})
        self.assertEqual(events["push"], {"branches": ["main"], "tags": ["**"]})
        self.assertEqual(events["pull_request"], "")
        self.assertEqual(events["workflow_dispatch"], "")

    def test_rejects_lost_tag_coverage_or_restored_feature_pushes(self):
        for push in ({"branches": ["main"]},
                     {"branches": ["main"], "tags": ["*"]},
                     {"branches": ["**"], "tags": ["**"]}):
            with self.subTest(push=push):
                candidate = copy.deepcopy(self.workflow)
                candidate["on"]["push"] = push
                with self.assertRaises(ValueError):
                    check_workflow(candidate)

    def test_rejects_pr_filters_or_missing_dispatch(self):
        for events in (
            {**self.workflow["on"], "pull_request": {"paths": ["scripts/**"]}},
            {**self.workflow["on"], "pull_request": {"types": ["ready_for_review"]}},
            {"push": self.workflow["on"]["push"], "pull_request": ""},
        ):
            with self.subTest(events=events):
                candidate = copy.deepcopy(self.workflow)
                candidate["on"] = events
                with self.assertRaises(ValueError):
                    check_workflow(candidate)

    def test_rejects_job_timeout_skip_or_cancellation_changes(self):
        candidates = []
        candidate = copy.deepcopy(self.workflow)
        candidate["jobs"]["validate-windows-shard"]["timeout-minutes"] = "120"
        candidates.append(candidate)
        for job in self.workflow["jobs"]:
            candidate = copy.deepcopy(self.workflow)
            candidate["jobs"][job]["if"] = "false"
            candidates.append(candidate)
        candidate = copy.deepcopy(self.workflow)
        candidate["concurrency"] = {"group": "ci", "cancel-in-progress": "true"}
        candidates.append(candidate)
        for candidate in candidates:
            with self.subTest(candidate=candidate):
                with self.assertRaises(ValueError):
                    check_workflow(candidate)

    def test_rejects_bypassed_windows_shard_results(self):
        candidate = copy.deepcopy(self.workflow)
        candidate["jobs"]["validate-windows-shard"]["continue-on-error"] = "true"
        with self.assertRaises(ValueError):
            check_workflow(candidate)

        candidate = copy.deepcopy(self.workflow)
        candidate["jobs"]["validate-windows"]["steps"][0]["run"] = "true"
        with self.assertRaises(ValueError):
            check_workflow(candidate)

    def test_rejects_windows_jobs_running_on_pull_requests(self):
        for job, condition in (("validate-windows-shard", None), ("validate-windows", "always()")):
            with self.subTest(job=job):
                candidate = copy.deepcopy(self.workflow)
                if condition is None:
                    del candidate["jobs"][job]["if"]
                else:
                    candidate["jobs"][job]["if"] = condition
                with self.assertRaises(ValueError):
                    check_workflow(candidate)


if __name__ == "__main__":
    unittest.main()
