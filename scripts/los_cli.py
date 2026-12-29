"""Read and update a local Learning OS Instance."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

import yaml

if __package__:
    from .local_learning_os import GitSaveError, LocalLearningOS, schema
else:
    from local_learning_os import GitSaveError, LocalLearningOS, schema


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
    inspect = command("inspect-setup", "inspect_setup", "Check for missing or inconsistent setup files", "topic")
    inspect.add_argument("subtopic", nargs="?", default=None)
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

    goal = command("revise-goal", "revise_goal", "Correct an existing Topic Goal", "topic")
    goal.add_argument("--title")
    goal.add_argument("--purpose")
    goal.add_argument("--expected-revision", type=int, required=True, help="Current Goal revision")
    primary = command("set-primary-subtopic", "set_primary_subtopic", "Choose the default unit", "topic", "subtopic")
    primary.add_argument("--expected-revision", type=int, required=True, help="Current Topic Progress revision")
    plan = command("revise-plan", "revise_plan", "Adjust milestones or repair curriculum links", "topic")
    plan.add_argument("--subtopic", help="Edit this unit instead of the Topic Plan")
    plan.add_argument("--expected-revision", type=int, required=True, help="Current Plan revision")
    plan.add_argument("--expected-parent-revision", type=int, help="Rebase on this Goal or parent Plan revision")
    plan.add_argument("--expected-progress-revision", type=int, required=True, help="Matching Progress revision")
    for option in ("suggested-sequence", "add-milestones", "drop-milestones", "curriculum-refs"):
        plan.add_argument(f"--{option}", type=json.loads, metavar="JSON")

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
    for option in ("kind", "domain", "concept", "capability", "objective", "assistance", "attempt-id"):
        evidence.add_argument(f"--{option}")
    evidence.add_argument("--direction", choices=sorted(schema.EDIR))
    for option in ("diagnosticity", "novelty", "confidence"):
        evidence.add_argument(f"--{option}", choices=sorted(schema.CONF))

    review = command("reinterpret-evidence", "reinterpret_evidence", "Reassess one original observation",
                     "evidence_id", "domain", "concept", "capability", "summary")
    review.add_argument("--direction", choices=sorted(schema.EDIR - {"deferred"}), required=True)
    for option in ("diagnosticity", "confidence"):
        review.add_argument(f"--{option}", choices=sorted(schema.CONF), required=True)

    knowledge = command("knowledge", "reconcile_knowledge", "Reconcile a capability claim",
                        "domain", "concept", "capability")
    knowledge.add_argument("--state", choices=sorted(schema.CAP), required=True)
    knowledge.add_argument("--confidence", choices=sorted(schema.CONF), required=True)
    knowledge.add_argument("--basis-summary", required=True)
    knowledge.add_argument("--expected-revision", type=int, help="Required for existing knowledge. Use 0 or omit for create-only.")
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
    if command not in {"list", "context", "read-evidence", "validate", "inspect-setup"}:
        options["auto_commit"] = auto_commit
    try:
        result = getattr(LocalLearningOS(Path(instance)), method)(**options)
        output = (json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2) if output_json
                  else yaml.safe_dump(result, sort_keys=False, allow_unicode=True).rstrip())
        print(output)
    except GitSaveError as exc:
        print(json.dumps(exc.receipt) if output_json else f"Learning OS: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, yaml.YAMLError) as exc:
        print(f"Learning OS: {exc}", file=sys.stderr)
        return 1
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    raise SystemExit(main())
