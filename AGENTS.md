# Learning OS Core agent contract

This repository is the reusable **product Core** for Learning OS. It owns reusable product semantics, protocols, validation logic, synthetic tests, and reusable Domain assets. It is not live deployment authority, learner/Instance state, or a project/session state database.

## Authority and plane boundaries

- Runtime-Control is authoritative for whether an exact Core commit is deployed. The current `main` branch is development state and does not self-deploy.
- Real learner state, Evidence, Instance state, credentials, private Control data, project/session writer state, and deployment pins do not belong in Core.
- Learning-specific Branch continuity and generation fencing remain product/runtime semantics where they protect learner-state continuity and writes.
- Agent/session/project-design collaboration state stays outside product Core unless a concrete product/runtime requirement independently justifies it. Do not introduce handoff/session machinery merely to preserve a particular Agent work surface.

## Mutation and verification
- Make implementation changes on a feature branch and integrate them through a pull request. Direct pushes to protected `main` are forbidden.
- Preserve the split Core / Instance / Runtime-Control trust model and target CAS / deployment fencing semantics.
- Use only synthetic fixtures in Core tests. Do not import real learner/private data for development or CI.
- Before proposing integration, run `python scripts/validate_learning_os.py . --core` and fast targeted unit tests for the affected behavior. Changes to first-use or transport behavior require the full `tests/test_first_use.py` suite locally or in CI.
- Windows `validate` is the required PR check: it requires all four Windows shards and runs both synthetic CLI checks. The `validate-windows` compatibility aggregate runs on pushes to `main`, tag pushes, and manual `workflow_dispatch` runs. POSIX compatibility code remains, but native POSIX CI is outside the current release target; do not represent a Windows result as POSIX execution.
- Within an authorized task, the Agent may merge through the protected PR path once CI is green and Codex Review has passed with no unresolved findings. Major architecture or security changes and formal releases require explicit user approval to merge.
