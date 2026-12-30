"""Structural CI workflow contract tests."""
import copy
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
HEX40 = re.compile(r"@[0-9a-f]{40}\b")
MANUAL_IF = "github.event_name == 'workflow_dispatch'"
AUTO_IF = "github.event_name != 'workflow_dispatch'"
MANUAL_NAMES = ("Resolve manual validation target", "Verify manual checkout before running repository code")


def check_workflow(document):
    # BaseLoader keeps YAML's `on` key as a string, unlike YAML 1.1 booleans.
    events = document.get("on", {})
    if (set(events) != {"push", "pull_request", "workflow_dispatch"}
            or events.get("push") != {"branches": ["main"], "tags": ["**"]}
            or events.get("pull_request") != ""):
        raise ValueError("CI must retain main/all-tag pushes, default PR events and manual dispatch")
    dispatch = events["workflow_dispatch"]
    if not isinstance(dispatch, dict) or set(dispatch) != {"inputs"}:
        raise ValueError("Manual validation must expose only its candidate inputs")
    inputs = dispatch["inputs"]
    if (set(inputs) != {"candidate_branch", "candidate_sha"}
            or any(item.get("type") != "string" or item.get("required") != "false"
                   or item.get("default", "") != "" for item in inputs.values())):
        raise ValueError("Manual validation requires optional branch and SHA string inputs")
    if document.get("permissions") != {"contents": "read"}:
        raise ValueError("CI permissions must remain read-only")
    if document.get("concurrency") != {
        "group": "validate-core-${{ github.event_name == 'workflow_dispatch' && format('manual-{0}', github.run_id) || github.ref }}",
        "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
    }:
        raise ValueError("Manual runs must not displace push, PR, or other manual runs")

    jobs = document.get("jobs") or {}
    if set(jobs) != {"validate", "validate-windows-shard", "validate-windows"}:
        raise ValueError("CI must define required validation, Windows shards, and their aggregate")
    if jobs["validate"].get("runs-on") != "windows-latest":
        raise ValueError("Required validation job must target windows-latest")
    if jobs["validate"].get("name", "validate") != "validate":
        raise ValueError("Validation must report the required check name validate")

    windows_shards = jobs["validate-windows-shard"]
    if (jobs["validate"].get("if") != "always()"
            or jobs["validate"].get("needs") != ["validate-windows-shard"]):
        raise ValueError("Required validation must explicitly observe all shards on every event")
    if "if" in windows_shards:
        raise ValueError("Windows validation shards must run on every event including pull requests")
    if windows_shards.get("runs-on") != "windows-latest":
        raise ValueError("Windows validation shards must target windows-latest")
    if windows_shards.get("strategy") != {
        "fail-fast": "false",
        "matrix": {"shard": ["1", "2", "3", "4"]},
    }:
        raise ValueError("Windows validation must run shards 1..4 with fail-fast disabled")

    shard_gate = {
        "name": "Require all Windows validation shards to pass",
        "env": {"SHARD_RESULT": "${{ needs.validate-windows-shard.result }}"},
        "shell": "pwsh",
        "run": "if ($env:SHARD_RESULT -cne 'success') { exit 1 }",
    }
    if jobs["validate"]["steps"][5] != shard_gate:
        raise ValueError("Required validate must reject failed, missing, skipped or cancelled shards before candidate validation")
    if jobs["validate-windows"] != {
        "runs-on": "windows-latest",
        "needs": ["validate-windows-shard"],
        "if": "always() && github.event_name != 'pull_request'",
        "timeout-minutes": "5",
        "steps": [shard_gate],
    }:
        raise ValueError("validate-windows must skip pull requests and report shard failures on other events")

    pytest_commands = {
        "validate": None,  # the required job depends on the complete four-shard suite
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
            if required is not None and required not in runs:
                raise ValueError(f"Job {name} must run {required}")
        setups = [i for i, step in enumerate(steps)
                  if step.get("uses", "").startswith("actions/setup-python@")]
        if setups != [0, 4]:
            raise ValueError(f"Job {name} must select Python before manual checks or after automatic checkout")
        manual, resolve, checkout, verify, automatic = steps[:5]
        if (manual.get("with") != {"python-version": "3.14"}
                or automatic.get("with") != {"python-version": "3.14", "cache": "pip",
                                             "cache-dependency-path": "requirements-dev.txt"}):
            raise ValueError(f"Job {name} must use Python 3.14 and cache only automatic runs")
        if (resolve.get("name") != MANUAL_NAMES[0]
                or resolve.get("id") != "manual_target"
                or resolve.get("env") != {"CANDIDATE_BRANCH": "${{ inputs.candidate_branch }}",
                                          "CANDIDATE_SHA": "${{ inputs.candidate_sha }}"}
                or not checkout.get("uses", "").startswith("actions/checkout@")
                or checkout.get("with") != {"ref": "${{ steps.manual_target.outputs.ref }}",
                                            "persist-credentials": "false"}
                or verify.get("name") != MANUAL_NAMES[1]
                or verify.get("env") != {"EXPECTED_SHA": "${{ steps.manual_target.outputs.sha }}"}):
            raise ValueError(f"Job {name} must resolve, checkout, and verify before any candidate code")
        if any(step.get("shell") != 'python -I "{0}"'
               or step.get("working-directory") != "${{ runner.temp }}"
               or "${{" in step.get("run", "")
               for step in (resolve, verify)):
            raise ValueError("Manual inputs must stay out of script source")
        conditions = {0: MANUAL_IF, 1: MANUAL_IF, 3: MANUAL_IF, 4: AUTO_IF}
        for i, step in enumerate(steps):
            if step.get("if") != conditions.get(i) or step.get("continue-on-error", "false") != "false":
                raise ValueError(f"Unexpected step condition or allowed failure in {name}")
            uses = step.get("uses")
            if uses and not HEX40.search(uses):
                raise ValueError(f"Action {uses} must be pinned to a full 40-hex commit SHA")
            if uses and uses.startswith("actions/checkout@"):
                if (step.get("with") or {}).get("persist-credentials") != "false":
                    raise ValueError("actions/checkout must set persist-credentials: false")

    validation_steps = jobs["validate"]["steps"]
    for flag, name in (("--instance", "Validate synthetic candidate Instance snapshot (validate_instance CLI surface)"),
                       ("--deployment", "Validate synthetic offline split deployment (validate_deployment CLI surface)")):
        selected = [s for s in validation_steps if s.get("name") == name]
        if (len(selected) != 1 or selected[0].get("shell") != 'python -I "{0}"'
                or flag not in selected[0].get("run", "") or "check=True" not in selected[0].get("run", "")):
            raise ValueError(f"Required job must exercise {flag} CLI surface, failing on nonzero exit")
    win_runs = [step.get("run", "") for step in windows_shards["steps"]]
    if "git diff --check" not in win_runs:
        raise ValueError("Windows job must run git diff --check")


def run_manual_step(step, cwd, env):
    # Hosted runners substitute the script path into the shell argument string.
    with tempfile.TemporaryDirectory(prefix="runner temp ") as directory:
        script = Path(directory) / "manual check.py"
        script.write_text(step["run"], encoding="utf-8")
        argv = shlex.split(step["shell"].format(script))
        if argv != ["python", "-I", str(script)]:
            raise AssertionError("The isolated verifier must receive the entire script path")
        return subprocess.run([sys.executable, *argv[1:]], cwd=cwd, env=env,
                              capture_output=True, text=True)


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

    def test_rejects_lost_tag_coverage_or_restored_feature_pushes(self):
        for push in ({"branches": ["main"]},
                     {"branches": ["main"], "tags": ["*"]},
                     {"branches": ["**"], "tags": ["**"]}):
            with self.subTest(push=push):
                candidate = copy.deepcopy(self.workflow)
                candidate["on"]["push"] = push
                with self.assertRaises(ValueError):
                    check_workflow(candidate)

    def test_rejects_pr_filters_or_unrestricted_dispatch(self):
        for events in (
            {"push": self.workflow["on"]["push"], "pull_request": ""},
            {**self.workflow["on"], "pull_request": {"paths": ["scripts/**"]}},
            {**self.workflow["on"], "pull_request": {"types": ["ready_for_review"]}},
            {**self.workflow["on"], "workflow_dispatch": ""},
            {**self.workflow["on"], "repository_dispatch": ""},
        ):
            with self.subTest(events=events):
                candidate = copy.deepcopy(self.workflow)
                candidate["on"] = events
                with self.assertRaises(ValueError):
                    check_workflow(candidate)

    def test_rejects_default_python_wrong_version_or_manual_cache(self):
        for job in ("validate", "validate-windows-shard"):
            with self.subTest(job=job, setup="after target resolution"):
                candidate = copy.deepcopy(self.workflow)
                steps = candidate["jobs"][job]["steps"]
                steps[0], steps[1] = steps[1], steps[0]
                with self.assertRaises(ValueError):
                    check_workflow(candidate)
            for index, change in (
                (0, {"if": AUTO_IF}),
                (4, {"if": MANUAL_IF}),
                (0, {"with": {"python-version": "3.x"}}),
                (0, {"with": {"python-version": "3.14", "cache": "pip"}}),
                (4, {"with": {"python-version": "3.x", "cache": "pip",
                              "cache-dependency-path": "requirements-dev.txt"}}),
            ):
                with self.subTest(job=job, index=index, change=change):
                    candidate = copy.deepcopy(self.workflow)
                    steps = candidate["jobs"][job]["steps"]
                    steps[index] = {**steps[index], **change}
                    with self.assertRaises(ValueError):
                        check_workflow(candidate)

    def test_manual_target_selection(self):
        steps = self.workflow["jobs"]["validate"]["steps"]
        windows = self.workflow["jobs"]["validate-windows-shard"]["steps"]
        self.assertEqual(steps[:5], windows[:5])
        sha, base_sha = "a" * 40, "b" * 40
        for branch, expected, workflow_ref, output in (
            ("", "", "main", {"ref": "", "sha": base_sha}),
            ("feature/test", sha, "main", {"ref": "refs/heads/feature/test", "sha": sha}),
            ("", sha, "main", None), ("feature/test", "", "main", None),
            ("feature/test", "abcd", "main", None), ("feature/test", "A" * 40, "main", None),
            ("feature..test", sha, "main", None), ("refs/pull/1/merge", sha, "main", None),
            ("feature\nref=main", sha, "main", None), ("", "", "unreviewed", None),
        ):
            with self.subTest(branch=branch, expected=expected, workflow_ref=workflow_ref):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "output"
                    env = {**os.environ, "GITHUB_OUTPUT": str(path), "GITHUB_SHA": base_sha,
                           "GITHUB_REF": "refs/heads/" + workflow_ref, "CANDIDATE_BRANCH": branch,
                           "CANDIDATE_SHA": expected}
                    result = run_manual_step(steps[1], tmp, env)
                    if output is None:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(path.exists())
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(dict(line.split("=", 1) for line in
                                              path.read_text(encoding="utf-8").splitlines()), output)

    def test_manual_checkout_must_match_exact_revision(self):
        verify = self.workflow["jobs"]["validate"]["steps"][3]
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
            subprocess.run(["git", "-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid",
                            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "fixture"],
                           cwd=tmp, check=True)
            sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp, text=True).strip()
            for expected, success in ((sha, True), ("0" * 40, False)):
                with tempfile.TemporaryDirectory() as runner_temp:
                    result = run_manual_step(verify, runner_temp,
                                             {**os.environ, "EXPECTED_SHA": expected,
                                              "GITHUB_WORKSPACE": tmp, "PYTHONPATH": tmp})
                self.assertEqual(result.returncode == 0, success, result.stderr)
                self.assertIn(sha, result.stdout if success else result.stderr)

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


    def test_rejects_skipping_required_windows_shards_or_bypassing_aggregate(self):
        for job, condition in (("validate-windows-shard", "github.event_name != 'pull_request'"),
                               ("validate-windows", "always()")):
            with self.subTest(job=job):
                candidate = copy.deepcopy(self.workflow)
                candidate["jobs"][job]["if"] = condition
                with self.assertRaises(ValueError):
                    check_workflow(candidate)
        for change in ({"needs": []}, {"if": "success()"}):
            candidate = copy.deepcopy(self.workflow)
            candidate["jobs"]["validate"].update(change)
            with self.assertRaises(ValueError):
                check_workflow(candidate)
        candidate = copy.deepcopy(self.workflow)
        candidate["jobs"]["validate"]["steps"][5]["run"] = "true"
        with self.assertRaises(ValueError):
            check_workflow(candidate)

if __name__ == "__main__":
    unittest.main()
