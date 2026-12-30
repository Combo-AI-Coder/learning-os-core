# Local Learning OS quickstart

Use Python 3.14 with PyYAML installed. Check that `python --version` reports
3.14 in the shell that runs the commands below.
Local writes require Windows (`os.name == "nt"`). Choose an Instance directory
separate from the Core checkout. An empty path is enough to start. To track the
Instance with Git, run `git init $instance`.

Use this path to learn from local files. A write receipt with `yaml_saved: true`
confirms the files in `changed_paths`. A separate `validate` result with
`ok: true` confirms local content checks against this Core checkout. Both
report `mode: local` and `runtime_authority: not_checked`. Neither establishes
Main, an initial generation or deployed write access. The separate
[trusted first-use example](evaluations/core19-first-use-results.md) uses a
fixed prediction and context lesson. Its host selects the lesson from
the goal before initialization. There is no extra learner confirmation.

## CLI

Run these from the Core checkout. The example uses synthetic learning data.

Draw or picture triangles with side lengths 3, 4, 5 and 6, 8, 10. Match
corresponding sides and explain what their common scale factor tells you about
the corresponding angles. Record what you actually observed and save the next
step you want to try.

After setup, `checkpoint_saved: false` means the first learning position
is still to be saved. When `checkpoint_target` is empty, add a unit first.

```powershell
$instance = Join-Path ([IO.Path]::GetTempPath()) ("learning-os-demo-" + [guid]::NewGuid().ToString("N"))
$attemptId = [guid]::NewGuid().ToString("N")
python scripts/los_cli.py --instance $instance init-topic geometry "Geometry" "Explain geometric relationships" --subtopic triangles --domain geometry
python scripts/los_cli.py --instance $instance list --json
python scripts/los_cli.py --instance $instance context geometry
python scripts/los_cli.py --instance $instance checkpoint geometry triangles --expected-revision 1 --return-point "Compare two similar triangles"
python scripts/los_cli.py --instance $instance evidence geometry triangles "Explained why corresponding angles match" --attempt-id $attemptId --concept similarity --assistance "Used a diagram" --direction support --diagnosticity medium --confidence medium
```

Generate a new `attempt_id` before sending each distinct learner attempt (for
example, `[guid]::NewGuid().ToString("N")` in PowerShell or `uuid4().hex` in
Python). Reuse that exact ID only when retrying the same attempt after an
interrupted call or lost receipt. Allowed characters are ASCII letters, digits,
`.`, `_`, and `-` (starting with a letter or digit, up to 128 characters, no
`..`).

Replace `EVIDENCE_ID` with the ID returned by `evidence`. In Windows PowerShell
5.1, escape double quotes inside JSON arguments passed to native executables
(for example, `'[\"EVIDENCE_ID\"]'`). PowerShell 7.3+ accepts
`'["EVIDENCE_ID"]'` directly.

```powershell
python scripts/los_cli.py --instance $instance knowledge geometry similarity explanation --expected-revision 0 --state provisional --confidence medium --basis-summary "Explained one example" --support-evidence-refs '[\"EVIDENCE_ID\"]'
python scripts/los_cli.py --instance $instance context geometry
python scripts/los_cli.py --instance $instance read-evidence EVIDENCE_ID
python scripts/los_cli.py --instance $instance validate
```

For each checkpoint, use the unit's Progress revision from `list` or `context`.
Repeating an unchanged checkpoint at the current revision returns
`unchanged: true` without a new timestamp, revision or Git commit.
A stale request still fails. For `knowledge`, pass the domain revision from
`context` (for example, `knowledge.geometry.revision`) or `list` under
`knowledge_revisions`. Omitting it or supplying zero means create only.
If a revision is stale, reread the affected document and reconsider the change.

### Resume from observations

A fresh `context` includes a `resume_hint` when the chosen unit has a saved
position or an actionable milestone. Its `basis` identifies a checkpoint,
a ready-next suggestion, the current milestone or the suggested sequence.
Check the focus, any blockers and exit criteria against the learner's current
question. If `setup_issues` reports conflicting revisions or a dropped step,
read the unit's saved Progress before repairing it. The old checkpoint stays
readable, but resume suggestions are withheld until the conflict is resolved.

Compare `knowledge_cues` in `context` with the recorded claims in `knowledge`.
The same cues appear under `knowledge` in `list`. For example, a supported
claim can still have `needs_attention: true` because it has a challenge,
low confidence, weak support or a missing citation. Review the observations
before relying on it. A citation check alone cannot establish mastery.

Use `read-evidence` for any exact ID in this Instance, including older records
or records from another topic. Its `found` field distinguishes an absent record.
A positive recent limit bounds the returned observations. The first read
in a process scans the Evidence directory to sort by observation time.
A running server rechecks file metadata and reads new or changed records,
the requested window, citations and related interpretations. Relevant
observations can identify Knowledge domains even after curriculum links
change or the observations leave the recent window. Each CLI invocation
starts cold. No separate index is saved. Use
`context TOPIC --recent-evidence-limit 0` to skip Evidence reads and discovery
of domains from observations. Cited claims in the selected domains then
show `not_checked`. An uncited claim still shows `uncited`.

