"""Serve local Learning OS tools over MCP stdio."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

if __package__:
    from .local_learning_os import ATTEMPT_ID_PATTERN, GitSaveError, LocalLearningOS, SLUG_PATTERN, schema
else:
    from local_learning_os import ATTEMPT_ID_PATTERN, GitSaveError, LocalLearningOS, SLUG_PATTERN, schema


VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TEXT = {"type": "string", "minLength": 1}
SLUG = {"type": "string", "pattern": SLUG_PATTERN}
BOOL = {"type": "boolean"}
STRINGS = {"type": "array", "items": TEXT}
OBJECT = {"type": "object"}
LEVEL = {"type": "string", "enum": sorted(schema.CONF)}
STATUS = {"type": "string", "enum": sorted(schema.PLANNED)}
REVISION = {"type": "integer", "minimum": 1}


def _object(required=(), *, additional=False, **properties):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": additional}


def _tool(name, description, input_schema):
    return {"name": name, "description": description, "inputSchema": input_schema}


UNIT_MILESTONE = _object(
    ("id", "title"), id=TEXT, title=TEXT, exit_criteria=STRINGS,
    curriculum_refs={"type": "array", "description": "Curriculum links for a Subtopic Plan. Requires subtopic.",
                     "items": _object(("type", "domain", "id"), type={"const": "curriculum_node"},
                                      domain=SLUG, id=TEXT)},
)
MILESTONE = _object(
    ("id", "title"), **UNIT_MILESTONE["properties"],
    completion_basis={"anyOf": [TEXT, OBJECT], "description": "Completion basis for a new Topic Plan."},
)


TOOLS = [
    _tool("inspect_setup", "Check an interrupted Topic or unit setup without writing.",
          _object(("topic",), topic=SLUG, subtopic=SLUG)),
    _tool("validate_instance_local", "Check local files against Core. Does not establish runtime authority.", _object()),
    _tool("list_learning_state", "List topics, subtopics, resume positions, knowledge claims, and recent evidence IDs.",
          _object()),
    _tool("get_learning_context", "Read canonical learning state and recent scoped evidence. Selects a sole "
          "subtopic automatically and exposes the saved primary action in a multi-subtopic overview.",
          _object(("topic",), topic=SLUG, subtopic=SLUG,
                  recent_evidence_limit={"type": "integer", "minimum": 0, "default": 10},
                  include_teaching_guidance={**BOOL, "default": True},
                  include_probe_pointers={**BOOL, "default": False,
                                          "description": "Use when selecting a probe for a referenced Core node."})),
    _tool("read_evidence", "Read one exact Evidence ID across topics in this Instance. An absent ID returns found=false.",
          _object(("evidence_id",), evidence_id=TEXT)),
    _tool("init_topic", "Create a topic and optional starting subtopic. Appending with allow_existing_topic "
          "adds a unit under the existing Topic Plan revision.",
          _object(("topic", "title", "purpose"), topic=SLUG, title=TEXT, purpose=TEXT, subtopic=SLUG,
                  subtopic_title={**TEXT, "description": "Title for the supplied subtopic."},
                  objective=TEXT, domain=SLUG, display_timezone=TEXT,
                  milestones={"type": "array", "items": MILESTONE},
                  auto_commit=BOOL, allow_existing_topic=BOOL) | {
                      "dependentRequired": {"subtopic_title": ["subtopic"]},
                      "if": {"required": ["milestones"],
                             "properties": {"milestones": {"contains": {"required": ["curriculum_refs"]}}}},
                      "then": {"required": ["subtopic"]},
                  }),
    _tool("append_subtopic", "Add a checkpoint target to an existing topic without changing its Goal or Plan.",
          _object(("topic", "subtopic", "subtopic_title", "objective"), topic=SLUG, subtopic=SLUG,
                  subtopic_title=TEXT, objective=TEXT, domain=SLUG,
                  milestones={"type": "array", "items": UNIT_MILESTONE}, auto_commit=BOOL)),
    _tool("revise_goal", "Correct a Topic title or learner-stated purpose at the Goal revision. Keeps the route.",
          _object(("topic", "expected_revision"), topic=SLUG, title=TEXT, purpose=TEXT,
                  expected_revision=REVISION, auto_commit=BOOL) | {"anyOf": [{"required": ["title"]}, {"required": ["purpose"]}]}),
    _tool("set_primary_subtopic", "Choose the main resume unit at the Topic Progress revision. Keeps all checkpoints.",
          _object(("topic", "subtopic", "expected_revision"), topic=SLUG, subtopic=SLUG,
                  expected_revision=REVISION, auto_commit=BOOL)),
    _tool("revise_plan", "Adjust a Topic or unit route at its Plan and Progress revisions. Sequence lists every "
          "non-dropped ID. Supply curriculum_refs by milestone ID only for a unit.",
          _object(("topic", "expected_revision", "expected_progress_revision"), topic=SLUG, subtopic=SLUG,
                  expected_revision=REVISION, expected_progress_revision=REVISION, suggested_sequence=STRINGS,
                  expected_parent_revision={**REVISION, "description": "Rebase on this Goal or parent Plan revision."},
                  add_milestones={"type": "array", "items": MILESTONE}, drop_milestones=STRINGS,
                  curriculum_refs={"type": "object", "additionalProperties": UNIT_MILESTONE["properties"]["curriculum_refs"]},
                  auto_commit=BOOL)),
    _tool("save_checkpoint", "Save resume and progress fields at the revision read from list or context.",
          _object(("topic", "subtopic", "return_point", "expected_revision"), topic=SLUG, subtopic=SLUG,
                  expected_revision={"type": "integer", "minimum": 1},
                  return_point={"anyOf": [TEXT, _object(("focus",), focus=TEXT, kind=TEXT, milestone=TEXT)]},
                  ready_next=STRINGS, current_milestone={"anyOf": [TEXT, STRINGS]},
                  milestone_updates={"type": "object", "additionalProperties": {
                      "anyOf": [STATUS, _object(status=STATUS, additional=True)],
                  }},
                  blockers={"type": "array", "items": {"anyOf": [TEXT, OBJECT]}}, auto_commit=BOOL)),
    _tool("record_evidence", "Append an immutable observation. Supply the target and classification when known, "
          "and record observed assistance. Supply attempt_id to make retries of the same attempt safe; "
          "replaying an existing match returns unchanged=true and git_status='unchanged' without writing again "
          "or retrying Git, even when auto_commit=true. With attempt_id and no concept, omit domain and leave "
          "capability at its default.",
          _object(("topic", "subtopic", "summary"), topic=SLUG, subtopic=SLUG, summary=TEXT, kind=TEXT,
                  direction={"type": "string", "enum": sorted(schema.EDIR), "default": "deferred"},
                  diagnosticity={**LEVEL, "default": "low"}, novelty={**LEVEL, "default": "low"},
                  confidence={**LEVEL, "default": "low"}, domain=SLUG, concept=TEXT,
                  capability=TEXT, objective=TEXT, assistance=TEXT,
                  attempt_id={"type": "string", "pattern": ATTEMPT_ID_PATTERN, "maxLength": 128,
                              "not": {"pattern": r"\.\."},
                              "description": "Optional caller-generated ID for safe retry of this exact attempt "
                                             "(ASCII letters, digits, '.', '_', '-'; starts with a letter or digit; "
                                             "no '..'). Replaying a match does not write or retry Git."},
                  auto_commit=BOOL)),
    _tool("reinterpret_evidence", "Link a new interpretation to an original observation. Reassess Knowledge separately.",
          _object(("evidence_id", "domain", "concept", "capability", "summary", "direction", "diagnosticity", "confidence"),
                  evidence_id=TEXT, domain=SLUG, concept=TEXT, capability=TEXT, summary=TEXT,
                  direction={"type": "string", "enum": sorted(schema.EDIR - {"deferred"})},
                  diagnosticity=LEVEL, confidence=LEVEL, auto_commit=BOOL)),
    _tool("reconcile_knowledge", "Update a capability claim with evidence that targets it and matches the cited direction. An empty reference list clears that side, while omission keeps existing references.",
          _object(("domain", "concept", "capability", "state", "confidence", "basis_summary"),
                  domain=SLUG, concept=TEXT, capability=TEXT,
                  state={"type": "string", "enum": sorted(schema.CAP)}, confidence=LEVEL, basis_summary=TEXT,
                  expected_revision={"type": "integer", "minimum": 0, "description": "Required for edits. Omit or use 0 for create-only."},
                  support_evidence_refs=STRINGS, challenge_evidence_refs=STRINGS, auto_commit=BOOL)),
    _tool("remove_knowledge_claim", "Remove one scoped claim at the current domain revision after deciding its "
          "basis was withdrawn. The original observations are preserved.",
          _object(("domain", "concept", "capability", "expected_revision"), domain=SLUG, concept=TEXT,
                  capability=TEXT, expected_revision={"type": "integer", "minimum": 1}, auto_commit=BOOL)),
]
TOOL_PROPERTIES = {tool["name"]: tool["inputSchema"]["properties"] for tool in TOOLS}


def _call(engine, params, auto_commit):
    try:
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOL_PROPERTIES:
            raise ValueError(f"Unknown tool: {name!r}")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise ValueError("Tool arguments must be an object")
        properties = TOOL_PROPERTIES[name]
        for key, value in arguments.items():
            if (name in {"init_topic", "append_subtopic"} or key == "attempt_id") and key in properties and value is None:
                raise ValueError(f"{key} must be a {properties[key]['type']}")
            if properties.get(key, {}).get("type") == "boolean" and type(value) is not bool:
                raise ValueError(f"{key} must be a boolean")
        if "auto_commit" in properties:
            arguments = {"auto_commit": auto_commit, **arguments}
        result = getattr(engine, name)(**arguments)
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, allow_nan=False)}]}
    except GitSaveError as exc:
        return {"content": [{"type": "text", "text": json.dumps(exc.receipt)}], "isError": True}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _respond(request, engine, auto_commit):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid Request")
    method = request.get("method")
    if not isinstance(method, str):
        return _error(None, -32600, "Invalid Request")
    if "id" not in request:
        return None  # Includes notifications/initialized.
    request_id = request["id"]
    if type(request_id) not in (str, int):
        return _error(None, -32600, "Invalid Request ID")
    params = request.get("params", {})
    if not isinstance(params, dict):
        return _error(request_id, -32602, "Invalid params")
    if method == "initialize":
        requested = params.get("protocolVersion")
        result = {"protocolVersion": requested if requested in VERSIONS else VERSIONS[0],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "learning-os-local", "version": "0.1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        result = _call(engine, params, auto_commit)
    else:
        return _error(request_id, -32601, "Method not found")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _read_payload(source, line, framed):
    if not framed:
        return line
    lengths = []
    while line.strip():
        name, _, value = line.partition(b":")
        if name.lower() == b"content-length":
            lengths.append(value.strip())
        line = source.readline()
    if len(lengths) != 1 or not lengths[0].isdigit():
        raise ValueError("Invalid Content-Length")
    size = int(lengths[0])
    payload = source.read(size)
    if len(payload) != size:
        raise ValueError("Incomplete Content-Length payload")
    return payload


def serve(engine, source, sink, *, auto_commit=False):
    for line in iter(source.readline, b""):
        if not line.strip():
            continue
        framed = line.lower().startswith((b"content-length:", b"content-type:"))
        try:
            request = json.loads(_read_payload(source, line, framed).decode("utf-8"))
        except (ValueError, OverflowError, RecursionError):
            response = _error(None, -32700, "Parse error")
        else:
            response = _respond(request, engine, auto_commit)
        if response is None:
            continue
        payload = json.dumps(response, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        if framed:
            sink.write(f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload)
        else:
            sink.write(payload + b"\n")
        sink.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", type=Path, default=os.environ.get("LEARNING_OS_INSTANCE_DIR") or None)
    parser.add_argument("--auto-commit", action="store_true", help="Commit write tools' changed files in Git")
    args = parser.parse_args(argv)
    if args.instance is None:
        parser.error("provide --instance or set LEARNING_OS_INSTANCE_DIR")
    serve(LocalLearningOS(args.instance), sys.stdin.buffer, sys.stdout.buffer, auto_commit=args.auto_commit)


if __name__ == "__main__":
    main()
