# Local Learning OS quickstart

Use Python 3.12 with PyYAML installed in the interpreter that runs the scripts.
Choose an Instance directory separate from the Core checkout. An empty path is
enough to start. To track the Instance with Git, run `git init /path/to/instance`.

## CLI

Run these from the Core checkout. The example uses synthetic learning data.

Draw or picture triangles with side lengths 3, 4, 5 and 6, 8, 10. Match
corresponding sides and explain what their common scale factor tells you about
the corresponding angles. Record what you actually observed and save the next
step you want to try.

```sh
python scripts/los_cli.py --instance /path/to/instance init-topic geometry "Geometry" "Explain geometric relationships" --subtopic triangles --domain geometry
python scripts/los_cli.py --instance /path/to/instance list --json
python scripts/los_cli.py --instance /path/to/instance context geometry
python scripts/los_cli.py --instance /path/to/instance checkpoint geometry triangles --expected-revision 1 --return-point "Compare two similar triangles"
python scripts/los_cli.py --instance /path/to/instance evidence geometry triangles "Explained why corresponding angles match" --concept similarity --assistance "Used a diagram" --direction support --diagnosticity medium --confidence medium
```

Replace `EVIDENCE_ID` with the ID returned by `evidence`.

```sh
python scripts/los_cli.py --instance /path/to/instance knowledge geometry similarity explanation --state provisional --confidence medium --basis-summary "Explained one example" --support-evidence-refs '["EVIDENCE_ID"]'
python scripts/los_cli.py --instance /path/to/instance context geometry
python scripts/los_cli.py --instance /path/to/instance read-evidence EVIDENCE_ID
python scripts/los_cli.py --instance /path/to/instance validate
```

For each checkpoint, use the revision from `list` or `context`. If the revision
is stale, reload progress before saving again. Evidence capture defaults to
`deferred` with low ratings until you supply a classification. New citations
must match the domain, concept, capability, and cited direction. `knowledge`
accepts `--expected-revision`, with `0` for a new domain knowledge file.
`list` flags claims that need attention, including uncited, missing or weak
support. The cue reflects recorded state and citations. The teacher judges
whether the observations justify a claim.

Use `read-evidence` for any exact ID in this Instance, including older records
or records from another topic. Its `found` field distinguishes an absent record.
Use `context --recent-evidence-limit 0` to skip the recent Evidence scan.
When you determine that a claim has lost its sole basis, use
`remove-knowledge-claim DOMAIN CONCEPT CAPABILITY --expected-revision REVISION`
with the domain Knowledge revision from context. The scoped claim becomes
absent and the original Evidence stays available.

You can record a goal first and add a checkpoint target later. Repeat
`init-topic` with the topic, title and purpose and add
`--allow-existing-topic --subtopic NEW_ID`. An overview for a topic with
multiple subtopics includes `primary_resume` when the primary unit has a
saved action. Pass a subtopic ID to read that unit's complete context.
When a plan references a reusable Core node, `curriculum_assets` points to the
node in the Core checkout. Add `--include-probe-pointers` when choosing a probe.
Review the anchor's applicability and prerequisites before using it.

`LEARNING_OS_INSTANCE_DIR` can supply the Instance path for either entry point.

## MCP clients

In Antigravity, Claude Desktop, or another client that accepts an `mcpServers`
JSON configuration, add this entry with absolute paths. If the client cannot
find Python on PATH, use the absolute path to the Python executable with PyYAML.

```json
{
  "mcpServers": {
    "learning-os": {
      "command": "python",
      "args": ["/path/to/learning-os-core/scripts/learning_os_mcp.py", "--instance", "/path/to/instance"]
    }
  }
}
```

For Codex CLI, register the same stdio command with
[Codex MCP configuration](https://developers.openai.com/codex/mcp).

```sh
codex mcp add learning-os -- python /path/to/learning-os-core/scripts/learning_os_mcp.py --instance /path/to/instance
```

Start with `list_learning_state` to find a topic, then use
`get_learning_context` to resume. Use `read_evidence` for cited IDs and
`remove_knowledge_claim` for a revision-checked withdrawal. Pass
`include_probe_pointers: true` when the teaching decision calls for selecting
a probe for a referenced node. Run the CLI `validate` command for structural
checks. The server supports standard newline-delimited
stdio and Content-Length framing. [MCP transport specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

Writes update the Instance YAML directly. Add `--auto-commit` to a CLI write
or to the server's startup arguments to commit changed files in a Git worktree.
Each MCP write tool can override that default via `auto_commit`. If a Git commit
fails, the YAML changes remain on disk.

Local validation checks the Instance layout and content against this Core
checkout. Runtime-Control remains authoritative for deployed instances.