Evidence defaults to `deferred` with low ratings. New citations must match
the domain, concept, capability and direction. If later information changes
the interpretation, read the original and link the assessment to its ID.
For example, if the learner later reports that a hint supplied the answer,
record that report without inventing a second attempt.

```powershell
python scripts/los_cli.py --instance $instance reinterpret-evidence EVIDENCE_ID geometry similarity explanation "The diagram included the answer" --direction neutral --confidence high --diagnosticity low
```

The original stays immutable. The same assessment returns the same ID.
`related_interpretation_ids` flags other reports to review before relying on
a claim. An interpretation alone never changes Knowledge. Cite a supporting
or challenging assessment by its returned ID when justified. Only one
citation per underlying observation can be used in a single claim.
When you determine that a claim has lost its sole basis, use
`remove-knowledge-claim DOMAIN CONCEPT CAPABILITY --expected-revision REVISION`
with the domain Knowledge revision from context. The scoped claim becomes
absent and the original Evidence stays available.

### Add a unit to an existing topic

You can record a goal first with `init-topic` and add a checkpoint target
later. Supply the existing Topic ID, a new unit ID, the unit title and its
objective. For example, after creating `geometry` above, run:

```powershell
python scripts/los_cli.py --instance $instance append-subtopic geometry circles "Circles" "Compare radii and diameters" --domain geometry
python scripts/los_cli.py --instance $instance context geometry circles
```

For MCP, call `append_subtopic` with `topic`, `subtopic`, `subtopic_title` and
`objective`. Both interfaces accept optional `domain` and `milestones`.
A missing Topic or duplicate unit ID fails. A successful append advances
Topic Progress and preserves the Goal and Topic Plan, including their revisions.
The new unit's plan references the current Topic Plan revision.

In `context TOPIC`,
`suggested_by_topic_milestones` lists the materialized units and the IDs of
the Topic milestones that suggest each one. An empty list means the unit is
available without a corresponding suggestion in the current Topic Plan.
Use `context TOPIC NEW_ID` to read the appended milestones. A multi-unit
overview includes `primary_resume` when the primary unit has a saved action.
Check `list` for each unit's focus and `progress_updated_at` (when recorded).
This timestamp tracks a document update, which can include unit creation.
To continue circles after working on triangles, use `context geometry circles`.
Saving a checkpoint there leaves an existing primary unit in place.
To make a lasting change, use the revisions from fresh context.
After the examples above, the Topic Progress revision is 2 and the
Goal and Topic Plan revisions are both 1.

```powershell
python scripts/los_cli.py --instance $instance revise-goal geometry --expected-revision 1 --purpose "Explain geometric relationships using scale"
python scripts/los_cli.py --instance $instance set-primary-subtopic geometry circles --expected-revision 2
python scripts/los_cli.py --instance $instance revise-plan geometry --expected-revision 1 --expected-progress-revision 3 --expected-parent-revision 2 --add-milestones '[{\"id\":\"scale\",\"title\":\"Compare two radii\"}]' --suggested-sequence '[\"scale\",\"start\"]'
```

`revise-goal` changes wording without rewriting plans. `set-primary-subtopic`
uses Topic Progress and keeps each checkpoint. `revise-plan` advances the
selected Plan and its Progress together. Add `--subtopic UNIT` for unit edits.
Supply `--expected-parent-revision` to base a revision on an updated Goal
or parent Plan. Omit it to retain the original parent reference.
`--drop-milestones '["ID"]'` retires an item while keeping its description
and marking its status as dropped. Move any current checkpoint off it first.
Completed items remain. A supplied sequence lists each retained ID once.

### Link a curriculum node

For example, to link a starting activity to the curriculum, pass this JSON
array as `--milestones` on `append-subtopic`, or as the `milestones` argument
to MCP `append_subtopic`. The same array works when creating a new Topic
with an initial subtopic.

```json
[{
  "id": "compare",
  "title": "Compare next-token predictions",
  "exit_criteria": ["Explain the loss ordering for two predictions."],
  "curriculum_refs": [{"type": "curriculum_node", "domain": "modern-language-models", "id": "training.pretraining"}]
}]
```

