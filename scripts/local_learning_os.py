"""Local, Git-optional learning state using the canonical Instance layout."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import tempfile
from uuid import uuid4

import yaml

if __package__:
    from . import validate_learning_os as schema
else:
    import validate_learning_os as schema


SLUG_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
_DEFAULT_MILESTONES = object()
TEACHING_GUIDANCE = (
    "Orient the learner in the system, explain why this step matters, and connect it to established knowledge.",
    "Introduce missing dependencies, describe a minimal black-box interface, or defer the step.",
    "Connect each substantive concept's role, mechanism, consequence, and neighboring concepts.",
    "Continue on supported claims and observe provisional claims naturally. Diagnose conflicted claims and repair unsupported ones.",
    "Probe only if the answer could change the next action and is worth the cost. Start with existing evidence and use a minimal task that distinguishes the competing interpretations.",
    "Adapt to learner feedback at the affected step. Reassess the underlying evidence before changing persistent knowledge.",
    "Return control after a sufficient conceptual unit.",
)


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonblank string")
    return value


def _slug(value, label):
    if (not isinstance(value, str) or not re.fullmatch(SLUG_PATTERN, value)
            or PureWindowsPath(value).is_reserved()):
        raise ValueError(f"Invalid {label} slug: {value!r}")
    return value


def _strings(value, label):
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list of strings")
    return [_text(item, label) for item in value]


def _enum(value, label, choices):
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"{label} must be one of {', '.join(sorted(choices))}")


def _document(kind, now, **fields):
    if kind in schema.INSTANCE_REVISIONED_TYPES:
        fields = {"revision": 1, **fields}
    version = schema.INSTANCE_SCHEMA if kind == "instance_config" else "0.3"
    return dict(schema_version=version, document_type=kind, updated_at=now.isoformat(), **fields)


def _advance(document, now):
    return dict(document, revision=document["revision"] + 1, updated_at=now.isoformat())


def _read_yaml(path):
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in {path.name}: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"Expected a YAML mapping in {path.name}")
    return document


def _json_data(value):
    # YAML timestamps and mapping keys can be native Python values.
    if isinstance(value, dict):
        return {str(key): _json_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_data(item) for item in value]
    if isinstance(value, date):
        return value.isoformat()
    return value


def _evidence_order(document):
    try:
        time = datetime.fromisoformat(str(document.get("observed_at")))
        time = time.replace(tzinfo=time.tzinfo or UTC).astimezone(UTC)
    except (ValueError, OverflowError):
        time = datetime.min.replace(tzinfo=UTC)
    return time, document["id"]


def _targets_capability(evidence, domain, concept, capability):
    targets = evidence.get("targets")
    return isinstance(targets, list) and any(
        isinstance(target, dict) and target.get("type") == "capability"
        and target.get("domain") == domain and target.get("concept") == concept
        and target.get("capability") == capability for target in targets
    )


def _support_trace(refs, evidence_by_id, domain, concept, capability):
    support = refs.get("support") or []
    if any(ref not in evidence_by_id for ref in [*support, *(refs.get("challenge") or [])]):
        return "missing_reference"
    if not support:
        return "uncited"
    for ref in support:
        evidence = evidence_by_id[ref]
        interpretation = evidence.get("interpretation")
        if (isinstance(interpretation, dict) and interpretation.get("direction") == "support"
                and all(interpretation.get(field) in ("medium", "high") for field in ("diagnosticity", "confidence"))
                and _targets_capability(evidence, domain, concept, capability)):
            return "classified_support"
    return "weak_or_unclassified"


def _start_result(topic, subtopic, milestones):
    if subtopic is None:
        return dict(
            message="Goal recorded. There is no checkpoint target yet.",
            checkpoint_target=None,
            next_action=(f"When you have a starting activity, use append-subtopic {topic} NEW_ID "
                         '"UNIT TITLE" "OBJECTIVE" (MCP: append_subtopic with topic, subtopic, '
                         "subtopic_title and objective)."),
        )
    action = ("Choose one small task that serves the recorded goal, or ask your tutor to propose one. "
              "Try it, then save a checkpoint with the next step.")
    if milestones and milestones[0]["exit_criteria"]:
        action = ("Use the supplied first milestone and its exit criteria to choose a short activity. "
                  "Try it, then save a checkpoint with the next step.")
    return dict(
        message="Starting subtopic ready. The first checkpoint is still to be saved.",
        checkpoint_target=dict(topic=topic, subtopic=subtopic),
        next_action=action,
    )


def _completion_basis(value):
    if not isinstance(value, dict):
        return _text(value, "completion_basis (text or object)")
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("completion_basis must be a JSON object or nonblank text") from exc
    return value


def _curriculum_refs(value):
    if not isinstance(value, list):
        raise ValueError("curriculum_refs must be a list of curriculum_node references")
    for index, ref in enumerate(value):
        label = f"curriculum_refs[{index}]"
        if not isinstance(ref, dict) or ref.keys() != {"type", "domain", "id"}:
            raise ValueError(f"{label} must contain exactly type, domain and id")
        _enum(ref["type"], f"{label}.type", {"curriculum_node"})
        _slug(ref["domain"], f"{label}.domain")
        _text(ref["id"], f"{label}.id")
    return value


def _planned_milestones(value, *, new_topic, subtopic, objective):
    if not isinstance(value, list):
        raise ValueError("milestones must be a list of mappings")
    seen = set()
    topic_milestones = []
    unit_milestones = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Each milestone must be a mapping")
        key = _text(item.get("id"), "milestone id")
        if key in seen:
            raise ValueError(f"Duplicate milestone: {key}")
        seen.add(key)
        unknown = item.keys() - {"id", "title", "exit_criteria", "completion_basis", "curriculum_refs"}
        if unknown:
            raise ValueError(f"Unsupported milestone field(s): {', '.join(sorted(unknown))}")
        common = {
            "id": key,
            "title": _text(item.get("title"), "milestone title"),
            "exit_criteria": _strings(item.get("exit_criteria", []), "exit_criteria"),
        }
        if "completion_basis" in item and not new_topic:
            raise ValueError("completion_basis belongs to the Topic Plan and cannot be supplied on append")
        if "curriculum_refs" in item and subtopic is None:
            raise ValueError("curriculum_refs requires a subtopic")
        if new_topic:
            milestone = dict(common, objective=objective, suggested_subtopic=subtopic)
            if "completion_basis" in item:
                milestone["completion_basis"] = _completion_basis(item["completion_basis"])
            topic_milestones.append(milestone)
        if subtopic is not None:
            unit_milestones.append(dict(common, curriculum_refs=_curriculum_refs(item.get("curriculum_refs", []))))
    return topic_milestones, unit_milestones


def _probe_pointers(core_root, directory, filename):
    if not isinstance(filename, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+\.md", filename):
        return {}
    relative = directory / filename
    path = core_root / relative
    if path.resolve() != path or not path.is_file():
        return {}
    pointers = {}
    for section in re.split(r"(?m)^## ", path.read_text(encoding="utf-8"))[1:]:
        heading = section.partition("\n")[0].rstrip()
        target = re.search(r"(?m)^- Target node: `([^`]+)`$", section)
        capability = re.search(r"(?m)^- Target capability: `([^`]+)`$", section)
        if target and capability and re.fullmatch(r"[a-z0-9._-]+", heading):
            pointers.setdefault(target[1], []).append(dict(
                path=relative.as_posix(), anchor=heading, target_capability=capability[1],
            ))
    return pointers


def _atomic_write(path, text, *, create):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False,
    ) as file:
        temporary = Path(file.name)
        try:
            file.write(text)
            file.close()
            if create:
                # Publish a complete file while requiring the destination to be absent.
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
        finally:
            file.close()
            temporary.unlink(missing_ok=True)


class LocalLearningOS:
    def __init__(self, instance_root: Path, *, core_root: Path | None = None):
        self.instance_root = Path(instance_root).resolve()
        self.core_root = Path(core_root).resolve() if core_root is not None else Path(__file__).resolve().parents[1]

    def _path(self, relative):
        path = self.instance_root / relative
        if not path.is_relative_to(self.instance_root) or path == self.instance_root:
            raise ValueError(f"Path escapes Instance: {relative}")
        for part in path.relative_to(self.instance_root).parts:
            if part == ".." or PureWindowsPath(part).is_reserved():
                raise ValueError(f"Invalid Instance path: {relative}")
        resolved = path.resolve()
        if resolved != path or not resolved.is_relative_to(self.instance_root):
            raise ValueError(f"Redirected Instance path: {relative}")
        return path

    def _read(self, relative, *, optional=False):
        try:
            document = _read_yaml(self._path(relative))
        except FileNotFoundError:
            if optional:
                return None
            raise ValueError(f"Missing Instance document: {relative}") from None
        expected, = schema.instance_expected_types(relative)
        if document.get("document_type") != expected:
            raise ValueError(f"Expected {expected} at {relative}")
        mismatches = schema.instance_path_identity_mismatches(relative, document, expected)
        if mismatches:
            raise ValueError(f"{relative}: {mismatches[0]}")
        return document

    def _entries(self, relative):
        path = self._path(relative)
        return sorted(path.iterdir()) if path.exists() else []

    def _subtopics(self, base):
        return [entry.name for entry in self._entries(f"{base}/subtopics")
                if entry.is_dir() and self._path(
                    f"{base}/subtopics/{_slug(entry.name, 'subtopic')}/definition.yaml"
                ).is_file()]

    def _evidence(self):
        return sorted(
            (self._read(f"evidence/{entry.name}") for entry in self._entries("evidence")
             if entry.suffix == ".yaml"),
            key=_evidence_order, reverse=True,
        )

    def _read_evidence(self, evidence_id):
        _text(evidence_id, "evidence_id")
        if evidence_id in {".", ".."} or any(char in evidence_id for char in "/\\:\x00"):
            raise ValueError(f"Unknown evidence ID: {evidence_id}")
        return self._read(f"evidence/{evidence_id}.yaml", optional=True)

    def read_evidence(self, evidence_id):
        """Read one exact Evidence ID from this Instance, across Topics."""
        record = self._read_evidence(evidence_id)
        return _json_data(dict(evidence_id=evidence_id, found=record is not None, evidence=record))

    @contextmanager
    def _write_lock(self):
        # Serialize local writers without adding a file to the learner's worktree.
        key = sha256(os.fsencode(os.path.normcase(self.instance_root))).hexdigest()
        with (Path(tempfile.gettempdir()) / f"learning-os-{key}.lock").open("ab") as lock:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _save(self, documents, *, replace=None):
        prepared = []
        if replace is not None and documents[replace]["document_type"] in schema.INSTANCE_STATE_TYPES:
            supported = schema.supported_instance_state_schemas(_read_yaml(self.core_root / "config/core.yaml"))
            version = documents[replace].get("schema_version")
            if not isinstance(version, str) or version not in supported:
                raise ValueError(f"{replace}: state schema_version {version!r} is unsupported "
                                 f"by this Core (supported: {', '.join(sorted(supported))})")
        for relative, document in documents.items():
            path = self._path(relative)
            issues = schema.validate_instance_document_trust_boundary(
                relative, document, document["document_type"],
            )
            if issues:
                raise ValueError(issues[0].render())
            create = relative != replace
            if create and path.exists():
                raise FileExistsError(f"Instance document already exists: {relative}")
            try:
                content = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
            except yaml.YAMLError as exc:
                raise ValueError(f"Cannot serialize {relative}: {exc}") from exc
            prepared.append((path, content, create))

        created = []
        try:
            for path, content, create in prepared:
                _atomic_write(path, content, create=create)
                if create:
                    created.append(path)
        except OSError:
            for path in reversed(created):
                path.unlink(missing_ok=True)
            raise

    def _result(self, documents, commit_message, auto_commit, **fields):
        changed = list(documents)
        result = dict(changed_paths=changed, **fields)
        if not auto_commit:
            return result

        def git(*args, check=True):
            return subprocess.run(
                ["git", "--literal-pathspecs", *args], cwd=self.instance_root,
                capture_output=True, encoding="utf-8", errors="replace", check=check,
            )

        try:
            if git("rev-parse", "--is-inside-work-tree", check=False).stdout.strip() == "true":
                git("add", "--", *changed)
                git("commit", "--only", "-m", commit_message, "--", *changed)
                result["commit_sha"] = git("rev-parse", "HEAD").stdout.strip()
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
            raise ValueError(f"Saved {', '.join(changed)}; Git auto-commit failed: {detail}") from exc
        return result

    @staticmethod
    def _topic_path(topic):
        return f"topics/{_slug(topic, 'topic')}"

    def _subtopic_path(self, topic, subtopic):
        return f"{self._topic_path(topic)}/subtopics/{_slug(subtopic, 'subtopic')}"

    def list_learning_state(self):
        """Summarize topics, resume pointers, knowledge and evidence."""
        topics = []
        for entry in self._entries("topics"):
            if not entry.is_dir():
                continue
            base = self._topic_path(entry.name)
            goal = self._read(f"{base}/goal.yaml", optional=True)
            if goal is None:
                continue
            progress = self._read(f"{base}/progress.yaml")
            subtopics = []
            for subtopic in self._subtopics(base):
                unit = self._subtopic_path(entry.name, subtopic)
                definition = self._read(f"{unit}/definition.yaml")["subtopic"]
                state = self._read(f"{unit}/progress.yaml")
                point = (state.get("resume") or {}).get("return_point")
                subtopics.append(dict(
                    subtopic=subtopic, title=definition.get("title"), lifecycle=definition.get("lifecycle"),
                    progress_revision=state["revision"],
                    current_milestone=(state.get("current") or {}).get("milestone", []),
                    return_point=point, focus=point.get("focus") if isinstance(point, dict) else point,
                ))
            identity = goal["topic"]
            topics.append(dict(
                topic=entry.name, title=identity.get("title") if isinstance(identity, dict) else entry.name,
                lifecycle=progress["lifecycle"], milestones=progress["milestones"],
                primary_subtopic=(progress.get("resume") or {}).get("primary_subtopic"), subtopics=subtopics,
            ))

        evidence = self._evidence()
        evidence_by_id = {record["id"]: record for record in evidence}
        knowledge = []
        for entry in self._entries("learner/knowledge"):
            if entry.suffix != ".yaml":
                continue
            domain = _slug(entry.stem, "domain")
            document = self._read(f"learner/knowledge/{domain}.yaml")
            for concept, record in document["concepts"].items():
                for capability, claim in ((record or {}).get("capabilities") or {}).items():
                    state, confidence = claim["state"], claim["confidence"]
                    refs = claim.get("evidence_refs") or {}
                    trace = _support_trace(refs, evidence_by_id, domain, concept, capability)
                    knowledge.append(dict(
                        domain=domain, concept=concept, capability=capability, state=state, confidence=confidence,
                        support_trace=trace,
                        needs_attention=(state != "supported" or confidence == "low"
                                         or bool(refs.get("challenge")) or trace != "classified_support"),
                    ))
        return _json_data(dict(
            initialized=self._read("config/instance.yaml", optional=True) is not None,
            topics=topics, knowledge=knowledge,
            evidence={"total_count": len(evidence), "latest_ids": [item["id"] for item in evidence[:10]]},
        ))

    @staticmethod
    def _domains(goal, plans, definitions):
        identity = goal["topic"]
        domains = [identity.get("domain")] if isinstance(identity, dict) else []
        for document in plans:
            plan = document["plan"]
            domains.extend(item.get("domain") for item in ((plan.get("based_on") or {}).get("curricula") or []))
            for milestone in plan.get("milestones") or []:
                domains.extend(ref.get("domain") for ref in milestone.get("curriculum_refs") or []
                               if isinstance(ref, dict))
        for definition in definitions:
            domains.extend(definition["subtopic"].get("source_domains") or [])
        return sorted({_slug(domain, "domain") for domain in domains if domain is not None})

    def _curriculum_assets(self, plans, *, include_probe_pointers):
        references = {}
        for document in plans:
            for milestone in document["plan"].get("milestones") or []:
                for ref in milestone.get("curriculum_refs") or []:
                    if isinstance(ref, dict) and ref.get("type") == "curriculum_node":
                        domain, node = ref.get("domain"), ref.get("id")
                        if isinstance(domain, str) and isinstance(node, str):
                            references.setdefault(_slug(domain, "domain"), {})[node] = None
        if not references:
            return []
        config = _read_yaml(self.core_root / "config/core.yaml")["domains"]
        assets = []
        for domain, node_ids in references.items():
            if domain not in config.get("reusable_bases", []):
                continue
            directory = Path("domains") / domain
            relative = directory / "curriculum.yaml"
            curriculum_path = self.core_root / relative
            if curriculum_path.resolve() != curriculum_path or not curriculum_path.is_file():
                continue
            curriculum = _read_yaml(curriculum_path)
            if curriculum.get("document_type") != "curriculum" or curriculum["domain"]["id"] != domain:
                continue
            nodes = curriculum.get("nodes") or {}
            aliases = curriculum.get("aliases") or {}
            resolved = []
            for ref_id in node_ids:
                node_id = ref_id
                if node_id not in nodes:
                    node_id = aliases.get(ref_id)
                    if isinstance(node_id, dict):
                        node_id = node_id.get("to") or node_id.get("target") or node_id.get("id")
                if isinstance(node_id, str) and node_id in nodes:
                    resolved.append(dict(domain=domain, reference_id=ref_id, node_id=node_id,
                                         title=nodes[node_id]["title"], curriculum_path=relative.as_posix()))
            if include_probe_pointers and resolved:
                probes = _probe_pointers(self.core_root, directory, config.get("optional_probe_file"))
                for asset in resolved:
                    asset["probe_pointers"] = probes.get(asset["node_id"], [])
            assets.extend(resolved)
        return assets

    def get_learning_context(self, topic, subtopic=None, *, recent_evidence_limit=10,
                             include_teaching_guidance=True, include_probe_pointers=False):
        """Load canonical learning documents and recent scope-matched evidence."""
        if type(recent_evidence_limit) is not int or recent_evidence_limit < 0:
            raise ValueError("recent_evidence_limit must be a nonnegative integer")
        base = self._topic_path(topic)
        if subtopic is not None:
            _slug(subtopic, "subtopic")
        goal = self._read(f"{base}/goal.yaml")
        plan = self._read(f"{base}/plan.yaml")
        result = dict(topic=topic, goal=goal, topic_plan=plan, topic_progress=self._read(f"{base}/progress.yaml"))
        plans = [plan]
        units = self._subtopics(base) if subtopic is None else [subtopic]
        if subtopic is None and units:
            suggestions = {unit: [] for unit in units}
            for milestone in plan["plan"].get("milestones") or []:
                suggestion = milestone.get("suggested_subtopic")
                if isinstance(suggestion, str) and suggestion in suggestions and isinstance(milestone.get("id"), str):
                    suggestions[suggestion].append(milestone["id"])
            result["suggested_by_topic_milestones"] = suggestions
        if subtopic is None and len(units) == 1:
            subtopic = units[0]
        definitions = [self._read(f"{self._subtopic_path(topic, unit)}/definition.yaml") for unit in units]
        result["subtopic"] = subtopic
        if subtopic is not None:
            unit = self._subtopic_path(topic, subtopic)
            subtopic_plan = self._read(f"{unit}/plan.yaml")
            plans.append(subtopic_plan)
            result.update(subtopic_definition=definitions[0], subtopic_plan=subtopic_plan,
                          subtopic_progress=self._read(f"{unit}/progress.yaml"))
        else:
            primary = (result["topic_progress"].get("resume") or {}).get("primary_subtopic")
            if primary in units:
                progress = self._read(f"{self._subtopic_path(topic, primary)}/progress.yaml")
                resume = progress.get("resume") or {}
                if resume.get("return_point"):
                    result["primary_resume"] = dict(
                        subtopic=primary, progress_revision=progress["revision"],
                        return_point=resume.get("return_point"), ready_next=resume.get("ready_next") or [],
                    )
        assets = self._curriculum_assets(plans, include_probe_pointers=include_probe_pointers)
        if assets:
            result["curriculum_assets"] = assets
        result["knowledge"] = {
            domain: doc for domain in self._domains(goal, plans, definitions)
            if (doc := self._read(f"learner/knowledge/{domain}.yaml", optional=True)) is not None
        }
        evidence = []
        if recent_evidence_limit:
            for record in self._evidence():
                scope = record.get("context") or {}
                if scope.get("topic") == topic and (subtopic is None or scope.get("subtopic") in (None, subtopic)):
                    evidence.append(record)
                    if len(evidence) == recent_evidence_limit:
                        break
        result["recent_evidence"] = evidence
        if include_teaching_guidance:
            result["teaching_guidance"] = list(TEACHING_GUIDANCE)
        return _json_data(result)

    def init_topic(self, topic, title, purpose, *, subtopic=None, subtopic_title=None,
                   objective=None, milestones=_DEFAULT_MILESTONES, domain=None, display_timezone="UTC",
                   auto_commit=False, allow_existing_topic=False):
        """Initialize a topic, or append a subtopic with explicit opt-in."""
        title, purpose = _text(title, "title"), _text(purpose, "purpose")
        if subtopic_title is not None and subtopic is None:
            raise ValueError("subtopic_title requires a subtopic")
        return self._create_plans(
            topic, subtopic, title if subtopic_title is None else subtopic_title,
            purpose if objective is None else objective, milestones=milestones, domain=domain, auto_commit=auto_commit,
            new_goal=(title, purpose), display_timezone=display_timezone, allow_existing_topic=allow_existing_topic,
        )

    def append_subtopic(self, topic, subtopic, subtopic_title, objective, *,
                        milestones=_DEFAULT_MILESTONES, domain=None, auto_commit=False):
        """Add a checkpoint target under an existing Topic Plan."""
        if subtopic is None:
            raise ValueError("A new subtopic ID is required")
        return self._create_plans(topic, subtopic, subtopic_title, objective, milestones=milestones,
                                  domain=domain, auto_commit=auto_commit, allow_existing_topic=True)

    def _create_plans(self, topic, subtopic, subtopic_title, objective, *, milestones, domain, auto_commit,
                      allow_existing_topic, new_goal=None, display_timezone="UTC"):
        base = self._topic_path(topic)
        unit = None if subtopic is None else self._subtopic_path(topic, subtopic)
        unit_title = _text(subtopic_title, "subtopic_title")
        objective = _text(objective, "objective")
        if domain is not None:
            _slug(domain, "domain")
        timezone = _text(display_timezone, "display_timezone")
        if milestones is _DEFAULT_MILESTONES:
            milestones = [{"id": "start", "title": unit_title}]

        with self._write_lock():
            now = datetime.now(UTC)
            documents = {}
            existing = self._read(f"{base}/goal.yaml", optional=new_goal is not None)
            if existing is not None and not (allow_existing_topic and unit):
                raise ValueError(f"Topic already exists: {topic}")
            if unit and self._path(f"{unit}/definition.yaml").exists():
                raise ValueError(f"Subtopic already exists: {subtopic}")
            topic_milestones, unit_milestones = _planned_milestones(
                milestones, new_topic=existing is None, subtopic=subtopic, objective=objective,
            )
            sequence = [item["id"] for item in unit_milestones or topic_milestones]
            statuses = {key: {"status": "planned"} for key in sequence}
            if self._read("config/instance.yaml", optional=True) is None:
                core = _read_yaml(self.core_root / "config/core.yaml")
                documents["config/instance.yaml"] = _document(
                    "instance_config", now, product={"id": core["product"]["id"]},
                    instance={"display_timezone": timezone},
                )
            topic_plan_revision = 1
            replace = None
            if existing is None:
                documents[f"{base}/plan.yaml"] = _document("topic_plan", now, topic=topic, plan=dict(
                    status="provisional", intake={"status": "sufficient", "gaps": []},
                    based_on={"goal_revision": 1, "curricula": []},
                    milestones=topic_milestones,
                    suggested_sequence=sequence, replanning_triggers=[],
                ))
                documents[f"{base}/progress.yaml"] = _document(
                    "topic_progress", now, topic=topic, plan_revision=1, lifecycle="active",
                    milestones=statuses, active_subtopics=[subtopic] if unit else [],
                    blockers=[], watch=[], resume={"primary_subtopic": subtopic},
                )
            else:
                topic_plan_revision = self._read(f"{base}/plan.yaml")["revision"]
            if unit:
                documents[f"{unit}/plan.yaml"] = _document("subtopic_plan", now, topic=topic, subtopic=subtopic,
                    plan=dict(status="provisional", based_on={"topic_plan_revision": topic_plan_revision, "curricula": []},
                              objective=objective, milestones=unit_milestones,
                              suggested_sequence=sequence),
                )
                documents[f"{unit}/progress.yaml"] = _document(
                    "subtopic_progress", now, topic=topic, subtopic=subtopic,
                    plan_revision=1, milestones=statuses, current={"milestone": sequence[:1]}, blockers=[],
                    resume={"return_point": None, "ready_next": []}, watch=[], avoid_retesting=[],
                )
                documents[f"{unit}/definition.yaml"] = _document("subtopic_definition", now, subtopic=dict(
                    id=subtopic, topic=topic, title=unit_title, kind="standard", lifecycle="active",
                    source_domains=[domain] if domain else [], replaced_by=[],
                ))
            if existing is None:
                title, purpose = new_goal
                identity = dict(id=topic, title=title)
                if domain:
                    identity["domain"] = domain
                documents[f"{base}/goal.yaml"] = _document(
                    "topic_goal", now, topic=identity,
                    goal={"purpose": {"value": purpose, "authority": "user_authoritative"}},
                )
            else:
                replace = f"{base}/progress.yaml"
                progress = _advance(self._read(replace), now)
                progress["active_subtopics"] = list(dict.fromkeys([*(progress.get("active_subtopics") or []), subtopic]))
                progress["resume"] = resume = progress.get("resume") or {}
                if not resume.get("primary_subtopic"):
                    resume["primary_subtopic"] = subtopic
                documents[replace] = progress
            self._save(documents, replace=replace)
            start = _start_result(topic, subtopic, unit_milestones)
            if existing is not None:
                start["message"] = (
                    f"Added {subtopic}. The Topic Plan stays at revision {topic_plan_revision}. "
                    f"The unit milestones are in its Subtopic Plan. Read context {topic} {subtopic} "
                    "(MCP: get_learning_context with topic and subtopic)."
                )
            return self._result(documents, f"Initialize Learning OS {subtopic or topic}", auto_commit,
                                topic=topic, subtopic=subtopic, **start)

    def save_checkpoint(self, topic, subtopic, *, return_point, expected_revision: int, ready_next=None,
                        current_milestone=None, milestone_updates=None, blockers=None, auto_commit=False):
        """Update resume and milestone fields at the expected progress revision."""
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        relative = f"{self._subtopic_path(topic, subtopic)}/progress.yaml"
        if isinstance(return_point, str):
            return_point = {"focus": return_point}
        if not isinstance(return_point, dict) or return_point.keys() - {"kind", "milestone", "focus"}:
            raise ValueError("return_point must be a focus string or a mapping with focus, kind, and milestone")
        _text(return_point.get("focus"), "return_point.focus")
        if "kind" in return_point:
            _text(return_point["kind"], "return_point.kind")
        if blockers is not None and not isinstance(blockers, list):
            raise ValueError("blockers must be a list")
        if milestone_updates is not None and not isinstance(milestone_updates, dict):
            raise ValueError("milestone_updates must be a mapping")
        with self._write_lock():
            progress = self._read(relative)
            revision = progress["revision"]
            if revision != expected_revision:
                raise ValueError(f"Stale progress revision: expected {expected_revision}, found {revision}")
            progress = _advance(progress, datetime.now(UTC))
            milestones = progress["milestones"]
            point_milestone = return_point.get("milestone")
            if "milestone" in return_point and _text(point_milestone, "return_point.milestone") not in milestones:
                raise ValueError(f"Unknown milestone: {point_milestone}")
            if current_milestone is not None:
                values = [current_milestone] if isinstance(current_milestone, str) else current_milestone
                current = list(dict.fromkeys(_strings(values, "current_milestone")))
                if set(current) - milestones.keys():
                    raise ValueError("current_milestone contains an unknown milestone")
                progress["current"] = {**(progress.get("current") or {}), "milestone": current}
            for key, update in (milestone_updates or {}).items():
                if key not in milestones:
                    raise ValueError(f"Unknown milestone: {key}")
                if isinstance(update, str):
                    update = {"status": update}
                if not isinstance(update, dict):
                    raise ValueError("Milestone updates must be status strings or mappings")
                record = {**milestones[key], **update}
                _enum(record.get("status"), "milestone status", schema.PLANNED)
                milestones[key] = record
            progress["resume"] = resume = progress.get("resume") or {}
            resume["return_point"] = return_point
            if ready_next is not None:
                resume["ready_next"] = _strings(ready_next, "ready_next")
            if blockers is not None:
                progress["blockers"] = blockers
            documents = {relative: progress}
            self._save(documents, replace=relative)
            return self._result(documents, f"Save Learning OS checkpoint for {topic}/{subtopic}", auto_commit,
                                revision=progress["revision"], progress=_json_data(progress))

    def record_evidence(self, topic, subtopic, *, summary, kind="learner_explanation",
                        direction="deferred", diagnosticity="low", novelty="low",
                        confidence="low", domain=None, concept=None, capability="explanation",
                        objective=None, assistance=None, auto_commit=False):
        """Append an immutable observation with an optional capability target."""
        base = self._topic_path(topic)
        unit = self._subtopic_path(topic, subtopic)
        observation = {"kind": _text(kind, "kind"), "summary": _text(summary, "summary")}
        if assistance is not None:
            observation["assistance"] = _text(assistance, "assistance")
        _enum(direction, "direction", schema.EDIR)
        interpretation = dict(direction=direction, diagnosticity=diagnosticity, novelty=novelty, confidence=confidence)
        for field in ("diagnosticity", "novelty", "confidence"):
            _enum(interpretation[field], field, schema.CONF)
        if domain is not None:
            _slug(domain, "domain")
        if objective is not None:
            _text(objective, "objective")
        with self._write_lock():
            definition = self._read(f"{unit}/definition.yaml")
            targets = []
            if concept is not None:
                if domain is None:
                    inferred = self._domains(self._read(f"{base}/goal.yaml"),
                                             [self._read(f"{base}/plan.yaml"), self._read(f"{unit}/plan.yaml")],
                                             [definition])
                    if len(inferred) != 1:
                        raise ValueError("A concept target requires a domain when the context has no unique domain")
                    domain = inferred[0]
                targets.append(dict(type="capability", domain=domain, concept=_text(concept, "concept"),
                                    capability=_text(capability, "capability")))
            context = dict(topic=topic, subtopic=subtopic)
            if objective is not None:
                context["execution"] = {"objective": objective}
            now = datetime.now(UTC)
            while True:
                evidence_id = f"evi_{now:%Y%m%dT%H%M%S}_{uuid4().hex}"
                relative = f"evidence/{evidence_id}.yaml"
                documents = {relative: _document(
                    "evidence", now, id=evidence_id, observed_at=now.isoformat(), observation=observation,
                    interpretation=interpretation, targets=targets, context=context,
                )}
                try:
                    self._save(documents)
                    break
                except FileExistsError:
                    if not self._path(relative).exists():
                        raise
            return self._result(documents, f"Record Learning OS evidence for {topic}/{subtopic}", auto_commit,
                                evidence_id=evidence_id)

    def reconcile_knowledge(self, domain, concept, capability, *, state, confidence, basis_summary,
                            support_evidence_refs=None, challenge_evidence_refs=None,
                            expected_revision: int | None = None, auto_commit=False):
        """Update a capability judgment, optionally requiring a domain revision (0 for a new file)."""
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError("expected_revision must be a nonnegative integer")
        relative = f"learner/knowledge/{_slug(domain, 'domain')}.yaml"
        concept, capability = _text(concept, "concept"), _text(capability, "capability")
        _enum(state, "state", schema.CAP)
        _enum(confidence, "confidence", schema.CONF)
        _text(basis_summary, "basis_summary")
        with self._write_lock():
            now = datetime.now(UTC)
            previous = self._read(relative, optional=True)
            revision = 0 if previous is None else previous["revision"]
            if expected_revision is not None and revision != expected_revision:
                raise ValueError(f"Stale knowledge revision: expected {expected_revision}, found {revision}")
            document = (_document("learner_knowledge", now, domain=domain, concepts={}) if previous is None
                        else _advance(previous, now))
            document["concepts"] = concepts = document.get("concepts") or {}
            concepts[concept] = record = concepts.get(concept) or {}
            record["capabilities"] = claims = record.get("capabilities") or {}
            claim = claims.setdefault(capability, {})
            claim["evidence_refs"] = refs = claim.get("evidence_refs") or {}
            for side, values in (("support", support_evidence_refs), ("challenge", challenge_evidence_refs)):
                previous_refs = refs.get(side) or []
                if values is None:
                    values = previous_refs
                refs[side] = list(dict.fromkeys(_strings(values, f"{side}_evidence_refs")))
                previous_ids = set(previous_refs)
                for evidence_id in refs[side]:
                    evidence = self._read_evidence(evidence_id)
                    if evidence is None:
                        raise ValueError(f"Unknown evidence ID: {evidence_id}")
                    if evidence_id in previous_ids:
                        continue
                    if not _targets_capability(evidence, domain, concept, capability):
                        raise ValueError(
                            f"Evidence {evidence_id!r} does not exactly target {domain}/{concept}/{capability}"
                        )
                    interpretation = evidence.get("interpretation")
                    direction = interpretation.get("direction") if isinstance(interpretation, dict) else None
                    if direction != side:
                        raise ValueError(f"Evidence {evidence_id!r} direction {direction!r} cannot populate {side}")
            claim.update(state=state, confidence=confidence, basis_summary=basis_summary, updated_at=now.isoformat())
            documents = {relative: document}
            self._save(documents, replace=relative if previous is not None else None)
            return self._result(documents, f"Reconcile Learning OS knowledge for {domain}", auto_commit,
                                revision=document["revision"], knowledge=_json_data(document))

    def remove_knowledge_claim(self, domain, concept, capability, *, expected_revision: int,
                               auto_commit=False):
        """Remove a scoped claim after the caller determines its basis is withdrawn."""
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer")
        relative = f"learner/knowledge/{_slug(domain, 'domain')}.yaml"
        concept, capability = _text(concept, "concept"), _text(capability, "capability")
        with self._write_lock():
            previous = self._read(relative)
            revision = previous["revision"]
            if revision != expected_revision:
                raise ValueError(f"Stale knowledge revision: expected {expected_revision}, found {revision}")
            concepts = previous["concepts"]
            record = concepts.get(concept) or {}
            claims = record.get("capabilities") or {}
            if capability not in claims:
                raise ValueError(f"Unknown knowledge claim: {domain}/{concept}/{capability}")
            del claims[capability]
            if not claims and record.keys() == {"capabilities"}:
                del concepts[concept]
            document = _advance(previous, datetime.now(UTC))
            documents = {relative: document}
            self._save(documents, replace=relative)
            return self._result(documents, f"Remove Learning OS knowledge claim for {domain}", auto_commit,
                                revision=document["revision"], knowledge=_json_data(document))

    def validate_instance_local(self):
        """Use the Instance validator's content checks with the local Core manifest."""
        try:
            # The shared validator opens documents directly. Check tree paths first.
            def raise_walk_error(error):
                raise error

            for directory, dirs, files in self.instance_root.walk(on_error=raise_walk_error):
                if ".git" in dirs:
                    dirs.remove(".git")
                for name in dirs + files:
                    self._path((directory / name).relative_to(self.instance_root))
            findings = schema.InstanceValidator(self.instance_root, self.core_root, None).run(local=True)
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as exc:
            return dict(ok=False, errors=[dict(code="local.validation", message=str(exc))], warnings=[])
        errors = [asdict(finding) for finding in findings if finding.severity == "error"]
        warnings = [asdict(finding) for finding in findings if finding.severity == "warning"]
        return dict(ok=not errors, errors=errors, warnings=warnings)
