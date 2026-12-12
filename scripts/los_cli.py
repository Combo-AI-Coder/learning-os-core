"""Read and update a local Learning OS Instance."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

import yaml

if __package__:
    from .local_learning_os import LocalLearningOS, schema
else:
    from local_learning_os import LocalLearningOS, schema


def _parser():
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--instance", type=Path, help="Instance directory (or LEARNING_OS_INSTANCE_DIR)")
    common.add_argument("--json", action="store_true", help="Print JSON instead of YAML")
    common.add_argument("--auto-commit", action="store_true", help="Commit changed files in Git")
    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, method, help_text, *positionals):
        subparser = commands.add_parser(name, help=help_text, parents=[common],
                                        argument_default=argparse.SUPPRESS)
        for positional in positionals:
            subparser.add_argument(positional)
        subparser.set_defaults(method=method)
        return subparser

    command("list", "list_learning_state", "Summarize learning state")
    context = command("context", "get_learning_context", "Read learning context", "topic")
    context.add_argument("subtopic", nargs="?", default=None)
    context.add_argument("--recent-evidence-limit", type=int)
    context.add_argument("--no-teaching-guidance", dest="include_teaching_guidance", action="store_false")
    context.add_argument("--include-probe-pointers", action="store_true",
                         help="Find optional anchors for referenced Core nodes when selecting a probe")
    command("read-evidence", "read_evidence", "Read one exact Evidence ID across topics", "evidence_id")

    init = command("init-topic", "init_topic", "Initialize a topic or add a subtopic", "topic", "title", "purpose")
    for option in ("subtopic", "subtopic-title", "objective", "display-timezone"):
        init.add_argument(f"--{option}")
    init.add_argument("--allow-existing-topic", action="store_true")
    append = command("append-subtopic", "append_subtopic", "Add a unit to an existing topic",
                     "topic", "subtopic", "subtopic_title", "objective")
    for writer in (init, append):
        writer.add_argument("--domain")
        writer.add_argument("--milestones", type=json.loads, metavar="JSON")

    checkpoint = command("checkpoint", "save_checkpoint", "Save resume and progress fields", "topic", "subtopic")
    checkpoint.add_argument("--expected-revision", type=int, required=True, help="Current subtopic progress revision")
    point = checkpoint.add_mutually_exclusive_group(required=True)
    point.add_argument("--return-point", metavar="FOCUS")
    point.add_argument("--return-point-json", dest="return_point", type=json.loads, metavar="JSON")
    checkpoint.add_argument("--current-milestone", action="append", metavar="ID")
    checkpoint.add_argument("--ready-next", action="append", metavar="TEXT")
    checkpoint.add_argument("--milestone-updates", type=json.loads, metavar="JSON")
    checkpoint.add_argument("--blockers", type=json.loads, metavar="JSON")

    evidence = command("evidence", "record_evidence", "Append an observation", "topic", "subtopic", "summary")
    for option in ("kind", "domain", "concept", "capability", "objective", "assistance"):
        evidence.add_argument(f"--{option}")
    evidence.add_argument("--direction", choices=sorted(schema.EDIR))
    for option in ("diagnosticity", "novelty", "confidence"):
        evidence.add_argument(f"--{option}", choices=sorted(schema.CONF))

    knowledge = command("knowledge", "reconcile_knowledge", "Reconcile a capability claim",
                        "domain", "concept", "capability")
    knowledge.add_argument("--state", choices=sorted(schema.CAP), required=True)
    knowledge.add_argument("--confidence", choices=sorted(schema.CONF), required=True)
    knowledge.add_argument("--basis-summary", required=True)
    knowledge.add_argument("--expected-revision", type=int, help="Current domain knowledge revision (0 for a new file)")
    for side in ("support", "challenge"):
        knowledge.add_argument(f"--{side}-evidence-refs", type=json.loads, metavar="JSON")
    removal = command("remove-knowledge-claim", "remove_knowledge_claim",
                      "Remove one capability claim whose basis was withdrawn", "domain", "concept", "capability")
    removal.add_argument("--expected-revision", type=int, required=True, help="Current domain knowledge revision")
    command("validate", "validate_instance_local", "Validate against the local Core")
    return parser


def main(argv=None):
    parser = _parser()
    options = vars(parser.parse_args(argv))
    instance = options.pop("instance", os.environ.get("LEARNING_OS_INSTANCE_DIR"))
    if not instance:
        parser.error("provide --instance or set LEARNING_OS_INSTANCE_DIR")
    output_json = options.pop("json", False)
    auto_commit = options.pop("auto_commit", False)
    command = options.pop("command")
    method = options.pop("method")
    if command in {"init-topic", "append-subtopic", "checkpoint", "evidence", "knowledge", "remove-knowledge-claim"}:
        options["auto_commit"] = auto_commit
    try:
        result = getattr(LocalLearningOS(Path(instance)), method)(**options)
        output = (json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) if output_json
                  else yaml.safe_dump(result, sort_keys=False, allow_unicode=True).rstrip())
        print(output)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, yaml.YAMLError) as exc:
        print(f"Learning OS: {exc}", file=sys.stderr)
        return 1
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    raise SystemExit(main())