When creating a Topic or adding a Topic milestone, you can supply
`completion_basis` to a milestone as nonblank text or a JSON object such as
`{"method": "held-out comparison", "criterion": "justify the ordering"}`.
It belongs to the Topic Plan and is rejected on append. `curriculum_refs`
belongs to the Subtopic Plan and requires a unit ID, as does `subtopic_title`.
References must resolve before saving. A successful check returns
`curriculum_check: resolved` for linked units. To repair an old link reported
in `unresolved_curriculum_refs`, use `revise-plan` with the unit and its
Plan and Progress revisions. Pass a mapping from milestone IDs to replacement
link arrays via `--curriculum-refs`. An empty array clears that milestone's links.
Fresh unit context returns `curriculum_assets` with canonical node IDs and paths.
A broken extension is reported under `curriculum_issues` without blocking
access to the saved checkpoint. Resolve those issues before relying on
assets from that domain. Writes still check every link in the edited plan.
Paths marked `curriculum_source: instance` refer to a local domain or extension.
Other paths are relative to Core. Read the curriculum's `requires`
edges for prerequisites. Add `--include-probe-pointers` when choosing a
probe and review the anchor's applicability before using it. Missing optional
assets or probe pointers alone do not invalidate a link.

`LEARNING_OS_INSTANCE_DIR` can supply the Instance path for either entry point.

## MCP clients

In Antigravity, Claude Desktop, or another client that accepts an `mcpServers`
JSON configuration, add this entry with absolute paths. If the client cannot
find Python 3.14 on PATH, use the absolute path to the Python 3.14 executable with PyYAML.

```json
{
  "mcpServers": {
    "learning-os": {
      "command": "python",
      "args": ["C:\\path\\to\\learning-os-core\\scripts\\learning_os_mcp.py", "--instance", "C:\\path\\to\\instance"]
    }
  }
}
```

For Codex CLI, register the same stdio command with
[Codex MCP configuration](https://developers.openai.com/codex/mcp).

```powershell
$core = (Get-Location).Path
$instance = Join-Path ([IO.Path]::GetTempPath()) ("learning-os-demo-" + [guid]::NewGuid().ToString("N"))
codex mcp add learning-os -- python (Join-Path $core "scripts\learning_os_mcp.py") --instance $instance
```

Start with `list_learning_state` to find a topic, then use
`get_learning_context` to resume. Use `read_evidence` for cited IDs and
`remove_knowledge_claim` for a revision-checked withdrawal. Pass
`include_probe_pointers: true` when the teaching decision calls for selecting
a probe for a referenced node. The editing tools are `revise_goal`,
`revise_plan`, `set_primary_subtopic` and `reinterpret_evidence`.
Run `validate_instance_local` or CLI `validate` for structural checks. The server supports standard newline-delimited
stdio and Content-Length framing. [MCP transport specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

Writes update the Instance YAML directly. Add `--auto-commit` to a CLI write
or to the server's startup arguments to commit changed files in a Git worktree.
Each MCP write tool can override that default via `auto_commit`.

When a Windows folder does not support hard links, a new document can
still be published by renaming the completed temporary file in the same
directory. If another writer creates the document first, its file is
preserved. Existing document edits still require their usual revision checks.

## Recover after an interrupted save

Check `git_status` separately from `yaml_saved`. The values are
`not_requested`, `skipped` (Git did not confirm a worktree) and
`committed` (with `commit_sha`). If a Git step fails after saving, the
error identifies the saved files with `yaml_saved` true and `git_status` set
to `unconfirmed`. CLI `--json` returns that receipt on stderr and MCP returns
it as an error result. Check Git history
and reread the saved state before retrying. For an observation recorded with
`--attempt-id` (MCP: `attempt_id`), resending the same ID and exact fields
returns the existing `evidence_id` with `unchanged: true`, `changed_paths: []`,
and `git_status: unchanged` without writing again or retrying Git. Reusing that
`attempt_id` with different fields or scope fails instead of writing. When
`attempt_id` is supplied without `concept`, omit `domain` and leave
`capability` at its default. A second
independent attempt needs a new `attempt_id`, even if the description is
identical. Without `attempt_id`, use `read-evidence EVIDENCE_ID` with the ID in
the error; repeating `evidence` without an ID normally creates another ID.

Numbered `attempt_id` and `reinterpret-evidence` records publish via
non-overwriting Windows rename and do not leave unnumbered pending links. If
`cleanup_status` is `incomplete`, publication succeeded but a temporary
link remains. Read back the returned ID first. For calls without `attempt_id`,
while the original link remains, an exact retry of the observation verifies
file identity and the saved fields, returns the existing ID and retries cleanup.
Once cleanup succeeds, identical unnumbered descriptions can again represent
distinct attempts.

On a caught write error, the local writer attempts to restore the files it
published. A process exit can still leave a partial setup. Run
`inspect-setup TOPIC UNIT` (MCP `inspect_setup`) for the intended unit, or
omit the unit for Topic-only setup. Check the returned paths and status
(`complete`, `absent`, `incomplete` or `needs_review`) and run `validate`.
Preserve partial or conflicting files for review before retrying.
For unchanged writes, `git_status: unchanged` and an empty `changed_paths`
indicate that no new save or commit was needed.
