# Learning OS Core agent contract

This repository is the reusable **product Core** for Learning OS. It owns reusable product semantics, protocols, validation logic, synthetic tests, and reusable Domain assets. It is not live deployment authority, learner/Instance state, or a project/session state database.

## Authority and plane boundaries

- Runtime-Control is authoritative for whether an exact Core commit is deployed. The current `main` branch is development state and does not self-deploy.
- Real learner state, Evidence, Instance state, credentials, private Control data, project/session writer state, and deployment pins do not belong in Core.
- Learning-specific Branch continuity and generation fencing remain product/runtime semantics where they protect learner-state continuity and writes.
- Agent/session/project-design collaboration state stays outside product Core unless a concrete product/runtime requirement independently justifies it. Do not introduce handoff/session machinery merely to preserve a particular Agent work surface.

## Mutation and verification
- Make implementation changes on a feature branch and publish them through a pull request; do not mutate protected `main` directly.
- Preserve the split Core / Instance / Runtime-Control trust model and target CAS / deployment fencing semantics.
- Use only synthetic fixtures in Core tests. Do not import real learner/private data for development or CI.
- Before proposing integration, run:
  - `python scripts/validate_learning_os.py . --core`
  - `python -m unittest discover -s tests -v`
- Core #34 only: for commit 941c41b04e5af2d404d654a0720983fe84a6ade3 and tree 7fe8d043b143adf98755ca187d020110470c8e0d, a cancelled attempt remains **skipped for this attempt; not verified**. Read-only source preparation may continue within its existing authorization. This does not waive the two commands above or advance the candidate into a mergeable Draft, formal integration review, or integration.
- For that exact case, an alternate evidence-collection route can count toward the original full verification only if the original integrator records its explicit authority and applicability in #34 and a qualified independent reviewer verifies the same checkout, unchanged two commands, complete local results for the applicable pre-Draft scope, and cleanup. Those local results must be complete before the original integration-entry point, including any mergeable Draft. Required Linux and Windows CI and applicable hosted synthetic CLI evidence remain separate: after the authorized PR is opened, they must complete before integration and do not supply pre-Draft local results. Missing provenance, cancellation, refusal, changed input, or an unmet safety condition means **not verified**; this is not permission to retry, seek a new executor, run tests, or relax an isolation refusal. This limited route ends with the case, on change of commit/tree, or on withdrawal of authorization. Required protected-branch checks, formal review, and separate Runtime-Control deployment remain unchanged.
