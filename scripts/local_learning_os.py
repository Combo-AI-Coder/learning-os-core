"""Local, Git-optional learning state using the canonical Instance layout."""

from __future__ import annotations

from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import asdict, dataclass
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
ATTEMPT_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
_DEFAULT_MILESTONES = object()
TEACHING_GUIDANCE = (
    "Orient the learner in the system, explain why this step matters, and connect it to established knowledge.",
    "Introduce missing dependencies, describe a minimal black-box interface, or defer the step.",
    "Connect each substantive concept's role, mechanism, consequence, and neighboring concepts.",
    "Check knowledge_cues before relying on a supported claim. Review flagged citations and challenges in context. "
    "Missing or unchecked support alone does not establish inability or require a retest.",
    "Continue on well-supported claims and observe provisional claims naturally. Diagnose conflicted claims and repair unsupported ones.",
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


def _attempt_id(value):
    if (not isinstance(value, str) or not re.fullmatch(ATTEMPT_ID_PATTERN, value)
            or ".." in value):
        raise ValueError(f"Invalid attempt_id: {value!r}")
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


def _expect_revision(document, expected, label):
    if type(expected) is not int or expected < 1:
        raise ValueError(f"expected_revision for {label} must be a positive integer")
    actual = document["revision"]
    if type(actual) is not int or actual != expected:
        raise ValueError(f"Stale {label} revision: expected {expected}, found {actual}. Reload context.")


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


@dataclass(frozen=True)
class _EvidenceEntry:
    stamp: tuple
    order: tuple
    topic: str | None
    subtopic: str | None
    source: str | None
    domains: tuple[str, ...]


def _evidence_order(document):
    try:
        time = datetime.fromisoformat(str(document.get("observed_at")))
        time = time.replace(tzinfo=time.tzinfo or UTC).astimezone(UTC)
    except (ValueError, OverflowError):
        time = datetime.min.replace(tzinfo=UTC)
    return time, document["id"]


def _support_trace(refs, evidence_by_id, domain, concept, capability):
    support = refs.get("support") or []
    if evidence_by_id is None:
        return "not_checked" if support or refs.get("challenge") else "uncited"
    cited = [*support, *(refs.get("challenge") or [])]
    if any(ref not in evidence_by_id for ref in cited):
        return "missing_reference"
    problem = schema.evidence_source_problem((evidence_by_id[ref] for ref in cited), evidence_by_id.get)
    if problem:
        return problem[0]
    if not support:
        return "uncited"
    for ref in support:
        evidence = evidence_by_id[ref]
        interpretation = evidence.get("interpretation")
        if (isinstance(interpretation, dict) and interpretation.get("direction") == "support"
                and all(interpretation.get(field) in ("medium", "high") for field in ("diagnosticity", "confidence"))
                and schema.targets_capability(evidence, domain, concept, capability)):
            return "classified_support"
    return "weak_or_unclassified"


def _capabilities(document):
    for concept, record in document["concepts"].items():
        for capability, claim in ((record or {}).get("capabilities") or {}).items():
            yield concept, capability, claim


def _knowledge_cues(domain, document, evidence_by_id, reports):
    for concept, capability, claim in _capabilities(document):
        state, confidence = claim["state"], claim["confidence"]
        refs = claim.get("evidence_refs") or {}
        trace = _support_trace(refs, evidence_by_id, domain, concept, capability)
        cited = [*(refs.get("support") or []), *(refs.get("challenge") or [])]
        related = set()
        for ref in cited:
            if not evidence_by_id or ref not in evidence_by_id:
                continue
            for report in reports.get(schema.evidence_source_id(evidence_by_id[ref]), []):
                if (report not in cited and report in evidence_by_id
                        and schema.targets_capability(evidence_by_id[report], domain, concept, capability)):
                    related.add(report)
        yield dict(
            domain=domain, concept=concept, capability=capability, state=state, confidence=confidence,
            related_interpretation_ids=sorted(related),
            support_trace=trace,
            needs_attention=(state != "supported" or confidence == "low"
                             or bool(refs.get("challenge")) or bool(related) or trace != "classified_support"),
        )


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


def _active_unit(progress, definition):
    active = progress.get("active_subtopics")
    return (definition.get("lifecycle") == "active"
            and (active is None or isinstance(active, list) and definition["id"] in active))


def _position_issues(directory, plan, progress):
    issues = []
    if plan.get("revision") != progress.get("plan_revision"):
        issues.append(f"{directory}/progress.yaml: plan revision mismatch")
    for key in sorted(schema.dropped_checkpoint_milestones(progress)):
        issues.append(f"{directory}/progress.yaml: checkpoint references dropped milestone {key}")
    return issues


def _current_milestones(progress):
    """Read a legacy scalar as a single ID without rewriting saved progress."""
    stored = (progress.get("current") or {}).get("milestone")
    return [stored] if isinstance(stored, str) else stored or []


def _resume_hint(unit, plan, progress):
    """Expose a checkable starting point. A route suggestion never advances progress."""
    resume = progress.get("resume") or {}
    point = resume.get("return_point")
    focus = point.get("focus") if isinstance(point, dict) else point
    common = dict(subtopic=unit, blockers=progress.get("blockers") or [])
    if focus or resume.get("ready_next"):
        return dict(**common, basis="checkpoint" if focus else "ready_next",
                    focus=focus, ready_next=resume.get("ready_next") or [])
    milestones = {item["id"]: item for item in plan.get("milestones") or []}
    for basis, keys in (("current_milestone", _current_milestones(progress)),
                        ("suggested_sequence", plan.get("suggested_sequence"))):
        for key in keys or []:
            state = (progress.get("milestones") or {}).get(key) or {}
            if key in milestones and state.get("status") in {"planned", "in_progress"}:
                item = milestones[key]
                return dict(**common, basis=basis, milestone=key, focus=item.get("title"),
                            exit_criteria=item.get("exit_criteria") or [])
    return None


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


# Windows: invalid function, access denied, cross-device, unsupported,
# or missing privilege when attempting to create a hard link.
_WINDOWS_LINK_UNAVAILABLE = {1, 5, 17, 50, 1314}


def _require_windows():
    if os.name != "nt":
        raise NotImplementedError(
            f"Local Learning OS writes require Windows (os.name='nt'), found {os.name!r}"
        )


def _atomic_write(path, text, *, create, exclusive_rename=False):
    _require_windows()
    path.parent.mkdir(parents=True, exist_ok=True)
    if create:
        prefix = f".los-fixed-{path.name}.tmp-" if exclusive_rename else f".los-{path.name}.tmp-"
    else:
        prefix = ".los-tmp-"
    file = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False, prefix=prefix,
    )
    temporary = Path(file.name)
    try:
        with file:
            file.write(text)
        if create:
            if exclusive_rename:
                # Windows rename within the same directory is atomic and fails
                # with FileExistsError if the target already exists.
                os.rename(temporary, path)
                return True
            try:
                os.link(temporary, path)
            except OSError as exc:
                # Some Windows volumes and restricted directories allow normal
                # file creation but reject hard links. Windows rename within
                # this directory fails with FileExistsError if another writer
                # won the name.
                if getattr(exc, "winerror", None) not in _WINDOWS_LINK_UNAVAILABLE:
                    raise
                os.rename(temporary, path)
                return True
        else:
            os.replace(temporary, path)
    except BaseException:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise
    # The destination is already durable. A leftover link is a cleanup issue,
    # never a failed publication or a reason to roll back earlier documents.
    if create:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            return False
    return True


