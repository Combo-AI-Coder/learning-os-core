# Local Learning OS quickstart

Use Python 3.12 with PyYAML installed in the interpreter that runs the scripts.
Choose an Instance directory separate from the Core checkout. An empty path is
enough to start. To track the Instance with Git, run `git init /path/to/instance`.

## CLI

Run these from the Core checkout. The example uses synthetic learning data.

```sh
python scripts/los_cli.py --instance /path/to/instance init-topic geometry "Geometry" "Explain geometric relationships" --subtopic triangles --domain geometry
python scripts/los_cli.py --instance /path/to/instance list --json
python scripts/los_cli.py --instance /path/to/instance context geometry
python scripts/los_cli.py --instance /path/to/instance checkpoint geometry triangles --expected-revision 1 --return-point "Compare two similar triangles"
python scripts/los_cli.py --instance /path/to/instance evidence geometry triangles "Explained why corresponding angles match" --concept similarity --assistance "Used a diagram"
python scripts/los_cli.py --instance /path/to/instance knowledge geometry similarity explanation --state provisional --confidence medium --basis-summary "Explained one example"
python scripts/los_cli.py --instance /path/to/instance validate
```

For each checkpoint, use the revision from `list` or `context`. If the revision
is stale, reload progress before saving again. Use `--support-evidence-refs '["EVIDENCE_ID"]'`
on `knowledge` to cite the ID returned by `evidence`. New citations must match
the domain, concept, capability, and cited direction. `knowledge` also accepts
`--expected-revision`, with `0` for a new domain knowledge file.

Use `init-topic --allow-existing-topic --subtopic NEW_ID` with the topic, title,
and purpose arguments to add another subtopic.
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
`get_learning_context` to resume. The server supports standard newline-delimited
stdio and Content-Length framing. [MCP transport specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

Writes update the Instance YAML directly. Add `--auto-commit` to a CLI write
or to the server's startup arguments to commit changed files in a Git worktree.
Each MCP write tool can override that default via `auto_commit`. If a Git commit
fails, the YAML changes remain on disk.

Local validation checks the Instance layout and content against this Core
checkout. Runtime-Control remains authoritative for deployed instances.
