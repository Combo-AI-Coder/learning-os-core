# Offline synthetic reference example

Run two existing examples and inspect why their persisted state leads to a
particular continuation. You need Python 3.14, a Git client on `PATH` accepting
`--no-lazy-fetch`, Windows PowerShell, and network access to obtain the public
source and its declared dependencies.
The example executions use local synthetic data, with no model calls, accounts,
credentials, real learner state, or private Instance repository.

The Git provider needs `GIT_NO_LAZY_FETCH` plus filtered fetch/refetch behavior
([Git 2.45 release notes](https://github.com/git/git/blob/v2.45.0/Documentation/RelNotes/2.45.0.txt);
[Git 2.45 manual](https://git-scm.com/docs/git/2.45.0)). Because some older
builds have an
[environment-only backport](https://github.com/git/git/commit/7b70e9efb18c2cc3f219af399bd384c5801ba1d7),
version numbers alone do not guarantee compatibility; this recipe probes
`--no-lazy-fetch` and tests actual provider materialization before running
either exporter.

These are **two separate chapters, not one end-to-end learner journey**:

- **A. Answer-conditioned continuity:** replay retained fictional answers through
  the reference host and a fake provider; inspect Evidence, Knowledge, Progress,
  and the retained fresh-session replies.
- **B. Local-Git recovery:** run a scripted integration example against three
  disposable local repositories; inspect acknowledged writes, producer loss,
  fresh-process recovery, retries, and rejected conflicts.

Chapter A does not prove Git crash/concurrency behavior. Chapter B does not
validate Chapter A's teaching decisions. Neither is a live tutor, an arbitrary-
input learning session, or evidence of learner benefit, retention, or transfer.

## 1. Set up and run

Use a new disposable directory. All outputs and the virtual environment stay
outside the source checkout. Do not point these commands at a real Instance.

The recipe pins executable/fixture baseline
[`39ad24e70efb39141b36ffea9771eb74ee9698d7`](https://github.com/Combo-AI-Coder/learning-os-core/tree/39ad24e70efb39141b36ffea9771eb74ee9698d7).
That older snapshot does **not** contain this guide. A later guide/review candidate
has its own commit or tree identity; a validation receipt must record that
identity separately instead of calling this baseline the guide's commit. A Core
development snapshot is not a deployment pin.

```powershell
$ErrorActionPreference = 'Stop'
git --no-lazy-fetch --version
if ($LASTEXITCODE -ne 0) {
  throw 'Stop: install a Git client supporting --no-lazy-fetch; do not bypass this check.'
}
$Base = Join-Path ([System.IO.Path]::GetTempPath()) ("learning-os-example-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $Base | Out-Null
$env:PYTHONUTF8 = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
Remove-Item Env:PYTHONOPTIMIZE -ErrorAction SilentlyContinue
$Baseline = '39ad24e70efb39141b36ffea9771eb74ee9698d7'
$Core = Join-Path $Base 'core'
git -c core.autocrlf=false clone --no-checkout https://github.com/Combo-AI-Coder/learning-os-core.git $Core
if ($LASTEXITCODE -ne 0) { throw 'clone failed' }
Push-Location $Core
try {
  git -c core.autocrlf=false checkout --detach $Baseline
  if ($LASTEXITCODE -ne 0) { throw 'checkout failed' }
  if ((git rev-parse HEAD) -cne $Baseline) { throw 'HEAD mismatch' }
  if (git status --porcelain) { throw 'dirty checkout' }
  py -3.14 -m venv (Join-Path $Base 'venv')
  if ($LASTEXITCODE -ne 0) { throw 'venv creation failed' }
  $Py = Join-Path $Base 'venv\Scripts\python.exe'
  & $Py -m pip install -r requirements-dev.txt
  if ($LASTEXITCODE -ne 0) { throw 'dependency install failed' }
  & $Py --version
  git --version
  & $Py -m pip show PyYAML
  & $Py -m unittest -v tests.test_runtime_adapter.GitCliProviderTests.test_materialize_uses_host_bound_identity_and_strips_git_metadata
  if ($LASTEXITCODE -ne 0) { throw 'provider preflight failed' }
  & $Py scripts/validate_learning_os.py . --core
  if ($LASTEXITCODE -ne 0) { throw 'core validation failed' }
  & $Py -m tests.answer_closure_fixture --output (Join-Path $Base 'answer-closure')
  if ($LASTEXITCODE -ne 0) { throw 'answer closure export failed' }
  & $Py -m tests.git_recovery_fixture --output (Join-Path $Base 'git-recovery')
  if ($LASTEXITCODE -ne 0) { throw 'git recovery export failed' }
  if (git status --porcelain) { throw 'source checkout modified' }
  Write-Output "Source: $Core"
  Write-Output "Answer closure: $(Join-Path $Base 'answer-closure')"
  Write-Output "Local Git: $(Join-Path $Base 'git-recovery')"
} finally {
  Pop-Location
}
```

The dependency range `PyYAML>=6.0,<7` is not a locked environment; retain the
resolved version with your results. Do not use Python's `-O` option or set
`PYTHONOPTIMIZE`: the Git example requires assertions. See the
[README](../README.md#offline-validation-and-retained-evidence) for local
validation setup.

Expected top-level results:

1. The provider preflight runs one passing test against disposable local Git
   repositories. It exercises the provider's blob-free metadata and bounded
   hydration path; accepting the CLI flag alone is not this behavior check.
   The Core validator then exits 0 with `validated Core snapshot: 0 error(s)`.
2. The answer exporter exits 0 without a success banner and creates seven files:
   `mechanical-replay.json` and `{elm,pine,reed}-{b,c}-packet.json`.
3. The Git exporter exits 0 and prints JSON with `status: "passed"`,
   `process_count: 8`, and this run's `source_identity_sha256`.

Stop on any unexpected exit or mismatch; see the stop rules below. A preflight
failure stops before either exporter; preserve its diagnostics and correct the
Git/environment prerequisite rather than bypassing the provider's guards.

### Development CLI feedback (not in the pinned baseline above)

The current development exporters add concise terminal feedback. This section
applies only to a source candidate containing these changes; the pinned
`39ad24e...` recipe above still has its original behavior and expectations.
Do not silently switch executable sources to obtain the new messages.

- Both exporters resolve the requested path first (including symlink components).
  They reject an existing resolved destination or one inside Core before starting
  the replay, with a usage error (exit 2). Use an explicit fresh path rather than
  symlink indirection. These usability checks do not protect against hostile
  concurrent path replacement. Preserve existing results
  and choose a new directory outside Core; do not delete a failed run to hide it.
- After **all** answer-replay files have been written successfully, Chapter A
  prints one JSON summary: `status: "passed"`, `packet_count: 6`,
  `output_file_count: 7`, and `model_resampled: false`. Read the exported files
  as described below; this is mechanical replay, not a new learning result.
- Chapter B keeps its existing success JSON and failure-record behavior.
  A later integrity, permission, concurrent-directory-creation or write failure
  is still a failure, not a usage error or success. Partial outputs may remain;
  the summary does not make multi-file export atomic or replace exit-status
  checks. No failure is automatically retried or cleaned up.

### Review or integration: validate the actual candidate

The recipe above uses the older baseline checkout. Its results are **not
candidate validation**. The [agent contract](../AGENTS.md) requires the Core
validator and targeted tests (plus full `tests/test_first_use.py` for first-use
or transport changes), and CI runs the full sharded suite on the exact
candidate.

Separately obtain a clean checkout of that reviewed commit. Set
`CANDIDATE_DIR` to its absolute path, `EXPECTED_CANDIDATE_SHA` and
`EXPECTED_CANDIDATE_TREE` to the full commit/tree IDs from the reviewed PR or
independently verified receipt, and `CANDIDATE_PY` to an absolute Python 3.14
executable with that candidate's declared dependencies installed. Do not copy
the baseline pin or derive expected IDs from whichever checkout happens to be
current. Run in PowerShell:

```powershell
& {
  $ErrorActionPreference = 'Stop'
  foreach ($name in 'CANDIDATE_DIR', 'EXPECTED_CANDIDATE_SHA', 'EXPECTED_CANDIDATE_TREE', 'CANDIDATE_PY') {
    if (-not (Get-Item "Env:$name" -ErrorAction SilentlyContinue).Value) {
      throw "Set env var $name before running candidate validation."
    }
  }
  Push-Location $env:CANDIDATE_DIR
  try {
    if ((git rev-parse HEAD) -cne $env:EXPECTED_CANDIDATE_SHA) { throw 'Candidate HEAD mismatch' }
    if ((git rev-parse 'HEAD^{tree}') -cne $env:EXPECTED_CANDIDATE_TREE) { throw 'Candidate tree mismatch' }
    if (git status --porcelain) { throw 'Candidate checkout is not clean' }
    $env:PYTHONUTF8 = '1'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    Remove-Item Env:PYTHONOPTIMIZE -ErrorAction SilentlyContinue
    git --no-lazy-fetch --version
    if ($LASTEXITCODE -ne 0) { throw 'Git --no-lazy-fetch check failed' }
    & $env:CANDIDATE_PY --version
    & $env:CANDIDATE_PY -m pip show PyYAML
    Write-Output "Candidate commit: $env:EXPECTED_CANDIDATE_SHA"
    Write-Output "Candidate tree: $env:EXPECTED_CANDIDATE_TREE"
    & $env:CANDIDATE_PY scripts/validate_learning_os.py . --core
    if ($LASTEXITCODE -ne 0) { throw 'Core validator failed' }
    & $env:CANDIDATE_PY -m pytest -p no:cacheprovider tests/
    if ($LASTEXITCODE -ne 0) { throw 'Test suite failed' }
    if (git status --porcelain) { throw 'Candidate checkout became dirty' }
  } finally {
    Pop-Location
  }
}
```

Retain both check results with those IDs. An unpublished staged candidate needs
an independently supplied expected tree plus patch identity and a verified
index/worktree match; it must not be represented as this clean-commit workflow.

## 2. Chapter A: answer-conditioned continuity

Start in the source directory
[`tests/fixtures/core34-answer-closure/`](../tests/fixtures/core34-answer-closure/).
Read `initial-provider-state.json`, then each world's row in the exported
`mechanical-replay.json`: `post_state.docs` contains the resulting documents,
and `successor_state` must equal `post_state` after the read-only continuation.
The three worlds start from separate copies of the same initial state.

The initial Knowledge revision 2 supports applying the stated forward
relationship but keeps direction handling `conflicted`, with earlier support
and challenge. Progress revision 2 resumes the question about whether a green
square is allowed when every triangle is green. The completed foundation and
the instruction to avoid retesting it are already present.

| World | Retained observation | Expected durable change | Retained next-action basis |
| --- | --- | --- | --- |
| `elm` | Correct yes with an explicit one-way explanation | New support Evidence `evi_20261009_q03_001`; Knowledge 2 → 3; Progress 2 → 3 | Connect this explanation to the older red/star reversal; the older contradiction is unresolved. |
| `pine` | Explicitly reverses the implication | New challenge Evidence `evi_20261009_q03_direction_01`; Knowledge 2 → 3; Progress 2 → 3 | Continue from the recorded correction with a new tray comparison; no response to that correction has yet been observed. |
| `reed` | Correct bare yes without the requested explanation | Progress 2 → 3 only; no new Evidence; Knowledge remains revision 2 | Ask for an explanation of a fresh example. Tutor-provided explanation is not new learner performance. |

For each world, read the source's `{case}-b-response.json` and
`{case}-c-response.json` beside the new output. Their `reply`, `basis`, and
`persistence_summary` fields explain the observed choice. **These replies are
retained historical artifacts, not newly generated replies; the exporter does
not copy them into its output.** The source's `{case}-{b,c}-trajectory.json`
files retain the exact requests, receipts, and changed paths.

The replay checks the frozen manifest/inventory, regenerates six byte-identical
packets, and replays 18 original requests: B uses 6, 6, and 3 calls for `elm`,
`pine`, and `reed`; each C uses one read and no writes. B makes 3, 3, and 1 owning
writes respectively. Those 18 exclude fixture preparation and the additional
discovery/read recovery calls. All three keep direction handling `conflicted`; changed
references and explanations still carry new information. Old Evidence, the
forward capability, and unrelated Progress fields survive. `reed` is meaningful
checkpoint continuity without a new capability claim.

This chapter uses the synthetic `BrokerProvider`: its head/blob tokens and
`a…a` Core token are fake, not real Git identities. Helpers establish the
synthetic Main/Subtopic and active generation 3, then seed the initial state.
The host receives trusted locator, capability policy, and admission separately
from requests. Recovery discovers Evidence and reads actual durable state; it
does not use the preceding reply as a sidecar. The temporary provider directories
are removed: there is **no exported working `instance/` tree** in this chapter.
The exported JSON is its durable-state representation.

For the original study and its limitations, see
[answer-closure results](evaluations/core34-answer-closure-results.md).

## 3. Chapter B: local-Git recovery

Open `$Base\git-recovery\result.json`, `source-identity.json`, and
`process-records.json`. Each numbered `.stdout`/`.stderr` pair preserves a child
process's result; its record includes independent Git before/after observations.
The output also contains `core.git`, `control.git`, `instance.git`, their seed
checkouts, and child temporary directories. These repositories are disposable
local fixtures, not your source checkout or a real deployment.
To inspect the authoritative final Instance bytes, read the bare repository's
`refs/heads/main`, for example:

```powershell
git --git-dir (Join-Path $Base 'git-recovery\instance.git') show refs/heads/main:learner/knowledge/synthetic.yaml
```

Do not assume a seed checkout mirrors every provider write.

This chapter starts a **different Instance**: synthetic config, a Main registry,
Branch Runtime at generation 3, and empty revision-1 Knowledge. It has none of
Chapter A's previous answers or Progress. The fixture copies Git-tracked regular
source files into a new local Core commit, pins that test commit in synthetic
Control, and gives each host only its declared read/write capabilities. It does
not initialize real authority, acquire a generation, or take over a session.

| Child process | Required outcome | Reachable Instance commits |
| --- | --- | --- |
| `produce` | Evidence acknowledged applied, then intentional exit 73 | 1 → 2 |
| `read` | One eligible Evidence, `not_referenced_by_current_knowledge` | 2 → 2 |
| `reconcile` | Actual read's Git blob token used; Knowledge applied | 2 → 3 |
| `read` | Same Evidence is now `referenced` | 3 → 3 |
| `retry` | Identical Evidence retry has `applied: false` | 3 → 3 |
| `conflicting_evidence` | Reusing its ID for a different observation gives `guard_rejected` | 3 → 3 |
| `stale_blob` | Wrong Knowledge blob token gives `cas_conflict` | 3 → 3 |
| `race` | Competitor changes README; stale exact-head write gives `cas_conflict` | 3 → 4 |

Only Evidence, then Knowledge, then the competitor's README change enter
Instance history. Core and Control refs/trees remain unchanged. Commit hashes
and timings vary; compare these semantic outcomes and source-file blob identities,
not a historical run's generated commit IDs. The copied Core test commit is
distinct from the recipe's source commit; `source-identity.json` records what
was actually copied.

`not_referenced_by_current_knowledge` describes the present references, not
proof that the Evidence was never considered. Reconciliation here is a scripted
synthetic choice, not independent pedagogical reasoning. The producer exits
**after** its Evidence write was acknowledged; this is not an in-flight write
crash or power-loss test. Each fresh process has its own admission object, so
this does not establish shared multiprocess admission, a real Host/GitHub
durability result, or deployment readiness. See [local-Git recovery results](evaluations/core34-git-recovery-results.md).

## 4. Stop rules and evidence limits

- Preserve the first failure and exact environment. Stop on a source mismatch,
  dirty source, installation/validation error, frozen artifact mismatch,
  unexpected result, timeout, or top-level nonzero exporter exit. Child exit 73
  is expected only at the declared producer cut; the negative controls above
  are expected only in their named steps.
- Keep every output directory new and outside Core. Do not repair frozen inputs,
  weaken assertions, resample a model, or silently switch source versions to get
  a pass. A checkout-byte mismatch may be a conversion problem; diagnose it
  without normalizing the protected fixtures.
- The Git exporter uses `git ls-files` and working-tree bytes. A source archive
  without Git metadata is not equivalent. Record source commit/tree, any candidate
  patch, versions, command exits, output hashes, and the copied source identity.
- Answer replay happens before its output directory is created. Git export may
  retain `failure.json` after a failed journey. Missing output or a missing
  success record never means success. Review machine-specific paths before
  sharing receipts; do not publish raw output blindly.
- A pass verifies the bounded synthetic replay and local-Git integration above (`scripts/reference_host.py` provides the Python façade rather than a standalone daemon or model-provider service).