class GitSaveError(ValueError):
    """The local change is durable even though the Git result could not be confirmed."""

    def __init__(self, receipt, message):
        super().__init__(message)
        self.receipt = receipt


class LocalLearningOS:
    def __init__(self, instance_root: Path, *, core_root: Path | None = None):
        self.instance_root = Path(instance_root).resolve()
        self._evidence_index = {}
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

    def _evidence_window(self, knowledge, *, topic=None, subtopic=None, limit=10):
        """Keep only rebuildable metadata in memory. Legacy IDs need not encode observation time."""
        if not limit:
            return [], None, {}
        index, loaded, reports = {}, {}, {}
        for entry in self._entries("evidence"):
            if entry.suffix != ".yaml":
                continue
            relative = f"evidence/{entry.name}"
            stat = self._path(relative).stat()
            stamp = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
            key = entry.stem
            cached = self._evidence_index.get(key)
            if cached is None or cached.stamp != stamp:
                record = loaded[key] = self._read(relative)
                scope = record.get("context") or {}
                domains = tuple(target["domain"] for target in record.get("targets") or []
                                if isinstance(target, dict) and target.get("type") == "capability"
                                and isinstance(target.get("domain"), str))
                cached = _EvidenceEntry(stamp, _evidence_order(record), scope.get("topic"),
                                        scope.get("subtopic"), schema.evidence_source_id(record), domains)
            index[key] = cached
            if cached.source and cached.source != key:
                reports.setdefault(cached.source, []).append(key)
        self._evidence_index = index
        matches = [key for key, item in index.items()
                   if topic is None or item.topic == topic and (subtopic is None or item.subtopic in (None, subtopic))]
        if topic is not None:
            # A report can outlive the curriculum link which first introduced its domain.
            # Select by the whole scoped history, independently of the display window.
            for domain in sorted({domain for key in matches for domain in index[key].domains} - knowledge.keys()):
                if re.fullmatch(SLUG_PATTERN, domain) and not PureWindowsPath(domain).is_reserved():
                    document = self._read(f"learner/knowledge/{domain}.yaml", optional=True)
                    if document is not None:
                        knowledge[domain] = document
        latest = sorted(matches, key=lambda key: index[key].order, reverse=True)[:limit]
        needed = set(latest) if topic is not None else set()
        for document in knowledge.values():
            for _, _, claim in _capabilities(document):
                refs = claim.get("evidence_refs") or {}
                for ref in [*(refs.get("support") or []), *(refs.get("challenge") or [])]:
                    if ref in index:
                        source = index[ref].source
                        needed.update((ref, source))
                        needed.update(reports.get(source, []))
        by_id = {key: loaded.get(key) or self._read_evidence(key) for key in needed if key in index}
        return latest, {key: doc for key, doc in by_id.items() if doc is not None}, reports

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
        _require_windows()
        import msvcrt

        # Serialize local writers without adding a file to the learner's worktree.
        key = sha256(os.fsencode(os.path.normcase(self.instance_root))).hexdigest()
        lock_path = Path(tempfile.gettempdir()) / f"learning-os-{key}.lock"
        with lock_path.open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

    def _supported_versions(self):
        return schema.supported_instance_state_schemas(_read_yaml(self.core_root / "config/core.yaml"))

    def _check_write(self, relative, document, supported=None):
        if document["document_type"] in schema.INSTANCE_STATE_TYPES:
            if supported is None:
                supported = self._supported_versions()
            version = document.get("schema_version")
            if not isinstance(version, str) or version not in supported:
                raise ValueError(f"{relative}: state schema_version {version!r} is unsupported "
                                 f"by this Core (supported: {', '.join(sorted(supported))})")
        issues = schema.validate_instance_document_trust_boundary(relative, document, document["document_type"])
        if issues:
            raise ValueError(issues[0].render())

    def _save(self, documents, *, replace=(), exclusive_rename=False):
        """Preflight all files. Undo only our own published bytes on a caught I/O failure."""
        prepared = []
        supported = self._supported_versions()
        if isinstance(replace, str):
            replace = (replace,)
        for relative, document in documents.items():
            path = self._path(relative)
            self._check_write(relative, document, supported)
            before = path.read_bytes() if relative in replace else None
            if before is None and path.exists():
                raise FileExistsError(f"Instance document already exists: {relative}")
            try:
                content = yaml.safe_dump(document, sort_keys=False, allow_unicode=True)
            except yaml.YAMLError as exc:
                raise ValueError(f"Cannot serialize {relative}: {exc}") from exc
            prepared.append((relative, path, content, before))

        published, pending = [], []
        try:
            for item in prepared:
                relative, path, content, before = item
                if exclusive_rename and before is None:
                    clean = _atomic_write(path, content, create=True, exclusive_rename=True)
                else:
                    clean = _atomic_write(path, content, create=before is None)
                if clean is False:
                    pending.append(relative)
                published.append(item)
        except OSError as exc:
            uncertain = []
            for relative, path, content, before in reversed(published):
                try:
                    if self._path(relative).read_bytes() != content.encode("utf-8"):
                        uncertain.append(relative)
                    elif before is None:
                        path.unlink()
                    else:
                        _atomic_write(path, before.decode("utf-8"), create=False)
                except (OSError, ValueError):
                    uncertain.append(relative)
            if uncertain:
                raise ValueError(f"Partial save. Check {', '.join(uncertain)} and validate before retrying.") from exc
            raise

        return pending

    def _result(self, documents, commit_message, auto_commit, *, replace=(), exclusive_rename=False, **fields):
        pending = self._save(documents, replace=replace, exclusive_rename=exclusive_rename) if documents else []
        changed = list(documents)
        result = dict(mode="local", runtime_authority="not_checked", yaml_saved=bool(changed),
                      git_status="not_requested", changed_paths=changed, **fields)
        if pending:
            result.update(cleanup_pending=pending, cleanup_status="incomplete")
        if not changed:
            return dict(result, unchanged=True, git_status="unchanged")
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
                result["git_status"] = "committed"
            else:
                result["git_status"] = "skipped"
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = (exc.stderr or "").strip() if isinstance(exc, subprocess.CalledProcessError) else str(exc)
            recovery = "Check local state and Git history before retrying."
            if "evidence_id" in fields:
                recovery = (f"Verify evidence_id={fields['evidence_id']} with read-evidence "
                            "(MCP: read_evidence) before recording again.")
            elif "revision" in fields:
                recovery = f"Saved revision={fields['revision']}. {recovery}"
            message = (f"Saved {', '.join(changed)} (yaml_saved=true, git_status=unconfirmed). "
                       f"{recovery} {detail}")
            receipt = {key: result[key] for key in ("mode", "runtime_authority", "changed_paths", "yaml_saved",
                       "evidence_id", "source_evidence_id", "revision", "progress_revision",
                       "cleanup_pending", "cleanup_status") if key in result}
            raise GitSaveError(dict(receipt, git_status="unconfirmed", recovery=recovery), message) from exc
        return result

    @staticmethod
    def _topic_path(topic):
        return f"topics/{_slug(topic, 'topic')}"

    def _subtopic_path(self, topic, subtopic):
        return f"{self._topic_path(topic)}/subtopics/{_slug(subtopic, 'subtopic')}"

    def inspect_setup(self, topic, subtopic=None):
        """Inspect a specific initialization or append, even when no Goal was published."""
        base = self._topic_path(topic)
        required = ["config/instance.yaml", f"{base}/goal.yaml", f"{base}/plan.yaml", f"{base}/progress.yaml"]
        paths = [base]
        if subtopic is not None:
            unit = self._subtopic_path(topic, subtopic)
            required.extend(f"{unit}/{name}.yaml" for name in ("definition", "plan", "progress"))
            paths.append(unit)
        present, missing, issues = {}, [], []
        supported = self._supported_versions()
        for relative in required:
            try:
                doc = self._read(relative, optional=True)
                if doc is None:
                    missing.append(relative)
                else:
                    present[relative] = doc
                    self._check_write(relative, doc, supported)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                issues.append(f"{relative}: {exc}")
        for directory in paths:
            plan = present.get(f"{directory}/plan.yaml")
            progress = present.get(f"{directory}/progress.yaml")
            if plan and progress:
                issues.extend(_position_issues(directory, plan, progress))
        if subtopic is not None and f"{unit}/definition.yaml" in present:
            parent = present.get(f"{base}/progress.yaml", {})
            definition = present[f"{unit}/definition.yaml"]["subtopic"]
            if not _active_unit(parent, definition):
                issues.append(f"{subtopic} is not active in Topic Progress")
        status = "complete"
        if issues:
            status = "needs_review"
        elif missing:
            parent_partial = any(path.startswith(base + "/") for path in present) and any(
                path in missing for path in required[:4]
            )
            has_target = any(path.startswith(paths[-1] + "/") for path in present)
            status = "incomplete" if parent_partial or has_target else "absent"
        return dict(mode="local", runtime_authority="not_checked", topic=topic, subtopic=subtopic,
                    status=status, present=list(present),
                    missing=missing, issues=issues)

    def list_learning_state(self):
        """Summarize topics, resume pointers, knowledge and evidence."""
        topics, incomplete = [], []
        for entry in self._entries("topics"):
            if not entry.is_dir():
                continue
            base = self._topic_path(entry.name)
            goal = self._read(f"{base}/goal.yaml", optional=True)
            if goal is None or not all(self._path(f"{base}/{name}.yaml").is_file() for name in ("plan", "progress")):
                status = self.inspect_setup(entry.name)
                if status["status"] != "absent":
                    incomplete.append(status)
                continue
            progress = self._read(f"{base}/progress.yaml")
            topic_issues = _position_issues(base, self._read(f"{base}/plan.yaml"), progress)
            if topic_issues:
                incomplete.append(self.inspect_setup(entry.name))
            subtopics = []
            for directory in self._entries(f"{base}/subtopics"):
                if not directory.is_dir():
                    continue
                subtopic = directory.name
                if not all(self._path(f"{base}/subtopics/{subtopic}/{name}.yaml").is_file()
                           for name in ("definition", "plan", "progress")):
                    status = self.inspect_setup(entry.name, subtopic)
                    if status["status"] != "absent":
                        incomplete.append(status)
                    continue
                unit = self._subtopic_path(entry.name, subtopic)
                definition = self._read(f"{unit}/definition.yaml")["subtopic"]
                state = self._read(f"{unit}/progress.yaml")
                unit_issues = _position_issues(unit, self._read(f"{unit}/plan.yaml"), state)
                active = _active_unit(progress, definition)
                if unit_issues or (definition.get("lifecycle") == "active" and not active):
                    incomplete.append(self.inspect_setup(entry.name, subtopic))
                resumable = active and not (topic_issues or unit_issues)
                point = (state.get("resume") or {}).get("return_point") if resumable else None
                subtopics.append(dict(
                    subtopic=subtopic, title=definition.get("title"), lifecycle=definition.get("lifecycle"),
                    progress_revision=state["revision"], progress_updated_at=state.get("updated_at"),
                    current_milestone=_current_milestones(state) if resumable else [],
                    return_point=point, focus=point.get("focus") if isinstance(point, dict) else point,
                ))
            identity = goal["topic"]
            topics.append(dict(
                topic=entry.name, title=identity.get("title") if isinstance(identity, dict) else entry.name,
                lifecycle=progress["lifecycle"], milestones=progress["milestones"],
                goal_revision=goal["revision"], progress_revision=progress["revision"],
                primary_subtopic=(progress.get("resume") or {}).get("primary_subtopic"), subtopics=subtopics,
            ))

        knowledge_docs = {}
        for entry in self._entries("learner/knowledge"):
            if entry.suffix != ".yaml":
                continue
            domain = _slug(entry.stem, "domain")
            knowledge_docs[domain] = self._read(f"learner/knowledge/{domain}.yaml")
        latest, by_id, reports = self._evidence_window(knowledge_docs)
        knowledge = [cue for domain, doc in knowledge_docs.items()
                     for cue in _knowledge_cues(domain, doc, by_id, reports)]
        return _json_data(dict(
            initialized=self._read("config/instance.yaml", optional=True) is not None,
            topics=topics, knowledge=knowledge, incomplete_setups=incomplete,
            knowledge_revisions={domain: doc["revision"] for domain, doc in knowledge_docs.items()},
            evidence={"total_count": len(self._evidence_index), "latest_ids": latest},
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

    def _curricula(self, domains):
        """Build the validator's effective view using just the referenced curriculum documents."""
        view = schema.InstanceValidator(self.instance_root, self.core_root, None)
        for domain in domains:
            _slug(domain, "domain")
            core = self.core_root / "domains" / domain / "curriculum.yaml"
            if core.resolve() != core:
                raise ValueError(f"Redirected Core curriculum: {domain}")
            if core.is_file():
                doc = _read_yaml(core)
                if doc.get("document_type") != "curriculum" or doc["domain"]["id"] != domain:
                    raise ValueError(f"Invalid Core curriculum: {domain}")
                view.core_bases[domain] = doc
            local = f"curriculum/local/{domain}/curriculum.yaml"
            doc = self._read(local, optional=True)
            if doc is not None:
                view.docs[local] = doc
        for entry in self._entries("curriculum/extensions"):
            if entry.suffix == ".yaml":
                relative = f"curriculum/extensions/{entry.name}"
                doc = self._read(relative)
                if doc.get("domain") in domains:
                    view.docs[relative] = doc
        for path, doc in view.docs.items():
            view.check_keys(path, doc, doc["document_type"])
            if doc["document_type"] == "curriculum_extension" and doc.get("schema_version") != schema.INSTANCE_SCHEMA:
                raise ValueError(f"Invalid curriculum extension version: {path}")
        view.structural()
        view.build_curricula()
        return view

    def _check_curriculum(self, unit, document):
        domains = {ref["domain"] for item in document["plan"].get("milestones") or []
                   for ref in _curriculum_refs(item.get("curriculum_refs", []))}
        if not domains:
            return "not_referenced"
        view = self._curricula(domains)
        schema.check_learning_refs(view, f"{unit}/plan.yaml", document)
        if view.findings:
            raise ValueError(view.findings[0].render())
        return "resolved"

    def _curriculum_assets(self, plans, *, include_probe_pointers):
        references = {}
        for document in plans:
            for milestone in document["plan"].get("milestones") or []:
                for ref in milestone.get("curriculum_refs") or []:
                    if isinstance(ref, dict) and ref.get("type") == "curriculum_node":
                        domain, node = ref.get("domain"), ref.get("id")
                        if isinstance(domain, str) and isinstance(node, str):
                            references.setdefault(_slug(domain, "domain"), {})[node] = None
        assets, unresolved, issues = [], [], []
        for domain, node_ids in references.items():
            try:
                view = self._curricula({domain})
            except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
                issues.append(dict(domain=domain, code="curriculum.unavailable", message=str(exc)))
                continue
            if view.findings:
                issues.extend(dict(domain=domain, **asdict(finding)) for finding in view.findings)
                continue
            curriculum = view.curricula.get(domain, {})
            directory = Path("domains") / domain
            probes = None
            for ref_id in node_ids:
                node_id = schema.resolve_curriculum_node(curriculum, ref_id)
                if node_id is None:
                    unresolved.append(dict(domain=domain, reference_id=ref_id))
                    continue
                node = curriculum["nodes"][node_id]
                asset = dict(domain=domain, reference_id=ref_id, node_id=node_id,
                             title=node.get("title", node_id) if isinstance(node, dict) else node_id)
                source = next((path for path, doc in view.docs.items()
                               if (doc["domain"] == domain or path == f"curriculum/local/{domain}/curriculum.yaml")
                               and node_id in (doc.get("nodes") or {})), None)
                if source:
                    asset.update(curriculum_source="instance", curriculum_path=source)
                else:
                    asset["curriculum_path"] = (directory / "curriculum.yaml").as_posix()
                    if include_probe_pointers:
                        if probes is None:
                            try:
                                config = _read_yaml(self.core_root / "config/core.yaml")["domains"]
                                probes = _probe_pointers(self.core_root, directory, config.get("optional_probe_file"))
                            except (OSError, ValueError, KeyError) as exc:
                                issues.append(dict(domain=domain, code="curriculum.probes_unavailable", message=str(exc)))
                                probes = {}
                        asset["probe_pointers"] = probes.get(node_id, [])
                assets.append(asset)
        return assets, unresolved, issues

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
        issues = _position_issues(base, plan, result["topic_progress"])
        plans = [plan]
        units = self._subtopics(base) if subtopic is None else [subtopic]
        if subtopic is None and units:
            suggestions = {unit: [] for unit in units}
            for milestone in plan["plan"].get("milestones") or []:
                status = result["topic_progress"]["milestones"].get(milestone.get("id")) or {}
                if status.get("status") == "dropped":
                    continue
                suggestion = milestone.get("suggested_subtopic")
                if isinstance(suggestion, str) and suggestion in suggestions and isinstance(milestone.get("id"), str):
                    suggestions[suggestion].append(milestone["id"])
            result["suggested_by_topic_milestones"] = suggestions
        if subtopic is None and len(units) == 1:
            subtopic = units[0]
        definitions = [self._read(f"{self._subtopic_path(topic, unit)}/definition.yaml") for unit in units]
        result["subtopic"] = subtopic
        selected = subtopic or (result["topic_progress"].get("resume") or {}).get("primary_subtopic")
        if selected in units:
            unit = self._subtopic_path(topic, selected)
            subtopic_plan = self._read(f"{unit}/plan.yaml")
            progress = self._read(f"{unit}/progress.yaml")
            plans.append(subtopic_plan)
            issues.extend(_position_issues(unit, subtopic_plan, progress))
            definition = definitions[units.index(selected)]["subtopic"]
            if not _active_unit(result["topic_progress"], definition):
                issues.append(f"{selected} is not active in Topic Progress")
            if not issues:
                hint = _resume_hint(selected, subtopic_plan["plan"], progress)
                if hint:
                    result["resume_hint"] = hint
            if subtopic is not None:
                result.update(subtopic_definition=definitions[0], subtopic_plan=subtopic_plan, subtopic_progress=progress)
            else:
                resume = progress.get("resume") or {}
                if not issues and (resume.get("return_point") or resume.get("ready_next")):
                    result["primary_resume"] = dict(
                        subtopic=selected, progress_revision=progress["revision"],
                        return_point=resume.get("return_point"), ready_next=resume.get("ready_next") or [],
                    )
        if issues:
            result["setup_issue"] = issues[0]
            result["setup_issues"] = issues
        assets, unresolved, curriculum_issues = self._curriculum_assets(
            plans, include_probe_pointers=include_probe_pointers,
        )
        if curriculum_issues:
            result["curriculum_issues"] = curriculum_issues
        if unresolved:
            result["unresolved_curriculum_refs"] = unresolved
        if assets:
            result["curriculum_assets"] = assets
        result["knowledge"] = {
            domain: doc for domain in self._domains(goal, plans, definitions)
            if (doc := self._read(f"learner/knowledge/{domain}.yaml", optional=True)) is not None
        }
        latest, by_id, reports = self._evidence_window(
            result["knowledge"], topic=topic, subtopic=subtopic, limit=recent_evidence_limit,
        )
        result["knowledge_cues"] = [
            cue for domain, document in result["knowledge"].items()
            for cue in _knowledge_cues(domain, document, by_id, reports)
        ]
        result["recent_evidence"] = [by_id[key] for key in latest if key in by_id]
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
                topic_plan = self._read(f"{base}/plan.yaml")
                topic_plan_revision = topic_plan["revision"]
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
                previous = self._read(replace)
                _expect_revision(topic_plan, previous["plan_revision"], "linked plan")
                progress = _advance(previous, now)
                active = progress.get("active_subtopics") or []
                if progress.get("active_subtopics") is None:
                    active = [key for key in self._subtopics(base) if _active_unit(
                        progress, self._read(f"{base}/subtopics/{key}/definition.yaml")["subtopic"])]
                progress["active_subtopics"] = list(dict.fromkeys([*active, subtopic]))
                progress["resume"] = resume = progress.get("resume") or {}
                if not resume.get("primary_subtopic"):
                    resume["primary_subtopic"] = subtopic
                documents[replace] = progress
            check = self._check_curriculum(unit, documents[f"{unit}/plan.yaml"]) if unit else "not_referenced"
            start = _start_result(topic, subtopic, unit_milestones)
            start["topic_plan_revision"] = topic_plan_revision
            start["checkpoint_saved"] = False
            start["curriculum_check"] = check
            if existing is not None:
                start["message"] = (
                    f"Added {subtopic}. The Topic Plan stays at revision {topic_plan_revision}. "
                    f"The unit milestones are in its Subtopic Plan. Read context {topic} {subtopic} "
                    "(MCP: get_learning_context with topic and subtopic)."
                )
            return self._result(documents, f"Initialize Learning OS {subtopic or topic}", auto_commit,
                                replace=replace or (), topic=topic, subtopic=subtopic, **start)

    def _save_edit(self, relative, previous, edited, message, auto_commit, key):
        documents = {}
        if previous == edited:
            self._check_write(relative, previous)
        else:
            edited = _advance(edited, datetime.now(UTC))
            documents[relative] = edited
        return self._result(documents, message, auto_commit, replace=relative,
                            revision=edited["revision"], **{key: _json_data(edited)})

    def revise_goal(self, topic, *, expected_revision, title=None, purpose=None, auto_commit=False):
        """Correct the learner's wording without implicitly rebuilding the route."""
        if title is None and purpose is None:
            raise ValueError("Supply a title or purpose")
        relative = f"{self._topic_path(topic)}/goal.yaml"
        with self._write_lock():
            previous = self._read(relative)
            _expect_revision(previous, expected_revision, "goal")
            goal = deepcopy(previous)
            if title is not None:
                if isinstance(goal["topic"], str):
                    goal["topic"] = {"id": goal["topic"]}
                goal["topic"]["title"] = _text(title, "title")
            if purpose is not None:
                purpose = _text(purpose, "purpose")
                previous_purpose = goal["goal"].get("purpose")
                if isinstance(previous_purpose, str):
                    goal["goal"]["purpose"] = purpose
                else:
                    goal["goal"]["purpose"] = {**(previous_purpose or {}), "value": purpose,
                                                "authority": "user_authoritative"}
            return self._save_edit(relative, previous, goal, f"Revise goal for {topic}", auto_commit, "goal")

    def revise_plan(self, topic, *, expected_revision, expected_progress_revision, subtopic=None,
                    expected_parent_revision=None, suggested_sequence=None, add_milestones=None, drop_milestones=None,
                    curriculum_refs=None, auto_commit=False):
        """Adjust one route while keeping old milestone IDs, statuses and checkpoint history."""
        base = self._topic_path(topic) if subtopic is None else self._subtopic_path(topic, subtopic)
        plan_path, progress_path = f"{base}/plan.yaml", f"{base}/progress.yaml"
        with self._write_lock():
            original = self._read(plan_path)
            progress = self._read(progress_path)
            _expect_revision(original, expected_revision, "plan")
            _expect_revision(progress, expected_progress_revision, "progress")
            _expect_revision(original, progress["plan_revision"], "linked plan")
            edited = deepcopy(original)
            plan = edited["plan"]
            milestones = plan.get("milestones") or []
            by_id = {item["id"]: item for item in milestones}
            states = progress["milestones"]
            if len(by_id) != len(milestones):
                raise ValueError("Duplicate milestone IDs in plan")
            sequence = list(plan.get("suggested_sequence") or [])
            previous_states = deepcopy(states)
            if expected_parent_revision is not None:
                if subtopic is None:
                    parent_path, field = f"{base}/goal.yaml", "goal_revision"
                else:
                    parent_path, field = f"{self._topic_path(topic)}/plan.yaml", "topic_plan_revision"
                _expect_revision(self._read(parent_path), expected_parent_revision, "parent")
                plan.setdefault("based_on", {})[field] = expected_parent_revision
            if add_milestones is not None:
                parent, units = _planned_milestones(add_milestones, new_topic=subtopic is None,
                                                   subtopic=subtopic, objective=plan.get("objective"))
                for item in parent:
                    item["objective"] = item["title"]
                for item in parent or units:
                    key = item["id"]
                    if key in by_id or key in states:
                        raise ValueError(f"Duplicate milestone: {key}")
                    milestones.append(item)
                    plan["milestones"] = milestones
                    by_id[key] = item
                    states[key] = {"status": "planned"}
                    sequence.append(key)
            for key in _strings([] if drop_milestones is None else drop_milestones, "drop_milestones"):
                if key not in by_id or (states.get(key) or {}).get("status") == "completed":
                    raise ValueError(f"Cannot drop unknown or completed milestone: {key}")
                point = (progress.get("resume") or {}).get("return_point")
                if (key in _current_milestones(progress)
                        or isinstance(point, dict) and key == point.get("milestone")):
                    raise ValueError(f"Move the checkpoint before dropping its milestone: {key}")
                states.setdefault(key, {})["status"] = "dropped"
                sequence = [value for value in sequence if value != key]
            if suggested_sequence is not None:
                sequence = _strings(suggested_sequence, "suggested_sequence")
                active = {key for key in by_id if (states.get(key) or {}).get("status") != "dropped"}
                if len(sequence) != len(active) or set(sequence) != active:
                    raise ValueError("suggested_sequence must include each non-dropped milestone exactly once")
            if sequence or suggested_sequence is not None or "suggested_sequence" in plan:
                plan["suggested_sequence"] = sequence
            if curriculum_refs is not None:
                if subtopic is None or not isinstance(curriculum_refs, dict):
                    raise ValueError("curriculum_refs requires a subtopic and a mapping by milestone ID")
                for key, refs in curriculum_refs.items():
                    if key not in by_id:
                        raise ValueError(f"Unknown milestone: {key}")
                    by_id[key]["curriculum_refs"] = _curriculum_refs(refs)
            check = self._check_curriculum(base, edited) if subtopic is not None else "not_referenced"
            documents = {}
            if original != edited or previous_states != states:
                now = datetime.now(UTC)
                edited = _advance(edited, now)
                progress = _advance(progress, now)
                progress["plan_revision"] = edited["revision"]
                documents = {plan_path: edited, progress_path: progress}
            else:
                self._check_write(plan_path, original)
                self._check_write(progress_path, progress)
            return self._result(documents, f"Revise learning route for {base}", auto_commit,
                                replace=tuple(documents), revision=edited["revision"], progress_revision=progress["revision"],
                                curriculum_check=check, plan=_json_data(edited), progress=_json_data(progress))

    def set_primary_subtopic(self, topic, subtopic, *, expected_revision, auto_commit=False):
        """Choose the durable default without changing any unit checkpoint."""
        relative = f"{self._topic_path(topic)}/progress.yaml"
        unit = self._subtopic_path(topic, subtopic)
        with self._write_lock():
            previous = self._read(relative)
            _expect_revision(previous, expected_revision, "topic progress")
            _expect_revision(self._read(f"{self._topic_path(topic)}/plan.yaml"), previous["plan_revision"], "topic plan")
            definition = self._read(f"{unit}/definition.yaml")["subtopic"]
            if not _active_unit(previous, definition):
                raise ValueError(f"Subtopic is not active: {subtopic}")
            unit_progress = self._read(f"{unit}/progress.yaml")
            _expect_revision(self._read(f"{unit}/plan.yaml"), unit_progress["plan_revision"], "subtopic plan")
            progress = deepcopy(previous)
            progress["resume"] = {**(progress.get("resume") or {}), "primary_subtopic": subtopic}
            return self._save_edit(relative, previous, progress, f"Resume {topic}/{subtopic}", auto_commit, "topic_progress")

    def save_checkpoint(self, topic, subtopic, *, return_point, expected_revision: int, ready_next=None,
                        current_milestone=None, milestone_updates=None, blockers=None, auto_commit=False):
        """Update resume and milestone fields at the expected progress revision."""
        unit = self._subtopic_path(topic, subtopic)
        relative = f"{unit}/progress.yaml"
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
            previous = self._read(relative)
            _expect_revision(previous, expected_revision, "progress")
            plan = self._read(f"{unit}/plan.yaml")
            _expect_revision(plan, previous["plan_revision"], "linked plan")
            progress = deepcopy(previous)
            milestones = progress["milestones"]
            known = set(milestones) | {item["id"] for item in plan["plan"].get("milestones") or []}
            point_milestone = return_point.get("milestone")
            if "milestone" in return_point and _text(point_milestone, "return_point.milestone") not in known:
                raise ValueError(f"Unknown milestone: {point_milestone}")
            if current_milestone is not None:
                values = [current_milestone] if isinstance(current_milestone, str) else current_milestone
                current = list(dict.fromkeys(_strings(values, "current_milestone")))
                if set(current) - known:
                    raise ValueError("current_milestone contains an unknown milestone")
                progress["current"] = {**(progress.get("current") or {}), "milestone": current}
            for key, update in (milestone_updates or {}).items():
                if key not in known:
                    raise ValueError(f"Unknown milestone: {key}")
                if isinstance(update, str):
                    update = {"status": update}
                if not isinstance(update, dict):
                    raise ValueError("Milestone updates must be status strings or mappings")
                state = milestones.get(key) or {}
                record = {**state, **update}
                if state.get("status") == "dropped" and record.get("status") != "dropped":
                    raise ValueError(f"Cannot reactivate a dropped milestone through a checkpoint: {key}")
                _enum(record.get("status"), "milestone status", schema.PLANNED)
                milestones[key] = record
            progress["resume"] = resume = progress.get("resume") or {}
            resume["return_point"] = return_point
            dropped = schema.dropped_checkpoint_milestones(progress)
            if dropped:
                raise ValueError(f"Checkpoint references dropped milestone: {', '.join(sorted(dropped))}")
            if ready_next is not None:
                resume["ready_next"] = _strings(ready_next, "ready_next")
            if blockers is not None:
                progress["blockers"] = blockers
            return self._save_edit(relative, previous, progress, f"Save Learning OS checkpoint for {topic}/{subtopic}",
                                   auto_commit, "progress")

    def _find_or_prepare_evidence(self, suffix, fields, *, conflict_label):
        pattern = re.compile(rf"evi_\d{{8}}T\d{{6}}_{suffix}\.yaml")
        matches = [entry.stem for entry in self._entries("evidence") if pattern.fullmatch(entry.name)]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous {conflict_label}: multiple records ({', '.join(matches)})")
        if matches:
            evidence_id = matches[0]
            existing = self._read_evidence(evidence_id)
            if existing is None or any(existing.get(key) != value for key, value in fields.items()):
                raise ValueError(f"Conflicting {conflict_label} at {evidence_id}")
            return evidence_id, {}
        now = datetime.now(UTC)
        evidence_id = f"evi_{now:%Y%m%dT%H%M%S}_{suffix}"
        relative = f"evidence/{evidence_id}.yaml"
        return evidence_id, {relative: _document("evidence", now, id=evidence_id, observed_at=now.isoformat(), **fields)}

    def record_evidence(self, topic, subtopic, *, summary, kind="learner_explanation",
                        direction="deferred", diagnosticity="low", novelty="low",
                        confidence="low", domain=None, concept=None, capability="explanation",
                        objective=None, assistance=None, attempt_id=None, auto_commit=False):
        """Append an immutable observation with an optional capability target and retry ID."""
        base = self._topic_path(topic)
        unit = self._subtopic_path(topic, subtopic)
        if attempt_id is not None:
            _attempt_id(attempt_id)
            if concept is None and (domain is not None or capability != "explanation"):
                raise ValueError("domain and non-default capability require a concept when attempt_id is supplied")
        if kind == "reinterpretation":
            raise ValueError("Use reinterpret_evidence to link the original observation")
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
            fields = dict(observation=observation, interpretation=interpretation, targets=targets, context=context)
            if attempt_id is not None:
                # Domain-separate attempt hashes from reinterpret_evidence content hashes.
                suffix = sha256(b"record_evidence_attempt\x00" + attempt_id.encode("utf-8")).hexdigest()[:32]
                evidence_id, documents = self._find_or_prepare_evidence(
                    suffix, fields, conflict_label=f"evidence for attempt_id {attempt_id!r}",
                )
                return self._result(documents, f"Record Learning OS evidence for {topic}/{subtopic}", auto_commit,
                                    exclusive_rename=True, evidence_id=evidence_id)
            # Recover only a pending publication with the very same hard link.
            # Identical descriptions of independent attempts normally get distinct IDs.
            for entry in self._path("evidence").glob(".los-evi_*.yaml.tmp-*"):
                match = re.fullmatch(r"\.los-(evi_\d{8}T\d{6}_[a-f0-9]{32})\.yaml\.tmp-[a-z0-9_]+", entry.name)
                if not match:
                    continue
                evidence_id = match[1]
                relative = f"evidence/{evidence_id}.yaml"
                temporary = self._path(f"evidence/{entry.name}")
                path = self._path(relative)
                if not path.is_file() or not path.samefile(temporary):
                    continue
                saved = self._read(relative)
                if any(saved.get(key) != value for key, value in fields.items()):
                    continue
                result = dict(mode="local", runtime_authority="not_checked", yaml_saved=True, recovered=True,
                              evidence_id=evidence_id, changed_paths=[], git_status="unchanged")
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    result.update(cleanup_pending=[relative], cleanup_status="incomplete")
                return result
            now = datetime.now(UTC)
            while True:
                evidence_id = f"evi_{now:%Y%m%dT%H%M%S}_{uuid4().hex}"
                relative = f"evidence/{evidence_id}.yaml"
                documents = {relative: _document("evidence", now, id=evidence_id, observed_at=now.isoformat(), **fields)}
                try:
                    return self._result(documents, f"Record Learning OS evidence for {topic}/{subtopic}", auto_commit,
                                        evidence_id=evidence_id)
                except FileExistsError:
                    if not self._path(relative).exists():
                        raise

    def reinterpret_evidence(self, evidence_id, *, domain, concept, capability, summary, direction,
                             diagnosticity, confidence, auto_commit=False):
        """Append a linked assessment, never another independent performance or implicit claim."""
        target = dict(type="capability", domain=_slug(domain, "domain"), concept=_text(concept, "concept"),
                      capability=_text(capability, "capability"))
        _enum(direction, "direction", schema.EDIR - {"deferred"})
        _enum(confidence, "confidence", schema.CONF)
        _enum(diagnosticity, "diagnosticity", schema.CONF)
        observation = dict(kind="reinterpretation", source_evidence_id=evidence_id, summary=_text(summary, "summary"))
        interpretation = dict(direction=direction, diagnosticity=diagnosticity, confidence=confidence, novelty="low")
        with self._write_lock():
            source = self._read_evidence(evidence_id)
            if source is None or schema.evidence_source_id(source) != evidence_id:
                raise ValueError("Supply the original observation ID, not a missing record or a reinterpretation")
            if source.get("targets") and not schema.targets_capability(source, domain, concept, capability):
                raise ValueError("The original observation does not exactly target this capability")
            scope = source.get("context") or {}
            fields = dict(observation=observation, interpretation=interpretation, targets=[target],
                          context={key: scope[key] for key in ("topic", "subtopic") if key in scope})
            # A lost receipt can be recovered by resubmitting the same scoped interpretation.
            suffix = sha256(json.dumps(fields, sort_keys=True).encode("utf-8")).hexdigest()[:32]
            report_id, documents = self._find_or_prepare_evidence(suffix, fields, conflict_label="interpretation")
            return self._result(documents, "Reinterpret learning evidence", auto_commit, exclusive_rename=True,
                                evidence_id=report_id, source_evidence_id=evidence_id,
                                independent_performance=False, knowledge_updated=False)

    def reconcile_knowledge(self, domain, concept, capability, *, state, confidence, basis_summary,
                            support_evidence_refs=None, challenge_evidence_refs=None,
                            expected_revision: int | None = None, auto_commit=False):
        """Omission is create-only. Editing an existing domain requires its observed revision."""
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
            if previous is not None and expected_revision is None:
                raise ValueError(f"Existing knowledge requires expected_revision. Reload {domain} (revision {revision}).")
            if previous is not None and (type(revision) is not int or revision < 1):
                raise ValueError("Invalid knowledge revision")
            if expected_revision is not None and revision != expected_revision:
                raise ValueError(f"Stale knowledge revision: expected {expected_revision}, found {revision}. Reload {domain}.")
            document = (_document("learner_knowledge", now, domain=domain, concepts={}) if previous is None
                        else _advance(previous, now))
            document["concepts"] = concepts = document.get("concepts") or {}
            concepts[concept] = record = concepts.get(concept) or {}
            record["capabilities"] = claims = record.get("capabilities") or {}
            claim = claims.setdefault(capability, {})
            claim["evidence_refs"] = refs = claim.get("evidence_refs") or {}
            cited = []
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
                    if evidence_id not in previous_ids:
                        if not schema.targets_capability(evidence, domain, concept, capability):
                            raise ValueError(
                                f"Evidence {evidence_id!r} does not exactly target {domain}/{concept}/{capability}"
                            )
                        interpretation = evidence.get("interpretation")
                        direction = interpretation.get("direction") if isinstance(interpretation, dict) else None
                        if direction != side:
                            raise ValueError(f"Evidence {evidence_id!r} direction {direction!r} cannot populate {side}")
                    cited.append(evidence)
            problem = schema.evidence_source_problem(cited, self._read_evidence)
            if problem:
                raise ValueError(problem[1])
            claim.update(state=state, confidence=confidence, basis_summary=basis_summary, updated_at=now.isoformat())
            documents = {relative: document}
            return self._result(documents, f"Reconcile Learning OS knowledge for {domain}", auto_commit,
                                replace=relative if previous is not None else (),
                                revision=document["revision"], knowledge=_json_data(document))

    def remove_knowledge_claim(self, domain, concept, capability, *, expected_revision: int,
                               auto_commit=False):
        """Remove a scoped claim after the caller determines its basis is withdrawn."""
        relative = f"learner/knowledge/{_slug(domain, 'domain')}.yaml"
        concept, capability = _text(concept, "concept"), _text(capability, "capability")
        with self._write_lock():
            previous = self._read(relative)
            _expect_revision(previous, expected_revision, "knowledge")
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
            return self._result(documents, f"Remove Learning OS knowledge claim for {domain}", auto_commit,
                                replace=relative,
                                revision=document["revision"], knowledge=_json_data(document))

    def validate_instance_local(self):
        """Use the Instance validator's content checks with the local Core manifest."""
        scope = dict(mode="local", runtime_authority="not_checked")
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
            return dict(**scope, ok=False, errors=[dict(code="local.validation", message=str(exc))], warnings=[])
        errors = [asdict(finding) for finding in findings if finding.severity == "error"]
        warnings = [asdict(finding) for finding in findings if finding.severity == "warning"]
        return dict(**scope, ok=not errors, errors=errors, warnings=warnings)
