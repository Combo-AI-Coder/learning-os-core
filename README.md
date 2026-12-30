# Learning OS — Core

Release: 0.4.0

This repository is the reusable Core plane for the Learning OS V0.4
separation architecture. The current product direction is a learner-owned,
longitudinal learning system for advanced self-directed learning; see
[`docs/product-direction.md`](docs/product-direction.md). Core content never
self-asserts deployment status: the public Runtime-Control contract is the
sole authority that deploys an exact Core commit.

The Core plane owns reusable product semantics only: the Core contract
(`config/core.yaml`, schema 0.4), protocol documents, the deterministic
validator, synthetic tests, and stable reusable domain templates. It contains
no learner state, no Evidence, no Instance or deployment authority, and no
credentials. All test fixtures are synthetic.

## Local Learning OS

Start in an empty Instance directory separate from this Core checkout (optionally
run `git init` there to keep history). Using Python 3.14 with PyYAML installed,
run `scripts/los_cli.py` or attach `scripts/learning_os_mcp.py` as an MCP stdio
server:

1. Create a topic and unit from your own local material (`init-topic`).
2. Record observations and mistakes (`evidence`, e.g., `--direction challenge` or
   `support`), and reassess them without mutating originals
   (`reinterpret-evidence`).
3. Save a resume position (`checkpoint`) and revision-checked claims
   (`knowledge`), then continue in a fresh process (`context` or `list`).
4. Check local files against this Core checkout (`validate`), which reports
   `mode: local` and `runtime_authority: not_checked`.

Follow the [CLI and MCP quickstart](docs/local-mcp-quickstart.md) for the exact
commands, arguments, and recovery steps.

## Manually run the validation CI

In **Actions → Validate Learning OS Core → Run workflow**, choose `main` as the
workflow branch. Leave both inputs blank to validate that run's `main` commit.
To validate a candidate instead, enter a plain branch name **in this
repository** and its full lowercase 40-character head SHA. Using PowerShell:

```powershell
gh workflow run validate.yml --ref main -f candidate_branch=BRANCH -f candidate_sha=FULL_COMMIT_SHA
```

Each Windows shard and the `validate` job select Python 3.14 before resolving
the manual target and verify the checkout SHA before installing or running
candidate code. A moved branch fails. GitHub attaches a
`workflow_dispatch` run to `main`: verify the logged checkout SHA and results in
all four `validate-windows-shard` jobs and the `validate` aggregator job. A
manual run is neither a `push` check for `main` nor a `pull_request` check. It
does not merge anything or change the Runtime-Control deployment pin.

## Offline validation and retained evidence

Choose the validation mode explicitly: `--core` for this checkout, `--instance`
or `--deployment` for split snapshots, and `--legacy` (read-only) only for an
archived single-repository layout. For local learning files, use
`scripts/los_cli.py validate`.

Use Python 3.14 (the CI baseline) with Git on `PATH`. In Windows PowerShell,
install `requirements-dev.txt` in an isolated virtual environment outside Core.
If the Python launcher is unavailable, replace `py -3.14` with the path to
your Python 3.14 executable.

```powershell
$env:PYTHONUTF8 = '1'
py -3.14 -m venv ..\learning-os-core-venv
$py = '..\learning-os-core-venv\Scripts\python.exe'
& $py -m pip install -r requirements-dev.txt
& $py scripts/validate_learning_os.py . --core
& $py -m unittest discover -s tests -p 'test_local_learning_os.py'
```

To run the full test suite locally:

```powershell
& $py -m pytest -p no:cacheprovider tests/
```

Dependency installation may require package-index access; validation and
synthetic tests use local fixtures only, with no model calls or live
learner/provider access.

Retained synthetic examples (separate from the local CLI flow above):

- [Offline synthetic reference example](docs/reference-example.md): two-chapter
  walkthrough for answer-conditioned continuity and local-Git recovery.
