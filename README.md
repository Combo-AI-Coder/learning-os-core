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

Follow the [CLI and MCP quickstart](docs/local-mcp-quickstart.md) to try a
geometry activity, save a checkpoint and resume it in a fresh session.
You can revise a goal, switch units or reassess an observation without
rebuilding the topic. Store the Instance in a separate directory.

## Manually run the validation CI

In **Actions → Validate Learning OS Core → Run workflow**, use `main` for
the workflow itself. Leave both inputs blank to validate that run's `main`
commit. To validate a candidate instead, enter a branch **in this repository**
and its full, lowercase 40-character head SHA. Using the CLI:

    gh workflow run validate.yml --ref main -f candidate_branch=BRANCH -f candidate_sha=FULL_COMMIT_SHA

The required validation job and every Windows shard verify a manual checkout before installing or running
candidate code. A moved branch fails rather than testing the wrong revision.
GitHub attaches this `workflow_dispatch` run to `main`: verify the logged checkout
SHA and result in the required Windows validation job and all four Windows shards. A manual result is neither
a `push` check for `main` nor the PR check (which tests the merge result).
The Windows shards run on all workflow events, including pull requests.
It does not merge anything or change the Runtime-Control deployment pin.

## Offline validation and retained evidence

Choose the validation mode explicitly. Use `--core` for this checkout and
the `--instance` or `--deployment` examples below for split snapshots.
Use `--legacy` only for an archived single-repository layout.
For local learning files use [the local CLI](docs/local-mcp-quickstart.md)
and its `validate` command.

Use Python 3.12 (the current CI baseline). The aggregate test suite also needs
Git on `PATH`. Install the declared Python dependencies from
`requirements-dev.txt` in an isolated virtual environment. From the repository
root on POSIX, run the validator and select tests for the affected behavior.
This example targets the local learning engine.

    python -m venv ../learning-os-core-venv
    ../learning-os-core-venv/bin/python -m pip install -r requirements-dev.txt
    ../learning-os-core-venv/bin/python scripts/validate_learning_os.py . --core
    ../learning-os-core-venv/bin/python -m unittest discover -s tests -p 'test_local_learning_os.py'

To run the full suite locally:

    ../learning-os-core-venv/bin/python -m unittest discover -s tests -v

On Windows PowerShell, first set `$env:PYTHONUTF8 = '1'` for the current
session, matching the Windows CI environment. Create the virtual environment
with the same first command, then replace `../learning-os-core-venv/bin/python`
with `..\learning-os-core-venv\Scripts\python.exe` in the remaining commands.
Use that environment's Python for the other validation commands below as well. Dependency
installation may need package-index access; the validation and synthetic replay
use local fixtures, without model calls or live learner/provider access.

For a runnable two-chapter walkthrough, see the
[offline synthetic reference example](docs/reference-example.md). It explains
answer-conditioned continuity and local-Git recovery, with separate fixtures,
expected outputs, and the limits of what each run establishes.

For a smaller evidence-reading entry, see the
[Core #19 offline intake-control replay](docs/evaluations/core19-intake-controls-results.md#reproduce-the-retained-evidence-offline),
covering scope/set/reset/inheritance on pre-seeded synthetic inputs.

For trusted blank first-use results (inactive staging, activation, lost-response
recovery, and isolated-context A/B sample), see the
[Core #19 synthetic first-use evidence](docs/evaluations/core19-first-use-results.md).
The reference uses fixed next-token prediction and context milestones.
The synthetic host recognizes common English and Chinese requests for
next-token prediction and probability distributions. It checks for explicit
exclusions in the same clause before selecting the lesson. This is a limited
text matcher. Hosts can supply their own `lesson_matches` function for
ambiguous wording or other languages. Selection happens before a new setup. Recovery reuses the
prepared documents and the original four-field intent. For unrelated subjects
use the local quickstart to author your own activities. Local setup establishes
no runtime binding or Main Branch authority.

The V0.4-B2-B split-aware Instance surface validates a materialized Instance
snapshot against a locally materialized Core snapshot plus an explicit
synthetic trusted deployment binding:

    python scripts/validate_learning_os.py <instance> --instance \
        --core-snapshot <core> --deployment-binding <binding.yaml>

The V0.4-B2-C deployment surface validates an offline split deployment. Each
snapshot is a `RepositorySnapshot`: a materialized tree plus caller-supplied
trusted provenance (`repository_id`, and for the deployed Core the exact
pinned 40-hex `commit_sha`). Identity is never read from repository content;
missing or mismatched trusted metadata fails closed:

    python scripts/validate_learning_os.py . --deployment \
        --control-snapshot <control> \
        --core-snapshot <core> \
        --instance-snapshot <instance> \
        --locator <locator.yaml> \
        --provenance <provenance.yaml>

`validate_deployment` reuses `validate_core()` and `validate_instance()`
instead of duplicating them, enforces the allowlist-only Runtime-Control
deployment contract, and rejects Instance identity, lineage, migration
transaction, or credential content in the public contract. See
`protocol/runtime-bootstrap.md` for the trust model and explicit non-goals
(no repository resolution, no GitHub lookup, no live fetch, no platform
permission checks).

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

Pull requests, pushes to `main`, tag pushes and manual runs trigger all four Windows shards (90 minutes each). The required `validate` job explicitly rejects any non-success shard and runs both existing synthetic CLI checks. The compatibility `validate-windows` aggregate remains on main/tag pushes and manual runs. Native POSIX CI is no longer a release gate; existing POSIX compatibility code remains and a Windows result is not proof of POSIX execution.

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