- [Core #19 intake-control replay](docs/evaluations/core19-intake-controls-results.md#reproduce-the-retained-evidence-offline):
  scope/set/reset/inheritance on pre-seeded synthetic inputs.
- [Core #19 synthetic first-use evidence](docs/evaluations/core19-first-use-results.md):
  inactive staging, activation, and lost-response recovery for a fixed
  next-token prediction and context lesson. Its limited text matcher checks
  explicit clause-level exclusions before selecting the lesson (hosts may supply
  `lesson_matches`). Local setup establishes no runtime binding or Main Branch
  authority.

The `--instance` surface validates a materialized Instance snapshot against a
locally materialized Core snapshot plus an explicit synthetic trusted
deployment binding:

```powershell
& $py scripts/validate_learning_os.py <instance> --instance `
  --core-snapshot <core> `
  --deployment-binding <binding.yaml>
```

The `--deployment` surface validates an offline split deployment. Each snapshot
is a `RepositorySnapshot`: a materialized tree plus caller-supplied trusted
provenance (`repository_id`, and for deployed Core the exact 40-hex
`commit_sha`). Identity is never read from repository content; missing or
mismatched trusted metadata fails closed:

```powershell
& $py scripts/validate_learning_os.py . --deployment `
  --control-snapshot <control> `
  --core-snapshot <core> `
  --instance-snapshot <instance> `
  --locator <locator.yaml> `
  --provenance <provenance.yaml>
```

For an archived single-repository layout (read-only):

```powershell
& $py scripts/validate_learning_os.py <legacy-root> --legacy
```

`validate_deployment` reuses `validate_core()` and `validate_instance()`,
enforces the allowlist-only Runtime-Control deployment contract, and rejects
Instance identity, lineage, migration transaction, or credential content in the
public contract. See `protocol/runtime-bootstrap.md` for the trust model and
non-goals (no repository resolution, no GitHub lookup, no live fetch, no
platform permission checks).

All Instance and deployment test fixtures are synthetic programmatic
temporaries; no real learner state, real Evidence, or credentials are ever
materialized.

Core mutation follows PR-required governance. Deployed Runtime resolves and
reads the exact Core commit pinned by Runtime-Control; advancement of this
repository's `main` branch alone does not change the deployed Core.

## CI event coverage

Before proposing integration, run the Core validator and fast tests for the
affected behavior. Changes to first-use or transport behavior also require the
full `tests/test_first_use.py` suite locally or in CI.

The required PR check is Windows `validate` (15-minute job limit after all four shards succeed). It runs on the
merge result for mergeable PRs, including drafts. Resolve merge conflicts
before expecting a `pull_request` run. Feature branch pushes alone do not
trigger validation.

Pull requests, pushes to `main`, tag pushes and manual runs trigger all four Windows shards (90 minutes each). The required `validate` job explicitly rejects any non-success shard and runs both existing synthetic CLI checks. The compatibility `validate-windows` aggregate remains on main/tag pushes and manual runs.

The source-contract tests in `tests/test_ci_workflow.py` guard the trigger mapping
and workflow structure.

## Thin reference host

The development reference host façade in `scripts/reference_host.py` exposes
seven bounded operations: learning-context read, Evidence discovery,
Main-bound learning-checkpoint save, Evidence creation, Knowledge reconciliation,
and scoped intake preference set/reset. Trusted locator, repository/provider
bindings, capability policy, and broker session authority remain host-side. See
[`docs/reference-host.md`](docs/reference-host.md) for the boundary and
synthetic coverage.

## REST provider safety and compatibility

`GitHubApiProvider` is read-only by default and bounds response/archive expansion.
It uses the same portable path policy as the Git CLI provider. Legacy Contents API
blob-CAS callers must explicitly opt into numeric repository identities with the
keyword-only `writable_repository_ids` constructor argument, using host-trusted
configuration. A token with write scope is not this opt-in.

The REST provider still rejects exact branch-head CAS, even with an allowlist;
it is not a replacement for `GitCliProvider` on broker-authorized write paths.
See `docs/audits/2026-10-02-rest-provider.md` for tests and remaining limits.
