"""V0.4 live resolver and guarded Instance mutation adapter.

The validator remains deterministic and offline. This module performs the
live/materialization duties that intentionally do not belong to it.
"""
from __future__ import annotations

from contextlib import contextmanager

import base64
import errno
import hashlib
import json
import os
import re
import shlex
import subprocess
import threading
import time
import unicodedata
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from io import BytesIO
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Protocol

import yaml
from yaml.events import (
    AliasEvent,
    MappingEndEvent,
    MappingStartEvent,
    ScalarEvent,
    SequenceEndEvent,
    SequenceStartEvent,
)
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from scripts.validate_learning_os import (
    RepositorySnapshot,
    validate_deployment,
    validate_deployment_contract_document,
)

EXACT_COMMIT = re.compile(r"[0-9a-f]{40}")
MAX_TEXT_BLOB_BYTES = 8 * 1024 * 1024
MAX_SNAPSHOT_TREE_ENTRIES = 50_000
MAX_SNAPSHOT_TREE_OBJECTS = 256
MAX_SNAPSHOT_TREE_LIST_BYTES = 16 * 1024 * 1024
MAX_SNAPSHOT_BLOB_BYTES = 64 * 1024 * 1024
MAX_SNAPSHOT_TOTAL_BLOB_BYTES = 256 * 1024 * 1024
MAX_FETCH_OBJECT_BYTES = 320 * 1024 * 1024
MAX_FETCH_STDERR_BYTES = 1024 * 1024
MAX_GIT_METADATA_OBJECT_BYTES = 8 * 1024 * 1024
MAX_TAG_PEEL_DEPTH = 16
MAX_REMOTE_GIT_STREAM_BYTES = 1024 * 1024
MAX_SNAPSHOT_PATH_COMPONENT_BYTES = 255
MAX_SNAPSHOT_PATH_BYTES = 4096
MAX_SNAPSHOT_PATH_DEPTH = 128
MAX_SNAPSHOT_EXPANDED_PATH_BYTES = 16 * 1024 * 1024
FETCH_POLL_SECONDS = 0.02
TREE_BATCH_READ_TIMEOUT_SECONDS = 90
BOUNDED_YAML_MAX_BYTES = 1024 * 1024
BOUNDED_YAML_MAX_NODES = 20000
BOUNDED_YAML_MAX_DEPTH = 64


class ResolutionError(RuntimeError):
    pass


class GuardRejected(RuntimeError):
    pass


class CasConflict(RuntimeError):
    pass


class WriteOutcomeError(RuntimeError):
    """A write cannot be reported as either complete success or retryable CAS.

    Publication knowledge and checkout cleanup are independent. Details remain
    in the trusted provider/operator layer, never the public Host envelope.
    """


class WriteOutcomeUnknown(WriteOutcomeError):
    public_code = "write_outcome_unknown"
    publication_state = "unknown"

    def __init__(self, message: str, *, cleanup_failed: bool = False):
        super().__init__(message)
        self.cleanup_failed = cleanup_failed


class WriteCleanupFailed(WriteOutcomeError):
    public_code = "write_cleanup_failed"
    publication_state = "not_published"
    cleanup_failed = True


class WritePublishedCleanupFailed(WriteOutcomeError):
    public_code = "write_published_cleanup_failed"
    publication_state = "published"
    cleanup_failed = True

    def __init__(self, published_commit: str):
        if not EXACT_COMMIT.fullmatch(published_commit):
            raise ValueError("published commit must be exact")
        super().__init__("Git push was acknowledged but checkout cleanup failed")
        self.published_commit = published_commit


class TransitionRejected(RuntimeError):
    pass


def _preflight_bounded_yaml(content: str, where: str) -> None:
    try:
        encoded = content.encode("utf-8")
    except UnicodeEncodeError:
        raise ResolutionError(f"{where} is not valid UTF-8 text") from None
    if len(encoded) > BOUNDED_YAML_MAX_BYTES:
        raise ResolutionError(f"{where} exceeds the byte limit")

    depth = 0
    nodes = 0
    starts = (MappingStartEvent, SequenceStartEvent)
    ends = (MappingEndEvent, SequenceEndEvent)
    try:
        for event in yaml.parse(content):
            if isinstance(event, AliasEvent) or getattr(
                event, "anchor", None
            ) is not None:
                raise ResolutionError(
                    f"{where} aliases and anchors are not allowed"
                )
            if isinstance(event, starts):
                allowed_tag = (
                    "tag:yaml.org,2002:map"
                    if isinstance(event, MappingStartEvent)
                    else "tag:yaml.org,2002:seq"
                )
                if event.tag not in (None, allowed_tag):
                    raise ResolutionError(
                        f"{where} tagged collections are not allowed"
                    )
                depth += 1
                nodes += 1
                if depth > BOUNDED_YAML_MAX_DEPTH:
                    raise ResolutionError(
                        f"{where} exceeds the nesting-depth limit"
                    )
            elif isinstance(event, ScalarEvent):
                if event.tag not in {
                    None,
                    "tag:yaml.org,2002:null",
                    "tag:yaml.org,2002:bool",
                    "tag:yaml.org,2002:int",
                    "tag:yaml.org,2002:float",
                    "tag:yaml.org,2002:timestamp",
                    "tag:yaml.org,2002:str",
                }:
                    raise ResolutionError(
                        f"{where} tagged scalars are not allowed"
                    )
                nodes += 1
            elif isinstance(event, ends):
                depth = max(0, depth - 1)
            if nodes > BOUNDED_YAML_MAX_NODES:
                raise ResolutionError(f"{where} exceeds the node limit")

        root = yaml.compose(content, Loader=yaml.SafeLoader)
        if root is not None:
            key_loader = yaml.SafeLoader("")
            try:
                def reject_duplicate_keys(node) -> None:
                    if isinstance(node, MappingNode):
                        seen = set()
                        for key_node, value_node in node.value:
                            if not isinstance(key_node, ScalarNode):
                                raise ResolutionError(
                                    f"{where} mapping keys must be scalars"
                                )
                            try:
                                key = key_loader.construct_object(key_node, deep=True)
                            except (ValueError, OverflowError, AttributeError,
                                    KeyError, IndexError) as exc:
                                # SafeLoader scalar constructors use built-in
                                # exceptions for malformed tagged/scalar keys.
                                raise ResolutionError(
                                    f"{where} has a malformed YAML key: {exc.__class__.__name__}"
                                ) from None
                            if key in seen:
                                raise ResolutionError(
                                    f"{where} contains a duplicate mapping key"
                                )
                            seen.add(key)
                            reject_duplicate_keys(value_node)
                    elif isinstance(node, SequenceNode):
                        for item in node.value:
                            reject_duplicate_keys(item)
                reject_duplicate_keys(root)
            finally:
                key_loader.dispose()
    except yaml.YAMLError as exc:
        raise ResolutionError(
            f"{where} preflight failed: {exc.__class__.__name__}"
        ) from None


def _load_bounded_yaml(text: str, where: str) -> object:
    """Parse bounded YAML, classifying scalar-construction failures as input errors."""
    _preflight_bounded_yaml(text, where)
    try:
        return yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, OverflowError, AttributeError,
            KeyError, IndexError) as exc:
        # Only SafeLoader runs in this catch: provider I/O and host bugs must
        # remain operator exceptions rather than becoming input rejections.
        raise ResolutionError(
            f"{where} is malformed YAML: {exc.__class__.__name__}"
        ) from None


@dataclass(frozen=True)
class MaterializedRepository:
    root: Path
    repository_id: int
    commit_sha: str
    full_name: str = ""
    blob_shas: tuple[tuple[str, str], ...] | None = None
    paths: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SessionDeploymentContext:
    deployment_id: str
    epoch: int
    core_repository_id: int
    core_commit: str
    instance_repository_id: int
    runtime_control_repository_id: int
    runtime_control_ref: str
    contract_path: str


@dataclass
class ResolvedDeployment:
    context: SessionDeploymentContext
    control: MaterializedRepository
    core: MaterializedRepository
    instance: MaterializedRepository


class RepositoryProvider(Protocol):
    def resolve_ref(self, repository_id: int, ref: str) -> str: ...
    def materialize(self, repository_id: int, ref: str) -> MaterializedRepository: ...
    def read_materialized_text(
        self, snapshot: MaterializedRepository, path: str
    ) -> tuple[str, str]: ...
    def read_text(self, repository_id: int, ref: str, path: str) -> tuple[str, str, str]: ...
    def update_text(
        self,
        repository_id: int,
        branch: str,
        path: str,
        content: str,
        expected_blob_sha: str,
        message: str,
        expected_ref_sha: str | None = None,
    ) -> str: ...
    def create_text(
        self,
        repository_id: int,
        branch: str,
        path: str,
        content: str,
        message: str,
        expected_ref_sha: str | None = None,
    ) -> str: ...
    def release_materialization(
        self, snapshot: MaterializedRepository
    ) -> None: ...


def _positive_id(value: object, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ResolutionError(f"{where} must be a positive numeric repository ID")
    return value


def _nonempty(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ResolutionError(f"{where} must be a non-empty string")
    return value


def load_locator(source: str | Path | dict) -> dict:
    if isinstance(source, dict):
        data = source
    else:
        try:
            data = yaml.safe_load(Path(source).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise ResolutionError(f"trusted locator is unreadable: {exc.__class__.__name__}") from None
    allowed_top = {"schema_version", "document_type", "runtime_control", "instance"}
    if not isinstance(data, dict) or set(data) - allowed_top:
        raise ResolutionError("trusted locator contains unknown top-level fields")
    if not {"runtime_control", "instance"} <= set(data):
        raise ResolutionError("trusted locator requires runtime_control and instance")
    if data.get("schema_version", "0.4") != "0.4":
        raise ResolutionError("trusted locator schema_version must be '0.4'")
    if data.get("document_type", "trusted_locator") != "trusted_locator":
        raise ResolutionError("trusted locator document_type must be trusted_locator")
    rc, inst = data["runtime_control"], data["instance"]
    if not isinstance(rc, dict) or not isinstance(inst, dict):
        raise ResolutionError("trusted locator sections must be mappings")
    rc_allowed = {"repository_id", "repository", "canonical_ref", "contract_path"}
    inst_allowed = {"repository_id", "repository", "canonical_ref"}
    if set(rc) - rc_allowed or set(inst) - inst_allowed:
        raise ResolutionError("trusted locator contains unknown fields")
    return {
        "runtime_control": {
            **rc,
            "repository_id": _positive_id(rc.get("repository_id"), "runtime_control.repository_id"),
            "canonical_ref": _nonempty(rc.get("canonical_ref", "main"), "runtime_control.canonical_ref"),
            "contract_path": _nonempty(rc.get("contract_path", "deployment.yaml"), "runtime_control.contract_path"),
        },
        "instance": {
            **inst,
            "repository_id": _positive_id(inst.get("repository_id"), "instance.repository_id"),
            "canonical_ref": _nonempty(inst.get("canonical_ref", "main"), "instance.canonical_ref"),
        },
    }


def _load_contract(text: str) -> dict:
    data = _load_bounded_yaml(text, "Runtime-Control contract")
    if not isinstance(data, dict):
        raise ResolutionError("Runtime-Control contract must be a mapping")
    deployment, core = data.get("deployment"), data.get("core")
    if not isinstance(deployment, dict) or not isinstance(core, dict):
        raise ResolutionError("Runtime-Control deployment/core sections must be mappings")
    return data


def validate_initial_cutover(contract: dict) -> None:
    """Validate the unique LEGACY -> SPLIT semantic cutover contract."""
    dep = contract.get("deployment") if isinstance(contract, dict) else None
    core = contract.get("core") if isinstance(contract, dict) else None
    if not isinstance(dep, dict) or not isinstance(core, dict):
        raise TransitionRejected("initial cutover contract is malformed")
    if dep.get("topology") != "split" or dep.get("write_state") != "frozen":
        raise TransitionRejected("initial split cutover must publish frozen")
    if dep.get("epoch") != 1:
        raise TransitionRejected("initial split cutover epoch must be 1")
    if not isinstance(core.get("repository_id"), int) or not EXACT_COMMIT.fullmatch(str(core.get("commit", ""))):
        raise TransitionRejected("initial split cutover requires an exact Core identity and pin")


def validate_deployment_transition(previous: dict, current: dict) -> None:
    """Validate one Runtime-Control transition independently of snapshots."""
    try:
        pdep, pcore = previous["deployment"], previous["core"]
        cdep, ccore = current["deployment"], current["core"]
    except (KeyError, TypeError):
        raise TransitionRejected("transition contracts are malformed") from None
    if pdep.get("id") != cdep.get("id"):
        raise TransitionRejected("deployment id is immutable")
    if pdep.get("topology") != "split" or cdep.get("topology") != "split":
        raise TransitionRejected("Runtime-Control history is split-only")
    if pcore.get("repository_id") != ccore.get("repository_id"):
        raise TransitionRejected("Core repository identity is immutable within a deployment")
    pe, ce = pdep.get("epoch"), cdep.get("epoch")
    if not isinstance(pe, int) or not isinstance(ce, int) or ce < pe:
        raise TransitionRejected("deployment epoch must never decrease")
    pin_changed = pcore.get("commit") != ccore.get("commit")
    if pin_changed:
        if pdep.get("write_state") != "frozen" or cdep.get("write_state") != "frozen":
            raise TransitionRejected("Core promotion requires frozen -> frozen")
        if ce != pe + 1:
            raise TransitionRejected("Core promotion must increment epoch exactly once")
        if not EXACT_COMMIT.fullmatch(str(ccore.get("commit", ""))):
            raise TransitionRejected("promoted Core pin must be exact")
    elif ce != pe:
        raise TransitionRejected("epoch changes only with an exact Core promotion")
    allowed_states = {("active", "frozen"), ("frozen", "active"),
                      ("active", "active"), ("frozen", "frozen")}
    if (pdep.get("write_state"), cdep.get("write_state")) not in allowed_states:
        raise TransitionRejected("invalid write-state transition")


def pointer_rollback_allowed(*, post_cutover_instance_mutated: bool) -> bool:
    return not post_cutover_instance_mutated


class DeploymentResolver:
    def __init__(self, provider: RepositoryProvider):
        self.provider = provider

    def resolve(self, locator_source: str | Path | dict) -> ResolvedDeployment:
        locator = load_locator(locator_source)
        rc, inst = locator["runtime_control"], locator["instance"]
        snapshots: list[MaterializedRepository] = []
        try:
            control = self.provider.materialize(
                rc["repository_id"], rc["canonical_ref"]
            )
            snapshots.append(control)
            if control.repository_id != rc["repository_id"]:
                raise ResolutionError(
                    "resolved Runtime-Control repository ID mismatch"
                )
            contract_text, _, contract_commit = self.provider.read_text(
                rc["repository_id"],
                control.commit_sha,
                rc["contract_path"],
            )
            if contract_commit != control.commit_sha:
                raise ResolutionError(
                    "Runtime-Control contract provenance changed during bootstrap"
                )
            contract = _load_contract(contract_text)
            core_block = contract["core"]
            core_id = _positive_id(
                core_block.get("repository_id"), "core.repository_id"
            )
            core_commit = _nonempty(
                core_block.get("commit"), "core.commit"
            )
            if not EXACT_COMMIT.fullmatch(core_commit):
                raise ResolutionError(
                    "core.commit must be an exact 40-lowercase-hex commit"
                )
            core = self.provider.materialize(core_id, core_commit)
            snapshots.append(core)
            if (
                core.repository_id != core_id
                or core.commit_sha != core_commit
            ):
                raise ResolutionError(
                    "resolved Core provenance does not match the exact "
                    "deployment pin"
                )
            instance = self.provider.materialize(
                inst["repository_id"], inst["canonical_ref"]
            )
            snapshots.append(instance)
            if instance.repository_id != inst["repository_id"]:
                raise ResolutionError(
                    "resolved Instance repository ID mismatch"
                )
            findings = validate_deployment(
                RepositorySnapshot(
                    control.root, control.repository_id, control.commit_sha
                ),
                RepositorySnapshot(
                    core.root, core.repository_id, core.commit_sha
                ),
                RepositorySnapshot(
                    instance.root,
                    instance.repository_id,
                    instance.commit_sha,
                ),
                locator,
            )
            errors = [
                finding.render()
                for finding in findings
                if finding.severity == "error"
            ]
            if errors:
                raise ResolutionError(
                    "deployment validation failed:\n" + "\n".join(errors)
                )
            dep = contract["deployment"]
            epoch = dep.get("epoch")
            if (
                not isinstance(epoch, int)
                or isinstance(epoch, bool)
                or epoch < 1
            ):
                raise ResolutionError(
                    "deployment.epoch must be a positive integer"
                )
            context = SessionDeploymentContext(
                deployment_id=_nonempty(
                    dep.get("id"), "deployment.id"
                ),
                epoch=epoch,
                core_repository_id=core_id,
                core_commit=core_commit,
                instance_repository_id=inst["repository_id"],
                runtime_control_repository_id=rc["repository_id"],
                runtime_control_ref=rc["canonical_ref"],
                contract_path=rc["contract_path"],
            )
            return ResolvedDeployment(context, control, core, instance)
        except Exception as exc:
            for snapshot in reversed(snapshots):
                try:
                    self.provider.release_materialization(snapshot)
                except Exception as cleanup_exc:
                    exc.add_note(
                        f"materialization cleanup failed for {snapshot.repository_id}: {cleanup_exc}"
                    )
            raise


@dataclass(frozen=True)
class DeploymentGuardSnapshot:
    contract: dict
    control_head: str


class DeploymentGuard:
    def __init__(self, provider: RepositoryProvider):
        self.provider = provider

    def snapshot(
        self,
        session: SessionDeploymentContext,
        *,
        require_active: bool = True,
    ) -> DeploymentGuardSnapshot:
        try:
            text, _, control_head = self.provider.read_text(
                session.runtime_control_repository_id,
                session.runtime_control_ref,
                session.contract_path,
            )
            contract = _load_contract(text)
        except (ResolutionError, OSError, RuntimeError) as exc:
            raise GuardRejected(f"Runtime-Control fresh-read failed closed: {exc}") from None
        findings = validate_deployment_contract_document(
            contract,
            path=session.contract_path,
            raw_text=text,
        )
        errors = [
            finding for finding in findings
            if finding.severity == "error"
        ]
        if errors:
            codes = ", ".join(
                sorted({finding.code for finding in errors})
            )
            raise GuardRejected(
                "Runtime-Control contract failed canonical validation: "
                + codes
            )
        dep, core = contract["deployment"], contract["core"]
        write_state = dep["write_state"]
        if require_active and write_state != "active":
            raise GuardRejected("deployment is not active")
        for ok, message in (
            (dep.get("id") == session.deployment_id, "deployment id changed"),
            (dep.get("epoch") == session.epoch, "deployment epoch changed"),
            (core.get("repository_id") == session.core_repository_id, "Core repository changed"),
            (core.get("commit") == session.core_commit, "Core commit changed"),
        ):
            if not ok:
                raise GuardRejected(message)
        return DeploymentGuardSnapshot(contract, control_head)

    def assert_snapshot_current(
        self,
        session: SessionDeploymentContext,
        snapshot: DeploymentGuardSnapshot,
        *,
        require_active: bool = True,
    ) -> None:
        try:
            current_head = self.provider.resolve_ref(
                session.runtime_control_repository_id,
                session.runtime_control_ref,
            )
        except (ResolutionError, OSError, RuntimeError) as exc:
            raise GuardRejected(
                f"Runtime-Control authority-head recheck failed closed: {exc}"
            ) from None
        if current_head == snapshot.control_head:
            return
        # Drift is exceptional. Re-read only on drift so callers preserve the
        # existing semantic error (epoch/Core/write-state) when applicable.
        self.check(session, require_active=require_active)
        raise GuardRejected(
            "Runtime-Control authority head changed during operation"
        )

    def check(
        self,
        session: SessionDeploymentContext,
        *,
        require_active: bool = True,
    ) -> dict:
        return self.snapshot(
            session, require_active=require_active
        ).contract

    def guarded_update(
        self,
        session: SessionDeploymentContext,
        *,
        branch: str,
        path: str,
        content: str,
        expected_blob_sha: str,
        message: str,
        expected_generation: int | None = None,
        generation_reader: Callable[[], int] | None = None,
        expected_ref_sha: str | None = None,
    ) -> str:
        self.check(session)
        if expected_generation is not None:
            if generation_reader is None:
                raise GuardRejected("generation guard input is missing")
            if generation_reader() != expected_generation:
                raise GuardRejected("semantic generation changed")
        if expected_ref_sha is None:
            return self.provider.update_text(
                session.instance_repository_id, branch, path, content,
                expected_blob_sha, message,
            )
        return self.provider.update_text(
            session.instance_repository_id, branch, path, content,
            expected_blob_sha, message,
            expected_ref_sha=expected_ref_sha,
        )



@dataclass(frozen=True)
class GitRepositoryBinding:
    """Host-trusted numeric repository identity bound to one Git remote."""

    repository_id: int
    remote: str
    full_name: str = ""
    writable: bool = False
    ssh_auth_sock: str | None = None
    ssh_known_hosts_file: str | None = None


class GitCliProvider:
    """Git transport provider for host-bound runtimes (for example SSH deploy keys).

    Numeric repository identity comes from the host-trusted binding supplied by
    the caller. The remote/name is navigation/capability routing only and is
    never promoted into security identity.
    """

    def __init__(
        self,
        bindings: list[GitRepositoryBinding] | tuple[GitRepositoryBinding, ...],
        *,
        git_env: dict[str, str] | None = None,
    ):
        self.bindings: dict[int, GitRepositoryBinding] = {}
        for binding in bindings:
            repository_id = _positive_id(binding.repository_id, "binding.repository_id")
            if repository_id in self.bindings:
                raise ResolutionError("duplicate Git repository binding")
            remote = _nonempty(binding.remote, "binding.remote")
            if remote.startswith("-") or any(char in remote for char in "\x00\r\n"):
                raise ResolutionError("Git repository remote is unsafe")
            if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*::", remote):
                raise ResolutionError(
                    "Git explicit remote-helper syntax is unsupported"
                )
            if "://" in remote:
                parsed_remote = urllib.parse.urlsplit(remote)
                if parsed_remote.scheme.lower() in {"http", "https"} and (
                    parsed_remote.username is not None
                    or parsed_remote.password is not None
                    or bool(parsed_remote.query)
                    or bool(parsed_remote.fragment)
                ):
                    raise ResolutionError(
                        "Git HTTP(S) remote must not embed credentials "
                        "or opaque URL parameters"
                    )
            if re.match(r"^[A-Za-z]:[^/\\]", remote):
                raise ResolutionError("drive-relative Git repository remote is unsafe")
            root_relative = (
                (remote.startswith("\\") and not remote.startswith("\\\\"))
                or (remote.startswith("/") and not remote.startswith("//"))
            )
            if root_relative:
                raise ResolutionError(
                    "root-relative Git repository remote is unsafe"
                )
            if (
                "://" not in remote
                and not re.match(r"^[^/\\]+:.+", remote)
                and not os.path.isabs(remote)
            ):
                remote = os.path.abspath(remote)
            if not isinstance(binding.writable, bool):
                raise ResolutionError("binding.writable must be a boolean")
            ssh_auth_sock = None
            if binding.ssh_auth_sock is not None:
                ssh_auth_sock = _nonempty(
                    binding.ssh_auth_sock, "binding.ssh_auth_sock"
                )
                if not self._absolute_host_path(ssh_auth_sock):
                    raise ResolutionError(
                        "binding.ssh_auth_sock must be an absolute host path"
                    )
            ssh_known_hosts_file = None
            if binding.ssh_known_hosts_file is not None:
                known_hosts_input = _nonempty(
                    binding.ssh_known_hosts_file,
                    "binding.ssh_known_hosts_file",
                )
                ssh_known_hosts_file = self._normalize_known_hosts_path(
                    known_hosts_input
                )
            self.bindings[repository_id] = GitRepositoryBinding(
                repository_id=repository_id,
                remote=remote,
                full_name=str(binding.full_name or ""),
                writable=binding.writable is True,
                ssh_auth_sock=ssh_auth_sock,
                ssh_known_hosts_file=ssh_known_hosts_file,
            )
        if not self.bindings:
            raise ResolutionError("at least one Git repository binding is required")
        self.git_env = dict(git_env or {})
        blocked_transport_env = {
            "GIT_SSH", "GIT_SSH_COMMAND", "GIT_SSH_VARIANT",
            "SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_ASKPASS",
            "HOME", "USERPROFILE", "XDG_CONFIG_HOME", "CURL_HOME",
        }
        git_env_keys = {key.upper() for key in self.git_env}
        if blocked_transport_env.intersection(git_env_keys) or any(
            key.startswith("GIT_") for key in git_env_keys
        ):
            raise ResolutionError(
                "Git environment attempts to override repository/config/SSH isolation"
            )
        self._isolated_home = tempfile.TemporaryDirectory(
            prefix="learning-os-git-home-"
        )
        self._empty_git_template = tempfile.TemporaryDirectory(
            prefix="learning-os-git-template-"
        )
        self._tempdirs: list[tempfile.TemporaryDirectory] = []
        self._tempdirs_lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        first_error = None
        with self._tempdirs_lock:
            if self._closed:
                return
            self._closed = True
            while self._tempdirs:
                tempdir = self._tempdirs.pop()
                try:
                    tempdir.cleanup()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        for tempdir in (self._empty_git_template, self._isolated_home):
            try:
                tempdir.cleanup()
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise ResolutionError("repository provider cleanup failed") from first_error

    def release_materialization(
        self, snapshot: MaterializedRepository
    ) -> None:
        target = snapshot.root.resolve()
        owned = None
        with self._tempdirs_lock:
            for tempdir in self._tempdirs:
                if Path(tempdir.name).resolve() == target:
                    owned = tempdir
                    self._tempdirs.remove(tempdir)
                    break
        if owned is not None:
            owned.cleanup()

    @staticmethod
    def _absolute_host_path(value: str) -> bool:
        return (
            value.startswith("\\\\")
            or value.startswith("//")
            or bool(re.match(r"^[A-Za-z]:[/\\]", value))
        )

    @classmethod
    def _normalize_known_hosts_path(cls, value: str) -> str:
        def validate(candidate: str) -> None:
            if any(char.isspace() for char in candidate):
                raise ResolutionError(
                    "binding.ssh_known_hosts_file must not contain whitespace"
                )
            if (
                chr(92) in candidate
                or any(token in candidate for token in ("%", "$", "'", '"'))
            ):
                raise ResolutionError(
                    "binding.ssh_known_hosts_file must not contain OpenSSH "
                    "tokens or escapes"
                )

        validate(value)
        if not cls._absolute_host_path(value):
            raise ResolutionError(
                "binding.ssh_known_hosts_file must be an absolute host path"
            )
        normalized = os.path.abspath(value).replace(chr(92), "/")
        if not cls._absolute_host_path(normalized):
            raise ResolutionError(
                "binding.ssh_known_hosts_file normalization is not absolute"
            )
        validate(normalized)
        return normalized

    @staticmethod
    def _fetch_process_kwargs() -> dict[str, object]:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}

    @staticmethod
    def _cleanup_checkout_tempdir(
        tempdir: tempfile.TemporaryDirectory,
        *,
        attempts: int = 5,
        retry_delay: float = 0.05,
    ) -> None:
        """Clean a transient Git checkout without hiding persistent failures.

        A successful Git fetch may briefly leave auto-maintenance/object-info
        activity racing with TemporaryDirectory cleanup on some hosts. Fetches
        disable auto-maintenance explicitly, and this bounded ENOTEMPTY retry
        covers any final transient filesystem lag without weakening fail-closed
        cleanup semantics.
        """
        for attempt in range(attempts):
            try:
                tempdir.cleanup()
                return
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY or attempt + 1 >= attempts:
                    raise
                time.sleep(retry_delay * (attempt + 1))

    @staticmethod
    def _windows_descendant_pids(root_pid: int) -> tuple[int, ...]:
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260),
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateToolhelp32Snapshot.argtypes = [
                wintypes.DWORD, wintypes.DWORD
            ]
            kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            kernel32.Process32FirstW.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)
            ]
            kernel32.Process32FirstW.restype = wintypes.BOOL
            kernel32.Process32NextW.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)
            ]
            kernel32.Process32NextW.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
            invalid = ctypes.c_void_p(-1).value
            if snapshot == invalid:
                return ()
            pairs: list[tuple[int, int]] = []
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            try:
                if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                    while True:
                        pairs.append((
                            int(entry.th32ProcessID),
                            int(entry.th32ParentProcessID),
                        ))
                        if not kernel32.Process32NextW(
                            snapshot, ctypes.byref(entry)
                        ):
                            break
            finally:
                kernel32.CloseHandle(snapshot)
        except (AttributeError, OSError, ValueError):
            return ()

        descendants: list[int] = []
        frontier = {root_pid}
        seen = {root_pid}
        while frontier:
            next_frontier = {
                pid for pid, parent in pairs
                if parent in frontier
                and pid not in seen
                and pid not in {0, os.getpid()}
            }
            if not next_frontier:
                break
            descendants.extend(sorted(next_frontier))
            seen.update(next_frontier)
            frontier = next_frontier
        return tuple(descendants)

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen) -> None:
        leader_running = process.poll() is None
        descendants = GitCliProvider._windows_descendant_pids(process.pid)
        targets = (process.pid, *reversed(descendants))
        for pid in targets:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                continue
        if leader_running and process.poll() is None:
            process.kill()
        if process.poll() is None:
            try:
                process.wait(timeout=10)
            except subprocess.SubprocessError:
                process.kill()
                process.wait()

    def _binding(self, repository_id: int) -> GitRepositoryBinding:
        repository_id = _positive_id(repository_id, "repository_id")
        try:
            return self.bindings[repository_id]
        except KeyError:
            raise ResolutionError(
                "repository ID is absent from host-trusted Git bindings"
            ) from None

    def _isolated_ssh_command(
        self, binding: GitRepositoryBinding | None = None
    ) -> str:
        args = [
            "ssh",
            "-F", os.devnull,
            "-o", "BatchMode=yes",
            "-o", "IdentityFile=none",
            "-o", "IdentitiesOnly=no",
            "-o", "PreferredAuthentications=publickey",
            "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no",
        ]
        known_hosts = (
            None if binding is None else binding.ssh_known_hosts_file
        )
        args.extend([
            "-o", "StrictHostKeyChecking=yes",
            "-o", "GlobalKnownHostsFile=none",
            "-o", (
                f"UserKnownHostsFile={known_hosts}"
                if known_hosts is not None
                else "UserKnownHostsFile=none"
            ),
        ])
        return " ".join(shlex.quote(arg) for arg in args)

    def _env(
        self, binding: GitRepositoryBinding | None = None
    ) -> dict[str, str]:
        blocked_ambient = {
            "SSH_AUTH_SOCK", "SSH_AGENT_PID", "SSH_ASKPASS",
            "HOME", "USERPROFILE", "XDG_CONFIG_HOME", "CURL_HOME",
        }
        env = {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith("GIT_")
            and key.upper() not in blocked_ambient
        }
        env.update(self.git_env)
        if binding is not None and binding.ssh_auth_sock is not None:
            env["SSH_AUTH_SOCK"] = binding.ssh_auth_sock
        isolated_home = self._isolated_home.name
        env.update({
            "HOME": isolated_home,
            "USERPROFILE": isolated_home,
            "XDG_CONFIG_HOME": isolated_home,
            "CURL_HOME": isolated_home,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_SSH_VARIANT": "ssh",
            "GIT_SSH_COMMAND": self._isolated_ssh_command(binding),
            "SSH_ASKPASS_REQUIRE": "never",
        })
        return env

    def _run_remote_git_bounded(
        self,
        args: tuple[str, ...],
        *,
        cwd: Path | None,
        env: dict[str, str],
        timeout: int,
        cas: bool,
    ) -> bytes:
        try:
            process = subprocess.Popen(
                ["git", *args],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **self._fetch_process_kwargs(),
            )
        except OSError:
            if cas:
                raise CasConflict(
                    "Git transport failed during compare-and-swap"
                ) from None
            raise ResolutionError("Git remote transport failed") from None

        stdout_buffer = bytearray()
        stderr_buffer = bytearray()
        overflow = threading.Event()

        def drain(stream, buffer: bytearray) -> None:
            if stream is None:
                return
            while True:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    break
                remaining = MAX_REMOTE_GIT_STREAM_BYTES - len(buffer)
                if remaining > 0:
                    buffer.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    overflow.set()

        stdout_thread = threading.Thread(
            target=drain, args=(process.stdout, stdout_buffer),
            name="learning-os-git-remote-stdout", daemon=True,
        )
        stderr_thread = threading.Thread(
            target=drain, args=(process.stderr, stderr_buffer),
            name="learning-os-git-remote-stderr", daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()

        deadline = time.monotonic() + timeout
        timed_out = False
        while process.poll() is None:
            if overflow.is_set():
                self._terminate_process_tree(process)
                break
            if time.monotonic() > deadline:
                timed_out = True
                self._terminate_process_tree(process)
                break
            time.sleep(FETCH_POLL_SECONDS)

        if process.poll() is None:
            process.wait()
        stdout_thread.join(timeout=10)
        stderr_thread.join(timeout=10)
        if stdout_thread.is_alive() or stderr_thread.is_alive():
            self._terminate_process_tree(process)
            if cas:
                raise CasConflict(
                    "Git remote compare-and-swap output did not drain"
                )
            raise ResolutionError("Git remote output did not drain")
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()

        if overflow.is_set():
            if cas:
                raise CasConflict(
                    "Git remote compare-and-swap output exceeded Runtime budget"
                )
            raise ResolutionError("Git remote output exceeded Runtime budget")
        if timed_out:
            if cas:
                raise CasConflict(
                    "Git transport timed out during compare-and-swap"
                )
            raise ResolutionError("Git remote transport timed out")
        if process.returncode:
            if cas:
                raise CasConflict(
                    "Git rejected compare-and-swap update"
                ) from None
            raise ResolutionError("Git transport or ref resolution failed")
        return bytes(stdout_buffer)

    def _run_git(
        self,
        args: tuple[str, ...],
        *,
        cwd: Path | None = None,
        input_bytes: bytes | None = None,
        cas: bool = False,
        timeout: int = 90,
        binding: GitRepositoryBinding | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> bytes:
        env = self._env(binding)
        if extra_env:
            env.update(extra_env)
        if cwd is None:
            # Ref checks and other context-free commands must not inspect the
            # caller's checkout or inherit its local configuration. The owned
            # home is empty; its parent is also excluded from Git discovery.
            cwd = Path(self._isolated_home.name).resolve()
            env["GIT_CEILING_DIRECTORIES"] = str(cwd.parent)
        if binding is not None:
            if input_bytes is not None:
                if cas:
                    raise CasConflict(
                        "Git remote compare-and-swap stdin is unsupported"
                    )
                raise ResolutionError("Git remote stdin is unsupported")
            return self._run_remote_git_bounded(
                args, cwd=cwd, env=env, timeout=timeout, cas=cas
            )
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=cwd,
                env=env,
                input=input_bytes,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            if cas:
                raise CasConflict(
                    "Git transport failed during compare-and-swap"
                ) from None
            raise ResolutionError("Git transport failed") from None
        if result.returncode:
            if cas:
                raise CasConflict("Git rejected compare-and-swap update") from None
            raise ResolutionError("Git transport or ref resolution failed")
        return result.stdout

    def _git(
        self,
        *args: str,
        cwd: Path | None = None,
        cas: bool = False,
        binding: GitRepositoryBinding | None = None,
    ) -> str:
        return self._run_git(
            tuple(args), cwd=cwd, cas=cas, binding=binding
        ).decode("utf-8", errors="replace").strip()

    def _git_bytes(
        self,
        *args: str,
        cwd: Path | None = None,
        cas: bool = False,
        input_bytes: bytes | None = None,
        binding: GitRepositoryBinding | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> bytes:
        return self._run_git(
            tuple(args), cwd=cwd, cas=cas, input_bytes=input_bytes,
            binding=binding, extra_env=extra_env,
        )

    def _materialize_blobs(
        self,
        repo: Path,
        entries: list[tuple[str, str, str]],
        snapshot: Path,
    ) -> None:
        env = self._env()
        env["GIT_NO_LAZY_FETCH"] = "1"
        try:
            process = subprocess.Popen(
                ["git", "cat-file", "--batch"],
                cwd=repo,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                **self._fetch_process_kwargs(),
            )
        except OSError:
            raise ResolutionError("Git blob materialization failed") from None

        try:
            if process.stdin is None or process.stdout is None:
                raise ResolutionError("Git blob materialization failed")
            for path, sha, mode in entries:
                output = snapshot.joinpath(*PurePosixPath(path).parts)
                output.parent.mkdir(parents=True, exist_ok=True)
                if output.exists():
                    raise ResolutionError(
                        "materialized Git path aliases an existing snapshot entry"
                    )

                process.stdin.write((sha + "\n").encode("ascii"))
                process.stdin.flush()
                header = process.stdout.readline().rstrip(b"\n")
                parts = header.split()
                if len(parts) != 3:
                    raise ResolutionError("Git blob materialization failed")
                try:
                    reported_sha = parts[0].decode("ascii")
                    object_type = parts[1].decode("ascii")
                    size_text = parts[2].decode("ascii")
                except UnicodeDecodeError:
                    raise ResolutionError(
                        "Git blob materialization failed"
                    ) from None
                if (
                    reported_sha != sha
                    or object_type != "blob"
                    or not size_text.isdigit()
                ):
                    raise ResolutionError("Git blob materialization failed")
                size = int(size_text)
                if size > MAX_SNAPSHOT_BLOB_BYTES:
                    raise ResolutionError(
                        "Git snapshot blob exceeds Runtime size budget"
                    )

                try:
                    with output.open("xb") as handle:
                        remaining = size
                        while remaining:
                            chunk = process.stdout.read(
                                min(64 * 1024, remaining)
                            )
                            if not chunk:
                                raise ResolutionError(
                                    "Git blob materialization failed"
                                )
                            handle.write(chunk)
                            remaining -= len(chunk)
                except FileExistsError:
                    raise ResolutionError(
                        "materialized Git path aliases an existing snapshot entry"
                    ) from None
                if process.stdout.read(1) != b"\n":
                    raise ResolutionError("Git blob materialization failed")
                if not output.is_file():
                    raise ResolutionError(
                        "materialized Git tree entry is not a regular file"
                    )
                try:
                    output.chmod(0o755 if mode == "100755" else 0o644)
                except OSError:
                    pass

            process.stdin.close()
            process.wait(timeout=90)
            if process.returncode:
                raise ResolutionError("Git blob materialization failed")
        except (OSError, subprocess.SubprocessError):
            raise ResolutionError("Git blob materialization failed") from None
        finally:
            if process.stdin is not None and not process.stdin.closed:
                process.stdin.close()
            if process.poll() is None:
                self._terminate_process_tree(process)
            if process.stdout is not None:
                process.stdout.close()

    @staticmethod
    def _windows_reserved_component(part: str) -> bool:
        normalized = part.rstrip(" .")
        stem = normalized.split(".", 1)[0].rstrip(" ").casefold()
        if stem in {"con", "prn", "aux", "nul", "conin$", "conout$"}:
            return True
        if re.fullmatch(r"(?:com|lpt)[1-9\u00b9\u00b2\u00b3]", stem):
            return True
        return bool(
            re.fullmatch(r"[^. ]{1,6}~[0-9]+(?:\.[^. ]{0,3})?", normalized)
        )

    @staticmethod
    def _git_sentinel_component(part: str) -> bool:
        normalized = unicodedata.normalize("NFC", part)
        return (
            normalized.casefold() == ".git"
            or unicodedata.normalize("NFC", normalized.upper()) == ".GIT"
        )

    @classmethod
    def _safe_path(cls, path: str) -> PurePosixPath:
        pure = PurePosixPath(path)
        if (
            not path
            or "\\" in path
            or pure.is_absolute()
            or ".." in pure.parts
            or any(cls._git_sentinel_component(part) for part in pure.parts)
            or any(part.endswith((" ", ".")) for part in pure.parts)
            or any(cls._windows_reserved_component(part) for part in pure.parts)
            or any(
                any(ord(char) < 32 or char in '<>"|?*' for char in part)
                for part in pure.parts
            )
            or ":" in path
            or pure.as_posix() != path
        ):
            raise ResolutionError("repository path is unsafe")
        return pure

    @classmethod
    def _decode_tree_object_record(
        cls, record: bytes
    ) -> tuple[str, str, str, str]:
        try:
            header, raw_path = record.split(b"\t", 1)
            mode_raw, type_raw, sha_raw = header.split(b" ", 2)
            mode = mode_raw.decode("ascii")
            object_type = type_raw.decode("ascii")
            sha = sha_raw.decode("ascii")
            path = raw_path.decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            raise ResolutionError("Git tree contains an undecodable entry") from None
        if not EXACT_COMMIT.fullmatch(sha):
            raise ResolutionError("Git tree returned a non-exact object identity")
        if object_type == "tree":
            if mode != "040000":
                raise ResolutionError("Git tree contains an unsupported tree entry")
        elif object_type == "blob":
            if mode not in {"100644", "100755"}:
                raise ResolutionError(
                    "Git tree contains an unsupported non-regular entry"
                )
        else:
            raise ResolutionError(
                "Git tree contains an unsupported non-regular entry"
            )
        cls._safe_path(path)
        return path, sha, mode, object_type

    @classmethod
    def _decode_tree_record(cls, record: bytes) -> tuple[str, str, str]:
        path, sha, mode, object_type = cls._decode_tree_object_record(record)
        if object_type != "blob":
            raise ResolutionError(
                "Git tree contains an unsupported non-regular entry"
            )
        return path, sha, mode

    @staticmethod
    def _parse_object_header(sha: str, header: bytes) -> tuple[str, int]:
        try:
            parts = header.decode("ascii").split()
        except UnicodeDecodeError:
            raise ResolutionError("Git object header is invalid") from None
        if (len(header) > 128 or not header.endswith(b"\n") or len(parts) != 3
                or parts[0] != sha or not parts[2].isdigit()):
            raise ResolutionError("Git object header is invalid")
        object_type, size = parts[1], int(parts[2])
        if (object_type in {"commit", "tag", "tree"}
                and size > MAX_GIT_METADATA_OBJECT_BYTES):
            raise ResolutionError("Git metadata object exceeds Runtime expanded-size budget")
        return object_type, size

    def _object_headers(self, repo: Path, identities: list[str]) -> list[tuple[str, int]]:
        if any(not EXACT_COMMIT.fullmatch(sha) for sha in identities):
            raise ResolutionError("Git object identity is not exact")
        raw = self._git_bytes(
            "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
            cwd=repo, input_bytes=("\n".join(identities) + "\n").encode("ascii"),
            extra_env={"GIT_NO_LAZY_FETCH": "1"},
        )
        lines = raw.splitlines(keepends=True)
        if len(lines) != len(identities):
            raise ResolutionError("Git object header is invalid")
        return [self._parse_object_header(sha, line) for sha, line in zip(identities, lines)]

    def _object_header(self, repo: Path, sha: str) -> tuple[str, int]:
        return self._object_headers(repo, [sha])[0]

    def _resolve_fetched_commit(self, repo: Path) -> str:
        current = self._git(
            "rev-parse", "--verify", "FETCH_HEAD", cwd=repo
        )
        for _ in range(MAX_TAG_PEEL_DEPTH):
            object_type, _ = self._object_header(repo, current)
            if object_type == "commit":
                return current
            if object_type != "tag":
                raise ResolutionError(
                    "fetched Git object does not resolve to a commit"
                )
            raw = self._git_bytes(
                "cat-file", "tag", current,
                cwd=repo,
                extra_env={"GIT_NO_LAZY_FETCH": "1"},
            )
            first = raw.splitlines()[0] if raw else b""
            if not first.startswith(b"object "):
                raise ResolutionError("Git tag object is malformed")
            try:
                current = first.split(b" ", 1)[1].decode("ascii")
            except (IndexError, UnicodeDecodeError):
                raise ResolutionError("Git tag target is malformed") from None
            if not EXACT_COMMIT.fullmatch(current):
                raise ResolutionError("Git tag target is not exact")
        raise ResolutionError("Git tag chain exceeds Runtime depth budget")

    def _commit_tree_sha(self, repo: Path, commit: str) -> str:
        if not EXACT_COMMIT.fullmatch(commit):
            raise ResolutionError("Git object identity is not exact")
        with self._object_batch(repo) as read:
            return self._commit_tree_from_raw(read(commit, "commit"))

    @staticmethod
    def _commit_tree_from_raw(raw: bytes) -> str:
        first = raw.splitlines()[0] if raw else b""
        if not first.startswith(b"tree "):
            raise ResolutionError("Git commit is missing a tree")
        try:
            tree_sha = first.split(b" ", 1)[1].decode("ascii")
        except (IndexError, UnicodeDecodeError):
            raise ResolutionError("Git commit tree is malformed") from None
        if not EXACT_COMMIT.fullmatch(tree_sha):
            raise ResolutionError("Git commit tree is not exact")
        return tree_sha

    @classmethod
    def _expanded_tree_path(
        cls,
        prefix: str,
        component: str,
        depth: int,
        expanded_bytes: int,
    ) -> tuple[str, int, int]:
        if len(PurePosixPath(component).parts) != 1:
            raise ResolutionError("Git tree entry is not one path component")
        component_size = len(component.encode("utf-8"))
        if component_size > MAX_SNAPSHOT_PATH_COMPONENT_BYTES:
            raise ResolutionError(
                "Git tree path component exceeds Runtime byte budget"
            )
        next_depth = depth + 1
        if next_depth > MAX_SNAPSHOT_PATH_DEPTH:
            raise ResolutionError("Git tree path exceeds Runtime depth budget")
        full_path = f"{prefix}/{component}" if prefix else component
        full_size = len(full_path.encode("utf-8"))
        if full_size > MAX_SNAPSHOT_PATH_BYTES:
            raise ResolutionError("Git tree path exceeds Runtime byte budget")
        next_expanded = expanded_bytes + full_size
        if next_expanded > MAX_SNAPSHOT_EXPANDED_PATH_BYTES:
            raise ResolutionError(
                "Git tree expanded paths exceed Runtime aggregate byte budget"
            )
        cls._safe_path(full_path)
        return full_path, next_depth, next_expanded

    @contextmanager
    def _object_batch(self, repo: Path, *, operation: str = "Git object batch read"):
        """Read exact Git objects on demand, with one deadline and no lazy fetch."""
        env = self._env()
        env["GIT_NO_LAZY_FETCH"] = "1"
        try:
            process = subprocess.Popen(
                ["git", "cat-file", "--batch"],
                cwd=repo,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                **self._fetch_process_kwargs(),
            )
        except OSError:
            raise ResolutionError(f"{operation} failed") from None

        deadline = time.monotonic() + TREE_BATCH_READ_TIMEOUT_SECONDS
        timed_out = threading.Event()

        def _abort_on_timeout() -> None:
            timed_out.set()
            try:
                if process.poll() is None:
                    if getattr(process, "pid", None) is not None:
                        self._terminate_process_tree(process)
                    else:
                        process.terminate()
            except (OSError, subprocess.SubprocessError):
                pass

        watchdog = threading.Timer(TREE_BATCH_READ_TIMEOUT_SECONDS, _abort_on_timeout)
        watchdog.daemon = True
        watchdog.start()
        try:
            if process.stdin is None or process.stdout is None:
                raise ResolutionError(f"{operation} failed")

            def check_deadline():
                if timed_out.is_set() or time.monotonic() >= deadline:
                    raise ResolutionError(f"{operation} timed out")

            def read(sha: str, kind: str, *, remaining: int | None = None,
                     budget_error: str = "Git object exceeds budget") -> bytes:
                if (not isinstance(sha, str) or not EXACT_COMMIT.fullmatch(sha)
                        or kind not in {"commit", "tree", "blob"}):
                    raise ResolutionError("Git object identity is not exact")
                check_deadline()
                process.stdin.write((sha + "\n").encode("ascii"))
                process.stdin.flush()
                header = process.stdout.readline(128)
                check_deadline()
                actual, size = self._parse_object_header(sha, header)
                if actual != kind:
                    if kind == "tree":
                        raise ResolutionError("Git tree identity is not a tree")
                    raise ResolutionError(f"Git object is not a {kind}")
                if kind == "blob" and size > MAX_SNAPSHOT_BLOB_BYTES:
                    raise ResolutionError("Git snapshot blob exceeds Runtime size budget")
                if remaining is not None and size > remaining:
                    raise ResolutionError(budget_error)
                raw = process.stdout.read(size)
                check_deadline()
                if len(raw) != size:
                    raise ResolutionError(f"Git {kind} content size differs")
                delimiter = process.stdout.read(1)
                check_deadline()
                if delimiter != b"\n":
                    raise ResolutionError(f"Git {kind} content size differs")
                digest = hashlib.sha1(f"{kind} {size}\0".encode("ascii"))
                digest.update(raw)
                if digest.hexdigest() != sha:
                    raise ResolutionError(f"Git {kind} content identity differs")
                return raw

            yield read
            process.stdin.close()
            if timed_out.is_set():
                raise ResolutionError(f"{operation} timed out")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ResolutionError(f"{operation} timed out")
            process.wait(timeout=remaining)
            if process.returncode:
                raise ResolutionError(f"{operation} failed")
        except (OSError, subprocess.SubprocessError) as exc:
            if timed_out.is_set() or isinstance(exc, subprocess.TimeoutExpired):
                raise ResolutionError(f"{operation} timed out") from None
            raise ResolutionError(f"{operation} failed") from None
        finally:
            watchdog.cancel()
            for pipe in (process.stdin, process.stdout):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            if process.poll() is None:
                if getattr(process, "pid", None) is not None:
                    self._terminate_process_tree(process)
                else:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            else:
                process.wait()

    def _tree_objects(
        self, repo: Path, commit: str, *, allow_empty_root: bool = False
    ) -> list[tuple[str, str, str, str]]:
        return self._commit_objects(repo, commit, allow_empty_root=allow_empty_root)[1]

    def _commit_objects(
        self, repo: Path, commit: str, *, allow_empty_root: bool = False
    ) -> tuple[str, list[tuple[str, str, str, str]]]:
        if not EXACT_COMMIT.fullmatch(commit):
            raise ResolutionError("Git object identity is not exact")
        with self._object_batch(repo, operation="Git tree read") as read:
            root = self._commit_tree_from_raw(read(commit, "commit"))
            return root, self._walk_tree(read, root, allow_empty_root=allow_empty_root)

    def _tree_objects_from_root(
        self, repo: Path, root_tree: str, *, allow_empty_root: bool = False
    ) -> list[tuple[str, str, str, str]]:
        # Internal traversal entry point. The caller must validate commit -> root.
        if not EXACT_COMMIT.fullmatch(root_tree):
            raise ResolutionError("Git object identity is not exact")
        with self._object_batch(repo, operation="Git tree read") as read:
            return self._walk_tree(read, root_tree, allow_empty_root=allow_empty_root)

    def _walk_tree(
        self, read: Callable[..., bytes], root_tree: str, *, allow_empty_root: bool
    ) -> list[tuple[str, str, str, str]]:
        pending_trees: list[tuple[str, str, int]] = [("", root_tree, 0)]
        objects: list[tuple[str, str, str, str]] = []
        listing_bytes = 0
        expanded_path_bytes = 0
        tree_cache: dict[str, bytes] = {}
        unique_trees = {root_tree}
        canonical_modes = {
            b"40000": b"040000 tree",
            b"100644": b"100644 blob",
            b"100755": b"100755 blob",
            b"120000": b"120000 blob",
            b"160000": b"160000 commit",
        }
        while pending_trees:
            prefix, tree_sha, depth = pending_trees.pop()
            raw = tree_cache.get(tree_sha)
            if raw is None:
                raw = read(tree_sha, "tree",
                           remaining=MAX_SNAPSHOT_TREE_LIST_BYTES - listing_bytes,
                           budget_error="Git tree listing exceeds Runtime byte budget")
                if not raw:
                    if allow_empty_root and not prefix and depth == 0 and tree_sha == root_tree:
                        break
                    raise ResolutionError("Git tree contains an empty directory")
                tree_cache[tree_sha] = raw
            listing_bytes += len(raw)
            if listing_bytes > MAX_SNAPSHOT_TREE_LIST_BYTES:
                raise ResolutionError(
                    "Git tree listing exceeds Runtime byte budget"
                )
            offset = 0
            while offset < len(raw):
                end = raw.find(b"\0", offset)
                if end < 0 or end + 21 > len(raw):
                    raise ResolutionError("Git tree contains an undecodable entry")
                try:
                    mode_raw, name = raw[offset:end].split(b" ", 1)
                except ValueError:
                    raise ResolutionError("Git tree contains an undecodable entry") from None
                if mode_raw not in canonical_modes:
                    raise ResolutionError("Git tree contains an unsupported non-regular entry")
                sha_raw = raw[end + 1:end + 21].hex().encode("ascii")
                path, sha, mode, kind = self._decode_tree_object_record(
                    canonical_modes[mode_raw] + b" " + sha_raw + b"\t" + name
                )
                offset = end + 21
                full_path, entry_depth, expanded_path_bytes = (
                    self._expanded_tree_path(
                        prefix, path, depth, expanded_path_bytes
                    )
                )
                objects.append((full_path, sha, mode, kind))
                if len(objects) > MAX_SNAPSHOT_TREE_ENTRIES:
                    raise ResolutionError(
                        "Git tree exceeds Runtime entry budget"
                    )
                if kind == "tree":
                    if sha not in unique_trees:
                        unique_trees.add(sha)
                        if len(unique_trees) > MAX_SNAPSHOT_TREE_OBJECTS:
                            raise ResolutionError(
                                "Git tree exceeds Runtime subtree budget"
                            )
                    pending_trees.append((full_path, sha, entry_depth))
        return objects

    def _tree_entries(
        self, repo: Path, commit: str, *, allow_empty_root: bool = False
    ) -> list[tuple[str, str, str]]:
        return [
            (path, sha, mode)
            for path, sha, mode, object_type in self._tree_objects(
                repo, commit, allow_empty_root=allow_empty_root
            )
            if object_type == "blob"
        ]

    @staticmethod
    def _portable_snapshot_keys(path: str) -> tuple[str, str]:
        normalized = [
            unicodedata.normalize("NFC", part)
            for part in PurePosixPath(path).parts
        ]
        casefold_key = "/".join(
            unicodedata.normalize("NFC", part.casefold())
            for part in normalized
        )
        win32_upper_key = "/".join(
            unicodedata.normalize("NFC", part.upper())
            for part in normalized
        )
        return casefold_key, win32_upper_key

    def _validate_snapshot_budget(
        self,
        repo: Path,
        objects: list[tuple[str, str, str, str]],
        *,
        fetched_blob_cap: int | None = None,
    ) -> int:
        blob_shas = [
            sha for _, sha, _, kind in objects if kind == "blob"
        ]
        if not blob_shas:
            return 0
        unique_shas = list(dict.fromkeys(blob_shas))
        query = ("\n".join(unique_shas) + "\n").encode("ascii")
        raw = self._git_bytes(
            "cat-file",
            "--batch-check=%(objectname) %(objecttype) %(objectsize)",
            cwd=repo,
            input_bytes=query,
            extra_env={"GIT_NO_LAZY_FETCH": "1"},
        )
        sizes: dict[str, int] = {}
        try:
            lines = raw.decode("ascii").splitlines()
        except UnicodeDecodeError:
            raise ResolutionError("Git object-size response is invalid") from None
        for line in lines:
            parts = line.split()
            if (
                len(parts) == 2
                and EXACT_COMMIT.fullmatch(parts[0])
                and parts[1] == "missing"
            ):
                raise ResolutionError(
                    "Git snapshot blob exceeds Runtime size budget "
                    "or was omitted by bounded fetch"
                )
            if len(parts) != 3:
                raise ResolutionError("Git object-size response is invalid")
            sha, object_type, size_text = parts
            if (
                not EXACT_COMMIT.fullmatch(sha)
                or object_type != "blob"
                or not size_text.isdigit()
            ):
                raise ResolutionError("Git object-size response is invalid")
            sizes[sha] = int(size_text)
        if set(sizes) != set(unique_shas):
            raise ResolutionError("Git object-size response is incomplete")

        total = 0
        for sha in blob_shas:
            size = sizes[sha]
            if size > MAX_SNAPSHOT_BLOB_BYTES:
                raise ResolutionError(
                    "Git snapshot blob exceeds Runtime size budget"
                )
            if fetched_blob_cap is not None and size > fetched_blob_cap:
                raise ResolutionError(
                    "Git snapshot blob exceeds conservative bounded-fetch budget"
                )
            total += size
            if total > MAX_SNAPSHOT_TOTAL_BLOB_BYTES:
                raise ResolutionError(
                    "Git snapshot exceeds Runtime total-size budget"
                )
        return total

    def _verify_regular_tree(
        self, repo: Path, commit: str, *, allow_empty_root: bool = False
    ) -> list[tuple[str, str, str, str]]:
        objects = self._tree_objects(repo, commit, allow_empty_root=allow_empty_root)
        return self._verify_regular_tree_objects(objects)

    def _verify_regular_tree_objects(
        self, objects: list[tuple[str, str, str, str]]
    ) -> list[tuple[str, str, str, str]]:
        seen_casefold: dict[str, str] = {}
        seen_win32_upper: dict[str, str] = {}
        nonempty_directories: set[str] = set()
        for path, _, _, kind in objects:
            if kind != "blob":
                continue
            parts = PurePosixPath(path).parts
            for index in range(1, len(parts)):
                nonempty_directories.add("/".join(parts[:index]))
        for path, _, _, kind in objects:
            casefold_key, win32_upper_key = self._portable_snapshot_keys(path)
            for seen, key in (
                (seen_casefold, casefold_key),
                (seen_win32_upper, win32_upper_key),
            ):
                previous = seen.get(key)
                if previous is not None:
                    raise ResolutionError(
                        "Git tree contains duplicate or "
                        "filesystem-equivalent path aliases"
                    )
                seen[key] = path
            if kind == "tree" and path not in nonempty_directories:
                raise ResolutionError("Git tree contains an empty directory")
        return objects

    def _regular_blob(
        self,
        repo: Path,
        commit: str,
        path: PurePosixPath,
        *,
        cas: bool = False,
    ) -> tuple[str, str] | None:
        raw = self._git_bytes(
            "ls-tree", "-z", commit, "--", path.as_posix(),
            cwd=repo, cas=cas,
        )
        records = [record for record in raw.split(b"\x00") if record]
        if not records:
            return None
        if len(records) != 1:
            if cas:
                raise CasConflict("target path resolved ambiguously")
            raise ResolutionError("Git path resolved ambiguously")
        try:
            resolved_path, sha, mode = self._decode_tree_record(records[0])
        except ResolutionError as exc:
            if cas:
                raise CasConflict(str(exc)) from None
            raise
        if resolved_path != path.as_posix():
            if cas:
                raise CasConflict("target path did not resolve exactly")
            raise ResolutionError("Git path did not resolve exactly")
        return sha, mode

    @staticmethod
    def _parse_ls_remote(output: str) -> dict[str, str]:
        rows: dict[str, str] = {}
        for line in output.splitlines():
            if not line.strip():
                continue
            try:
                sha, ref = line.split("\t", 1)
            except ValueError:
                raise ResolutionError("Git remote returned malformed ref data") from None
            if not EXACT_COMMIT.fullmatch(sha):
                raise ResolutionError("Git remote returned a non-exact object")
            rows[ref] = sha
        return rows

    def _resolve_fetch_ref(
        self,
        binding: GitRepositoryBinding,
        ref: str,
        *,
        repo: Path | None = None,
    ) -> tuple[str, str | None]:
        ref = _nonempty(ref, "ref")
        if any(char in ref for char in "\x00\r\n") or ref.startswith("-"):
            raise ResolutionError("Git ref is unsafe")
        if EXACT_COMMIT.fullmatch(ref):
            return ref, None
        if ref.startswith("refs/"):
            self._git("check-ref-format", ref)
            if ref.startswith("refs/heads/"):
                return ref, ref
            if ref.startswith("refs/tags/"):
                return ref, None
            raise ResolutionError("unsupported fully qualified Git ref")
        self._git("check-ref-format", "--branch", ref)
        branch_ref = f"refs/heads/{ref}"
        tag_ref = f"refs/tags/{ref}"
        output = self._git(
            "ls-remote", "origin" if repo is not None else binding.remote,
            branch_ref, tag_ref, f"{tag_ref}^{{}}",
            cwd=repo,
            binding=binding,
        )
        rows = self._parse_ls_remote(output)
        has_branch = branch_ref in rows
        has_tag = tag_ref in rows or f"{tag_ref}^{{}}" in rows
        if has_branch and has_tag:
            raise ResolutionError("Git short ref is ambiguous between branch and tag")
        if has_branch:
            return branch_ref, branch_ref
        if has_tag:
            return tag_ref, None
        raise ResolutionError("Git remote did not resolve the requested ref")

    def _branch_ref(self, branch: str) -> str:
        branch = _nonempty(branch, "branch")
        if branch.startswith("refs/heads/"):
            self._git("check-ref-format", branch, cas=True)
            return branch
        if branch.startswith("refs/") or EXACT_COMMIT.fullmatch(branch):
            raise CasConflict("target branch is unsupported")
        try:
            self._git("check-ref-format", "--branch", branch, cas=True)
        except CasConflict:
            raise CasConflict("target branch is unsupported") from None
        return f"refs/heads/{branch}"

    def _init_repo(self, repo: Path) -> None:
        self._git(
            "init", "-q",
            f"--template={self._empty_git_template.name}",
            cwd=repo,
        )

    @staticmethod
    def _requires_filtered_fetch(remote: str) -> bool:
        # Every transport must prove bounded blob filtering. Local paths and
        # file:// remotes can support upload-pack filtering when explicitly
        # configured; otherwise the fetch fails closed instead of inflating an
        # unbounded blob before expanded-size validation can run.
        return True

    @staticmethod
    def _object_store_bytes(repo: Path) -> int:
        root = repo / ".git" / "objects"
        total = 0
        if not root.exists():
            return 0
        for candidate in root.rglob("*"):
            try:
                if candidate.is_file():
                    total += candidate.stat().st_size
                    if total > MAX_FETCH_OBJECT_BYTES:
                        return total
            except OSError:
                continue
        return total

    @staticmethod
    def _bounded_blob_fetch_cap(
        objects: list[tuple[str, str, str, str]],
    ) -> int | None:
        blob_count = sum(1 for _, _, _, kind in objects if kind == "blob")
        if blob_count == 0:
            return None
        cap = min(
            MAX_SNAPSHOT_BLOB_BYTES,
            MAX_SNAPSHOT_TOTAL_BLOB_BYTES // blob_count,
        )
        if cap < 1:
            raise ResolutionError(
                "Git snapshot blob count exceeds Runtime aggregate budget"
            )
        return cap

    def _require_blob_free_metadata_fetch(
        self,
        repo: Path,
        objects: list[tuple[str, str, str, str]],
    ) -> None:
        unique = list(dict.fromkeys(
            sha for _, sha, _, kind in objects if kind == "blob"
        ))
        if not unique:
            return
        raw = self._git_bytes(
            "cat-file",
            "--batch-check=%(objectname) %(objecttype) %(objectsize)",
            cwd=repo,
            input_bytes=(("\n".join(unique) + "\n").encode("ascii")),
            extra_env={"GIT_NO_LAZY_FETCH": "1"},
        )
        lines = raw.decode("ascii", errors="strict").splitlines()
        if len(lines) != len(unique):
            raise ResolutionError(
                "Git metadata fetch returned unexpected blob state"
            )
        for sha, line in zip(unique, lines):
            if line != f"{sha} missing":
                raise ResolutionError(
                    "Git remote did not enforce bounded object filtering: "
                    "metadata fetch hydrated a selected blob"
                )

    def _fetch_ref(
        self,
        repo: Path,
        binding: GitRepositoryBinding,
        fetch_ref: str,
        *,
        filter_spec: str,
        refetch: bool = False,
    ) -> None:
        args = [
            "git", "-c", "protocol.version=2",
            "fetch", "-q", "--no-tags", "--no-auto-maintenance", "--depth=1",
        ]
        if refetch:
            args.append("--refetch")
        args.extend([
            f"--filter={filter_spec}",
            "origin", fetch_ref,
        ])
        try:
            process = subprocess.Popen(
                args,
                cwd=repo,
                env=self._env(binding),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **self._fetch_process_kwargs(),
            )
        except OSError:
            raise ResolutionError("Git bounded fetch failed") from None

        stderr_buffer = bytearray()
        stderr_overflow = [False]

        def drain_stderr() -> None:
            if process.stderr is None:
                return
            while True:
                chunk = process.stderr.read(64 * 1024)
                if not chunk:
                    break
                remaining = MAX_FETCH_STDERR_BYTES - len(stderr_buffer)
                if remaining > 0:
                    stderr_buffer.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    stderr_overflow[0] = True

        stderr_thread = threading.Thread(
            target=drain_stderr,
            name="learning-os-git-fetch-stderr",
            daemon=True,
        )
        stderr_thread.start()

        deadline = time.monotonic() + 90
        exceeded = False
        timed_out = False
        while process.poll() is None:
            if self._object_store_bytes(repo) > MAX_FETCH_OBJECT_BYTES:
                exceeded = True
                self._terminate_process_tree(process)
                break
            if time.monotonic() > deadline:
                timed_out = True
                self._terminate_process_tree(process)
                break
            time.sleep(FETCH_POLL_SECONDS)

        if process.poll() is None:
            process.wait()
        stderr_thread.join(timeout=10)
        if stderr_thread.is_alive():
            self._terminate_process_tree(process)
            raise ResolutionError("Git fetch diagnostics did not drain")
        if process.stderr is not None:
            process.stderr.close()
        stderr = bytes(stderr_buffer)
        if stderr_overflow[0]:
            raise ResolutionError("Git fetch diagnostics exceeded Runtime budget")
        if self._object_store_bytes(repo) > MAX_FETCH_OBJECT_BYTES:
            exceeded = True
        if exceeded:
            raise ResolutionError(
                "Git fetch exceeded Runtime object-store budget"
            )
        if timed_out:
            raise ResolutionError("Git bounded fetch timed out")
        if process.returncode:
            raise ResolutionError(
                "Git remote does not support bounded fetch semantics"
            )

    def _checkout(
        self,
        binding: GitRepositoryBinding,
        ref: str,
        *,
        allow_empty_root: bool = False,
    ) -> tuple[tempfile.TemporaryDirectory, Path, str]:
        td = tempfile.TemporaryDirectory(prefix="learning-os-git-")
        repo = Path(td.name) / "repo"
        repo.mkdir()
        try:
            self._init_repo(repo)
            self._git("remote", "add", "origin", binding.remote, cwd=repo)
            fetch_ref, _ = self._resolve_fetch_ref(binding, ref, repo=repo)
            self._fetch_ref(
                repo, binding, fetch_ref, filter_spec="blob:none"
            )
            fetched = self._resolve_fetched_commit(repo)
            if EXACT_COMMIT.fullmatch(ref) and fetched != ref:
                raise ResolutionError(
                    "fetched Git commit does not match requested provenance"
                )
            if not EXACT_COMMIT.fullmatch(fetched):
                raise ResolutionError("Git did not resolve an exact commit")
            objects = self._verify_regular_tree(repo, fetched, allow_empty_root=allow_empty_root)
            self._require_blob_free_metadata_fetch(repo, objects)
            blob_cap = self._bounded_blob_fetch_cap(objects)
            if blob_cap is not None:
                self._fetch_ref(
                    repo,
                    binding,
                    fetched,
                    filter_spec=f"blob:limit={blob_cap + 1}",
                    refetch=True,
                )
            self._validate_snapshot_budget(
                repo, objects, fetched_blob_cap=blob_cap
            )
            return td, repo, fetched
        except Exception:
            self._cleanup_checkout_tempdir(td)
            raise

    def _checkout_branch(
        self,
        binding: GitRepositoryBinding,
        branch: str,
        *,
        allow_empty_root: bool = False,
    ) -> tuple[
        tempfile.TemporaryDirectory, Path, str, str, int, int | None
    ]:
        branch_ref = self._branch_ref(branch)
        td = tempfile.TemporaryDirectory(prefix="learning-os-git-")
        repo = Path(td.name) / "repo"
        repo.mkdir()
        try:
            self._init_repo(repo)
            self._git("remote", "add", "origin", binding.remote, cwd=repo)
            self._fetch_ref(
                repo, binding, branch_ref, filter_spec="blob:none"
            )
            fetched = self._resolve_fetched_commit(repo)
            if not EXACT_COMMIT.fullmatch(fetched):
                raise ResolutionError("Git did not resolve an exact branch head")
            objects = self._verify_regular_tree(repo, fetched, allow_empty_root=allow_empty_root)
            self._require_blob_free_metadata_fetch(repo, objects)
            blob_cap = self._bounded_blob_fetch_cap(objects)
            if blob_cap is not None:
                self._fetch_ref(
                    repo,
                    binding,
                    fetched,
                    filter_spec=f"blob:limit={blob_cap + 1}",
                    refetch=True,
                )
            snapshot_total = self._validate_snapshot_budget(
                repo, objects, fetched_blob_cap=blob_cap
            )
            self._git("reset", "-q", "--mixed", fetched, cwd=repo)
            return (
                td, repo, fetched, branch_ref, snapshot_total, blob_cap
            )
        except Exception:
            self._cleanup_checkout_tempdir(td)
            raise

    def resolve_ref(self, repository_id: int, ref: str) -> str:
        binding = self._binding(repository_id)
        ref = _nonempty(ref, "ref")
        if any(char in ref for char in "\x00\r\n") or ref.startswith("-"):
            raise ResolutionError("Git ref is unsafe")
        if EXACT_COMMIT.fullmatch(ref):
            return ref
        if ref.startswith("refs/heads/"):
            self._git("check-ref-format", ref)
            candidates = [ref]
            branch_ref = ref
            tag_ref = None
        elif ref.startswith("refs/tags/"):
            self._git("check-ref-format", ref)
            candidates = [ref, f"{ref}^{{}}"]
            branch_ref = None
            tag_ref = ref
        elif ref.startswith("refs/"):
            raise ResolutionError("unsupported fully qualified Git ref")
        else:
            self._git("check-ref-format", "--branch", ref)
            branch_ref = f"refs/heads/{ref}"
            tag_ref = f"refs/tags/{ref}"
            candidates = [branch_ref, tag_ref, f"{tag_ref}^{{}}"]
        output = self._git(
            "ls-remote", binding.remote, *candidates, binding=binding
        )
        rows = self._parse_ls_remote(output)
        has_branch = branch_ref is not None and branch_ref in rows
        has_tag = tag_ref is not None and (
            tag_ref in rows or f"{tag_ref}^{{}}" in rows
        )
        if branch_ref is not None and tag_ref is not None and has_branch and has_tag:
            raise ResolutionError(
                "Git short ref is ambiguous between branch and tag"
            )
        if has_branch:
            return rows[branch_ref]
        if has_tag:
            peeled = rows.get(f"{tag_ref}^{{}}")
            if peeled is not None:
                return peeled
            return rows[tag_ref]
        raise ResolutionError("Git remote did not resolve the requested ref")

    def materialize(
        self, repository_id: int, ref: str
    ) -> MaterializedRepository:
        return self._materialize(repository_id, ref)

    def _materialize(
        self, repository_id: int, ref: str, *, allow_empty_root: bool = False
    ) -> MaterializedRepository:
        with self._tempdirs_lock:
            if self._closed:
                raise ResolutionError("repository provider is closed")
        binding = self._binding(repository_id)
        bootstrap = {"allow_empty_root": True} if allow_empty_root else {}
        checkout_td, repo, commit = self._checkout(binding, ref, **bootstrap)
        snapshot_td = tempfile.TemporaryDirectory(prefix="learning-os-snapshot-")
        snapshot = Path(snapshot_td.name)
        entries: list[tuple[str, str, str]] = []
        try:
            entries = self._tree_entries(repo, commit, **bootstrap)
            self._materialize_blobs(repo, entries, snapshot)
        except Exception:
            snapshot_td.cleanup()
            raise
        finally:
            self._cleanup_checkout_tempdir(checkout_td)
        with self._tempdirs_lock:
            if self._closed:
                snapshot_td.cleanup()
                raise ResolutionError("repository provider closed during materialization")
            self._tempdirs.append(snapshot_td)
        return MaterializedRepository(
            snapshot,
            binding.repository_id,
            commit,
            binding.full_name,
            tuple((path, blob_sha) for path, blob_sha, _ in entries),
        )

    def read_materialized_text(
        self, snapshot: MaterializedRepository, path: str
    ) -> tuple[str, str]:
        binding = self._binding(snapshot.repository_id)
        if snapshot.full_name and binding.full_name and snapshot.full_name != binding.full_name:
            raise ResolutionError("materialized repository binding changed")
        pure = self._safe_path(path)
        blob_shas = snapshot.blob_shas
        if blob_shas is None:
            raise ResolutionError("materialized Git snapshot lacks blob identity metadata")
        blob_by_path = dict(blob_shas)
        blob_sha = blob_by_path.get(pure.as_posix())
        if blob_sha is None or not EXACT_COMMIT.fullmatch(blob_sha):
            raise ResolutionError("Git path does not exist in materialized snapshot")
        target = snapshot.root.joinpath(*pure.parts)
        try:
            if not target.is_file():
                raise ResolutionError("materialized Git path is not a regular file")
            if target.stat().st_size > MAX_TEXT_BLOB_BYTES:
                raise ResolutionError("Git text blob exceeds Runtime read limit")
            raw = target.read_bytes()
        except ResolutionError:
            raise
        except OSError as exc:
            raise ResolutionError(
                f"materialized Git content is unreadable: {exc.__class__.__name__}"
            ) from None
        if len(raw) > MAX_TEXT_BLOB_BYTES:
            raise ResolutionError("Git text blob exceeds Runtime read limit")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ResolutionError("Git content is not valid UTF-8") from None
        return text, blob_sha

    def read_text(
        self, repository_id: int, ref: str, path: str
    ) -> tuple[str, str, str]:
        binding = self._binding(repository_id)
        pure = self._safe_path(path)
        td, repo, commit = self._checkout(binding, ref)
        try:
            entry = self._regular_blob(repo, commit, pure)
            if entry is None:
                raise ResolutionError("Git path does not exist")
            blob, _ = entry
            size_text = self._git("cat-file", "-s", blob, cwd=repo)
            if not size_text.isdigit():
                raise ResolutionError("Git blob size is invalid")
            blob_size = int(size_text)
            if blob_size > MAX_TEXT_BLOB_BYTES:
                raise ResolutionError(
                    "Git text blob exceeds Runtime read limit"
                )
            raw = self._git_bytes("cat-file", "blob", blob, cwd=repo)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise ResolutionError("Git content is not valid UTF-8") from None
            return text, blob, commit
        finally:
            self._cleanup_checkout_tempdir(td)

    def _push_write(
        self, repo: Path, binding: GitRepositoryBinding, branch_ref: str, commit: str,
    ) -> None:
        # A failed push may have reached the remote before acknowledgement.
        try:
            self._git(
                "push", "-q", f"--force-with-lease={branch_ref}:{commit}",
                "origin", f"HEAD:{branch_ref}", cwd=repo, cas=True, binding=binding,
            )
        except (CasConflict, ResolutionError, OSError, subprocess.SubprocessError) as exc:
            raise WriteOutcomeUnknown("Git push outcome is unconfirmed") from exc

    def _cleanup_write_checkout(
        self, td: tempfile.TemporaryDirectory, *, push_attempted: bool,
        published_commit: str | None,
    ) -> None:
        try:
            self._cleanup_checkout_tempdir(td)
        except OSError as exc:
            exc.add_note(f"Git write checkout: {td.name}")
            if published_commit is not None:
                raise WritePublishedCleanupFailed(published_commit) from exc
            if push_attempted:
                raise WriteOutcomeUnknown(
                    "Git push outcome is unconfirmed and checkout cleanup failed",
                    cleanup_failed=True,
                ) from exc
            raise WriteCleanupFailed(
                "write was not published and checkout cleanup failed"
            ) from exc

    def update_text(
        self,
        repository_id: int,
        branch: str,
        path: str,
        content: str,
        expected_blob_sha: str,
        message: str,
        expected_ref_sha: str | None = None,
    ) -> str:
        binding = self._binding(repository_id)
        if binding.writable is not True:
            raise CasConflict("repository is read-only in this Runtime binding")
        if not EXACT_COMMIT.fullmatch(str(expected_blob_sha)):
            raise CasConflict("expected blob SHA must be exact")
        if expected_ref_sha is not None and not EXACT_COMMIT.fullmatch(
            str(expected_ref_sha)
        ):
            raise CasConflict("expected branch head SHA must be exact")
        pure = self._safe_path(path)
        (
            td, repo, commit, branch_ref, snapshot_total, blob_cap
        ) = self._checkout_branch(binding, branch)
        push_attempted = False
        published_commit = None
        try:
            if expected_ref_sha is not None and commit != expected_ref_sha:
                raise CasConflict("branch head compare-and-swap mismatch")
            try:
                entry = self._regular_blob(repo, commit, pure, cas=True)
            except CasConflict:
                raise CasConflict(
                    "target path is unsafe, missing, or stale"
                ) from None
            if entry is None:
                raise CasConflict("target path is missing or stale")
            current_blob, mode = entry
            if current_blob != expected_blob_sha:
                raise CasConflict("target blob compare-and-swap mismatch")

            content_bytes = content.encode("utf-8")
            if len(content_bytes) > MAX_TEXT_BLOB_BYTES:
                raise CasConflict(
                    "replacement text exceeds Runtime write limit"
                )
            current_size_text = self._git(
                "cat-file", "-s", current_blob, cwd=repo, cas=True
            )
            if not current_size_text.isdigit():
                raise CasConflict("current blob size is invalid")
            next_snapshot_total = (
                snapshot_total
                - int(current_size_text)
                + len(content_bytes)
            )
            if next_snapshot_total > MAX_SNAPSHOT_TOTAL_BLOB_BYTES:
                raise CasConflict(
                    "updated snapshot exceeds Runtime total-size budget"
                )
            if blob_cap is not None and len(content_bytes) > blob_cap:
                raise CasConflict(
                    "replacement text exceeds conservative bounded-fetch budget"
                )

            new_blob = self._git_bytes(
                "hash-object", "-w", "--stdin",
                cwd=repo, cas=True, input_bytes=content_bytes,
            ).decode("ascii").strip()
            if not EXACT_COMMIT.fullmatch(new_blob):
                raise CasConflict("Git did not return an exact staged blob")

            index_record = (
                f"{mode} {new_blob}\t".encode("ascii")
                + pure.as_posix().encode("utf-8")
                + b"\x00"
            )
            self._git_bytes(
                "update-index", "-z", "--index-info",
                cwd=repo, cas=True, input_bytes=index_record,
            )
            staged = self._git_bytes(
                "diff", "--cached", "--name-only", "-z",
                cwd=repo, cas=True,
            )
            staged_paths = [
                item for item in staged.split(b"\x00") if item
            ]
            expected_path = pure.as_posix().encode("utf-8")
            if staged_paths != [expected_path]:
                raise CasConflict(
                    "target update did not produce exactly one staged path"
                )
            staged_blob = self._git(
                "rev-parse", "--verify", f":{pure.as_posix()}",
                cwd=repo, cas=True,
            )
            if staged_blob != new_blob:
                raise CasConflict("staged blob does not match requested content")
            if self._git_bytes("cat-file", "blob", staged_blob, cwd=repo) != content_bytes:
                raise CasConflict("staged blob bytes do not match requested UTF-8")

            self._git(
                "-c", "user.name=Learning OS Runtime",
                "-c", "user.email=runtime@learning-os.invalid",
                "commit", "-q", "-m", message,
                cwd=repo, cas=True,
            )
            new_commit = self._git(
                "rev-parse", "--verify", "HEAD^{commit}",
                cwd=repo, cas=True,
            )
            if not EXACT_COMMIT.fullmatch(new_commit):
                raise CasConflict("Git update returned no exact commit")

            push_attempted = True
            self._push_write(repo, binding, branch_ref, commit)
            published_commit = new_commit
            return new_commit
        finally:
            self._cleanup_write_checkout(
                td, push_attempted=push_attempted, published_commit=published_commit,
            )


    def create_text(
        self,
        repository_id: int,
        branch: str,
        path: str,
        content: str,
        message: str,
        expected_ref_sha: str | None = None,
    ) -> str:
        """Create exactly one new UTF-8 file under branch-head CAS."""
        binding = self._binding(repository_id)
        if binding.writable is not True:
            raise CasConflict("repository is read-only in this Runtime binding")
        if expected_ref_sha is not None and not EXACT_COMMIT.fullmatch(
            str(expected_ref_sha)
        ):
            raise CasConflict("expected branch head SHA must be exact")
        pure = self._safe_path(path)
        (
            td, repo, commit, branch_ref, snapshot_total, blob_cap
        ) = self._checkout_branch(binding, branch)
        push_attempted = False
        published_commit = None
        try:
            if expected_ref_sha is not None and commit != expected_ref_sha:
                raise CasConflict("branch head compare-and-swap mismatch")
            try:
                entry = self._regular_blob(repo, commit, pure, cas=True)
            except CasConflict:
                raise CasConflict(
                    "target path is unsafe or raced during create"
                ) from None
            if entry is not None:
                raise CasConflict("create-only target already exists")

            content_bytes = content.encode("utf-8")
            if len(content_bytes) > MAX_TEXT_BLOB_BYTES:
                raise CasConflict(
                    "created text exceeds Runtime write limit"
                )
            if snapshot_total + len(content_bytes) > MAX_SNAPSHOT_TOTAL_BLOB_BYTES:
                raise CasConflict(
                    "created snapshot exceeds Runtime total-size budget"
                )
            if blob_cap is not None and len(content_bytes) > blob_cap:
                raise CasConflict(
                    "created text exceeds conservative bounded-fetch budget"
                )

            new_blob = self._git_bytes(
                "hash-object", "-w", "--stdin",
                cwd=repo, cas=True, input_bytes=content_bytes,
            ).decode("ascii").strip()
            if not EXACT_COMMIT.fullmatch(new_blob):
                raise CasConflict("Git did not return an exact staged blob")

            index_record = (
                f"100644 {new_blob}\t".encode("ascii")
                + pure.as_posix().encode("utf-8")
                + b"\x00"
            )
            self._git_bytes(
                "update-index", "-z", "--index-info",
                cwd=repo, cas=True, input_bytes=index_record,
            )
            staged = self._git_bytes(
                "diff", "--cached", "--name-only", "-z",
                cwd=repo, cas=True,
            )
            staged_paths = [item for item in staged.split(b"\x00") if item]
            expected_path = pure.as_posix().encode("utf-8")
            if staged_paths != [expected_path]:
                raise CasConflict(
                    "target create did not produce exactly one staged path"
                )
            staged_blob = self._git(
                "rev-parse", "--verify", f":{pure.as_posix()}",
                cwd=repo, cas=True,
            )
            if staged_blob != new_blob:
                raise CasConflict("staged blob does not match requested content")
            if self._git_bytes(
                "cat-file", "blob", staged_blob, cwd=repo
            ) != content_bytes:
                raise CasConflict(
                    "staged blob bytes do not match requested UTF-8"
                )

            self._git(
                "-c", "user.name=Learning OS Runtime",
                "-c", "user.email=runtime@learning-os.invalid",
                "commit", "-q", "-m", message,
                cwd=repo, cas=True,
            )
            new_commit = self._git(
                "rev-parse", "--verify", "HEAD^{commit}",
                cwd=repo, cas=True,
            )
            if not EXACT_COMMIT.fullmatch(new_commit):
                raise CasConflict("Git create returned no exact commit")

            # Creation increases the blob count, which can lower the
            # conservative per-blob hydration ceiling. Validate the complete
            # resulting snapshot under that new ceiling before publishing it.
            try:
                next_objects = self._verify_regular_tree(repo, new_commit)
                next_blob_cap = self._bounded_blob_fetch_cap(next_objects)
                self._validate_snapshot_budget(
                    repo,
                    next_objects,
                    fetched_blob_cap=next_blob_cap,
                )
            except ResolutionError as exc:
                raise CasConflict(
                    f"created snapshot is not Runtime-materializable: {exc}"
                ) from None

            push_attempted = True
            self._push_write(repo, binding, branch_ref, commit)
            published_commit = new_commit
            return new_commit
        finally:
            self._cleanup_write_checkout(
                td, push_attempted=push_attempted, published_commit=published_commit,
            )


@dataclass(frozen=True)
class PreparedFirstUseStep:
    """Host-only identity; this is evidence, never a learning capability."""

    candidate: str
    artifact_sha256: str
    descriptor: dict


class PreparedFirstUseProvider(Protocol):
    def prepare_first_use_step(self, **request) -> PreparedFirstUseStep: ...
    def publish_first_use_step(
        self, step: PreparedFirstUseStep, *, authorize: Callable[[], None]
    ) -> None: ...
    def inspect_first_use_step(self, step: PreparedFirstUseStep) -> str: ...


class SyntheticPreparedGitProvider(GitCliProvider):
    """Reference prepared transport for synthetic, local bare Git only.

    This deliberately does not activate a production provider. The trusted host
    owns this adapter and its private artifact directory. Atomic replacement +
    fsync covers tested host-adapter restart, not arbitrary disk/power failure.
    A started publisher with no durable completion remains unknown at its parent;
    killing a transport is never treated as proof that a server was drained.
    """

    FIRST_USE_ARTIFACT_LIMIT = 4 * 1024 * 1024
    FIRST_USE_BASELINE_LIMIT = 1024 * 1024

    @staticmethod
    def _first_use_metadata(repository_id, branch_ref, path, operation_id,
                            step_index, intent_digest, manifest_digest):
        return dict(schema="learning-os-first-use-step-v1", operation_id=operation_id,
                    step_index=step_index, intent_digest=intent_digest,
                    manifest_digest=manifest_digest, repository_id=repository_id,
                    canonical_ref=branch_ref, path=path)

    def __init__(self, bindings, *, prepared_store: Path, git_env=None):
        super().__init__(bindings, git_env=git_env)
        self.prepared_store = Path(prepared_store)
        self.prepared_store.mkdir(parents=True, exist_ok=True)
        if self.prepared_store.is_symlink():
            raise ResolutionError("prepared store must be a private directory")
        for binding in self.bindings.values():
            if not Path(binding.remote).is_absolute() or not Path(binding.remote).is_dir():
                raise ResolutionError("synthetic first-use requires local Git repositories")
        self.first_use_trace = []

    def materialize_first_use_baseline(self, repository_id, ref):
        # Explicit bootstrap-only exception. Ordinary materialize/read/create
        # retain their strict empty-root rejection; nested empty trees always fail.
        return self._materialize(repository_id, ref, allow_empty_root=True)

    @staticmethod
    def _first_use_json(value) -> bytes:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _first_use_digest(value: bytes) -> str:
        import hashlib
        return hashlib.sha256(value).hexdigest()

    @staticmethod
    def _first_use_atomic(path: Path, raw: bytes) -> None:
        if path.is_symlink():
            raise ResolutionError("unsafe first-use artifact path")
        fd, name = tempfile.mkstemp(prefix=".prepared-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def _first_use_artifact_path(self, candidate: str, suffix="json") -> Path:
        if not isinstance(candidate, str) or not EXACT_COMMIT.fullmatch(candidate):
            raise ResolutionError("prepared candidate identity is invalid")
        return self.prepared_store / f"{candidate}.{suffix}"

    @staticmethod
    def _first_use_check_commit_content(sha: str, raw: bytes, size: int):
        if len(raw) != size:
            raise ResolutionError("prepared commit content size differs")
        digest = hashlib.sha1(b"commit " + str(size).encode("ascii") + b"\0" + raw)
        if digest.hexdigest() != sha:
            raise ResolutionError("prepared commit content identity differs")

    def _first_use_verify(self, repo: Path, descriptor: dict):
        d = descriptor
        # Retain the original first-error sequence: candidate body/metadata,
        # candidate header/tree, then parent header/body/tree. No pair preflight.
        if not isinstance(d["candidate"], str) or not EXACT_COMMIT.fullmatch(d["candidate"]):
            raise ResolutionError("Git object identity is not exact")
        raw = self._git_bytes("cat-file", "commit", d["candidate"], cwd=repo,
                              extra_env={"GIT_NO_LAZY_FETCH": "1"})
        header, separator, message = raw.partition(b"\n\n")
        if (not separator or len(raw) > 16384 or
                [line for line in header.splitlines() if line.startswith(b"parent ")]
                != [f'parent {d["parent"]}'.encode("ascii")] or
                message != self._first_use_json(d["metadata"]) + b"\n"):
            raise ResolutionError("prepared commit parent or operation metadata differs")
        candidate_type, candidate_size = self._object_header(repo, d["candidate"])
        if candidate_type != "commit":
            raise ResolutionError("Git object is not a commit")
        candidate_tree = self._commit_tree_from_raw(raw)
        if candidate_tree != d["tree"]:
            raise ResolutionError("prepared candidate tree differs")
        self._first_use_check_commit_content(d["candidate"], raw, candidate_size)
        parent_type, parent_size = self._object_header(repo, d["parent"])
        if parent_type != "commit":
            raise ResolutionError("Git object is not a commit")
        parent_raw = self._git_bytes("cat-file", "commit", d["parent"], cwd=repo,
                                     extra_env={"GIT_NO_LAZY_FETCH": "1"})
        parent_tree = self._commit_tree_from_raw(parent_raw)
        if parent_tree != d["parent_tree"]:
            raise ResolutionError("prepared parent tree differs")
        self._first_use_check_commit_content(d["parent"], parent_raw, parent_size)
        # Reuse only this invocation's exact, validated object walks. A fresh
        # restore/checkout still performs real Git reads; no cache crosses calls.
        verified = {}
        for commit, root in ((d["parent"], parent_tree), (d["candidate"], candidate_tree)):
            objects = self._tree_objects_from_root(repo, root,
                allow_empty_root=commit == d["parent"] and d["metadata"]["step_index"] == 0)
            objects = self._verify_regular_tree_objects(objects)
            self._validate_snapshot_budget(repo, objects,
                fetched_blob_cap=self._bounded_blob_fetch_cap(objects))
            verified[commit] = objects
        before = {path: (sha, mode) for path, sha, mode, kind in
                  verified[d["parent"]] if kind == "blob"}
        after = {path: (sha, mode) for path, sha, mode, kind in
                 verified[d["candidate"]] if kind == "blob"}
        expected_old = None if d["old_blob"] is None else (d["old_blob"], d["old_mode"])
        if before.get(d["path"]) != expected_old:
            raise ResolutionError("prepared old object differs")
        expected = dict(before)
        expected[d["path"]] = (d["new_blob"], "100644")
        if before == after or after != expected:
            raise ResolutionError("prepared tree is not the exact single-path effect")
        return verified

    def _first_use_export(self, repo: Path, identities: dict[str, str]) -> dict[str, list[str]]:
        # Charge each distinct object once before reading it. The serialized
        # descriptor, framing and base64 expansion are checked separately.
        objects = {}
        remaining = self.FIRST_USE_ARTIFACT_LIMIT
        with self._object_batch(repo) as read:
            for sha, kind in identities.items():
                raw = read(sha, kind, remaining=remaining,
                           budget_error="prepared first-use objects exceed budget")
                remaining -= len(raw)
                objects[sha] = [kind, base64.b64encode(raw).decode("ascii")]
        return objects

    def _first_use_load(self, step: PreparedFirstUseStep):
        if not isinstance(step, PreparedFirstUseStep):
            raise ResolutionError("missing prepared first-use evidence")
        path = self._first_use_artifact_path(step.candidate)
        if path.is_symlink() or not path.is_file() or path.stat().st_size > self.FIRST_USE_ARTIFACT_LIMIT:
            raise ResolutionError("prepared artifact is missing or oversized")
        raw = path.read_bytes()
        if self._first_use_digest(raw) != step.artifact_sha256:
            raise ResolutionError("prepared artifact integrity mismatch")
        try:
            artifact = json.loads(raw)
            if artifact["descriptor"] != step.descriptor or artifact["descriptor"]["candidate"] != step.candidate:
                raise ValueError()
            objects = artifact["objects"]
            if not isinstance(objects, dict) or len(objects) > 256:
                raise ValueError()
        except (KeyError, ValueError, TypeError):
            raise ResolutionError("prepared artifact is malformed") from None
        return artifact

    @contextmanager
    def _first_use_restore(self, step):
        import hashlib
        artifact = self._first_use_load(step)
        with tempfile.TemporaryDirectory(prefix="learning-os-first-use-restore-") as name:
            repo = Path(name)
            self._init_repo(repo)
            # Restore every object afresh, but amortize process creation within
            # this one private checkout. Inputs are bounded by the artifact and
            # named only by checked hexadecimal identities, never caller paths.
            inputs = repo / "first-use-objects"
            inputs.mkdir()
            groups = {kind: [] for kind in ("blob", "tree", "commit")}
            for sha, item in artifact["objects"].items():
                kind, encoded = item
                if kind not in {"blob", "tree", "commit"} or not EXACT_COMMIT.fullmatch(sha):
                    raise ResolutionError("prepared object type or identity is invalid")
                try:
                    raw = base64.b64decode(encoded, validate=True)
                except (ValueError, TypeError):
                    raise ResolutionError("prepared object encoding is invalid") from None
                actual = hashlib.sha1(f"{kind} {len(raw)}\0".encode() + raw).hexdigest()
                if actual != sha:
                    raise ResolutionError("prepared Git object integrity mismatch")
                (inputs / sha).write_bytes(raw)
                groups[kind].append(sha)
            for kind, identities in groups.items():
                if not identities:
                    continue
                written = self._git_bytes(
                    "hash-object", "-w", "-t", kind, "--stdin-paths", "--no-filters",
                    cwd=repo,
                    input_bytes="".join(f"first-use-objects/{sha}\n" for sha in identities).encode("ascii"),
                )
                # Exact ordered output rejects missing, extra, reordered and
                # malformed identities; no partially restored batch is usable.
                if written.splitlines() != [sha.encode("ascii") for sha in identities]:
                    raise ResolutionError("restored Git object identity mismatch")
            self._first_use_verify(repo, artifact["descriptor"])
            # Only one parent is needed; its ancestors are already on the remote.
            (repo / ".git" / "shallow").write_text(step.descriptor["parent"] + "\n", encoding="ascii")
            yield repo

    def prepare_first_use_step(self, *, repository_id, branch, path, content,
                               expected_parent, expected_blob, operation_id,
                               step_index, intent_digest, manifest_digest,
                               timestamp) -> PreparedFirstUseStep:
        binding = self._binding(repository_id)
        if binding.writable is not True:
            raise CasConflict("synthetic Instance binding is read-only")
        if not EXACT_COMMIT.fullmatch(str(expected_parent)):
            raise ResolutionError("first-use parent must be exact")
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(operation_id)) or
                type(step_index) is not int or not 0 <= step_index <= 9 or
                any(not re.fullmatch(r"[0-9a-f]{64}", str(x)) for x in (intent_digest, manifest_digest)) or
                not re.fullmatch(r"[0-9]{10} \+0000", str(timestamp))):
            raise ResolutionError("first-use metadata is invalid")
        pure = self._safe_path(path)
        encoded = content.encode("utf-8")
        if len(encoded) > 64 * 1024:
            raise ResolutionError("first-use text exceeds its bounded budget")
        td, repo, parent, branch_ref, _, _ = self._checkout_branch(binding, branch, allow_empty_root=step_index == 0)
        try:
            if parent != expected_parent:
                raise CasConflict("first-use branch head conflict")
            old = self._regular_blob(repo, parent, pure, cas=True)
            if expected_blob is None:
                if old is not None:
                    raise CasConflict("first-use create target already exists")
            elif old != (expected_blob, "100644"):
                raise CasConflict("first-use activation object conflict")
            blob = self._git_bytes("hash-object", "-w", "--stdin", cwd=repo,
                                   input_bytes=encoded).decode().strip()
            self._git_bytes("update-index", "-z", "--index-info", cwd=repo,
                            input_bytes=f"100644 {blob}\t{path}\0".encode())
            tree = self._git("write-tree", cwd=repo)
            metadata = self._first_use_metadata(repository_id, branch_ref, path, operation_id,
                                                step_index, intent_digest, manifest_digest)
            candidate = self._git_bytes("-c", "user.name=Learning OS Synthetic First Use",
                "-c", "user.email=synthetic@learning-os.invalid", "commit-tree", tree,
                "-p", parent, cwd=repo, input_bytes=self._first_use_json(metadata) + b"\n",
                extra_env={"GIT_AUTHOR_DATE": timestamp, "GIT_COMMITTER_DATE": timestamp}).decode().strip()
            d = dict(candidate=candidate, tree=tree, parent=parent,
                     parent_tree=self._commit_tree_sha(repo, parent), path=path,
                     old_blob=None if old is None else old[0],
                     old_mode=None if old is None else old[1], new_blob=blob,
                     metadata=metadata)
            verified = self._first_use_verify(repo, d)
            identities = {parent: "commit", candidate: "commit", tree: "tree", d["parent_tree"]: "tree"}
            for commit in (parent, candidate):
                identities.update({sha: kind for _, sha, _, kind in verified[commit]})
            objects = self._first_use_export(repo, identities)
            artifact = self._first_use_json(dict(descriptor=d, objects=objects))
            if len(artifact) > self.FIRST_USE_ARTIFACT_LIMIT:
                raise ResolutionError("prepared first-use objects exceed budget")
            target = self._first_use_artifact_path(candidate)
            if target.exists() and target.read_bytes() != artifact:
                raise ResolutionError("prepared identity collision")
            self._first_use_atomic(target, artifact)
            self.first_use_trace.append(("objects_durable", step_index, candidate))
            result = PreparedFirstUseStep(candidate, self._first_use_digest(artifact), d)
        finally:
            self._cleanup_checkout_tempdir(td)
        return result

    def publish_first_use_step(self, step, *, authorize):
        with self._first_use_restore(step) as repo:
            d = step.descriptor
            binding = self._binding(d["metadata"]["repository_id"])
            if binding.writable is not True:
                raise CasConflict("synthetic Instance binding is read-only")
            state_path = self._first_use_artifact_path(step.candidate, "publisher")
            if state_path.exists() and state_path.read_bytes() != b"finished":
                raise ResolutionError("old publisher is not proven drained")
            authorize()
            ref = d["metadata"]["canonical_ref"]
            self._git("remote", "add", "origin", binding.remote, cwd=repo)
            self._first_use_atomic(state_path, b"started")
            self.first_use_trace.append(("publish_start", d["metadata"]["step_index"], step.candidate))
            # On transport exceptions keep started. No timeout/kill implies drain.
            self._git("push", "-q", f'--force-with-lease={ref}:{d["parent"]}',
                      "origin", f'{step.candidate}:{ref}', cwd=repo, cas=True, binding=binding)
            self._first_use_atomic(state_path, b"finished")
            self.first_use_trace.append(("remote_accepted", d["metadata"]["step_index"], step.candidate))

    def inspect_first_use_step(self, step):
        with self._first_use_restore(step):
            d = step.descriptor
            repository_id = d["metadata"]["repository_id"]
            ref = d["metadata"]["canonical_ref"]
            head = self.resolve_ref(repository_id, ref)
            self.first_use_trace.append(("inspect", d["metadata"]["step_index"], head))
            if head == step.candidate:
                # Trusted Git identity contains path/blob/mode, not local stat.
                td, repo, actual = self._checkout(self._binding(repository_id), head)
                try:
                    if actual != step.candidate or self._commit_tree_sha(repo, actual) != d["tree"]:
                        return "outcome_unknown"
                finally:
                    self._cleanup_checkout_tempdir(td)
                return "applied"
            if head != d["parent"]:
                return "conflict"
            publisher = self._first_use_artifact_path(step.candidate, "publisher")
            if not publisher.exists() or publisher.read_bytes() == b"finished":
                return "not_applied"
            return "outcome_unknown"

    def preflight_first_use(self, repository_id, ref, documents, *, operation_id):
        """Read-only admission before permanently reserving the first-use slot.

        A conservative envelope includes the first parent commit (not merely
        README), all ten rendered blobs, both generated commits and both trees.
        No speculative commits or persistent cache are created by this check.
        """
        binding = self._binding(repository_id)
        if binding.writable is not True:
            raise CasConflict("synthetic Instance binding is read-only")
        branch_ref = self._branch_ref(ref)
        if len(documents) != 10 or len({path for path, _ in documents[:9]}) != 9 or documents[9][0] != documents[7][0]:
            raise ResolutionError("first-use document set is invalid")
        paths = {"README.md", *(path for path, _ in documents)}
        components = [part for path in paths for part in self._safe_path(path).parts]
        if len(components) > 37 or any(len(part.encode("utf-8")) > 64 for part in components):
            raise ResolutionError("first-use paths exceed artifact envelope")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", str(operation_id)):
            raise ResolutionError("first-use metadata is invalid")
        for index, (path, content) in enumerate(documents):
            if len(content.encode("utf-8")) > 64 * 1024:
                raise ResolutionError("first-use text exceeds its bounded budget")
            metadata = self._first_use_metadata(repository_id, branch_ref, path, operation_id,
                                                index, "0" * 64, "0" * 64)
            # The populated descriptor is at least as large as any actual step.
            descriptor = dict(candidate="0" * 40, tree="0" * 40, parent="0" * 40,
                parent_tree="0" * 40, path=path, old_blob="0" * 40, old_mode="100644",
                new_blob="0" * 40, metadata=metadata)
            if len(self._first_use_json(descriptor)) > 8192:
                raise ResolutionError("first-use metadata exceeds artifact envelope")
        # <=37 path components bound two trees to 2*37*(32+64) <8 KiB.
        # <=128 objects covers these trees, ten blobs, README and two commits.
        # A descriptor <=8 KiB also bounds each generated commit below16 KiB.
        raw_bound = self.FIRST_USE_BASELINE_LIMIT + 10 * 64 * 1024 + 2 * 16384 + 8192
        artifact_bound = (4 * raw_bound + 2) // 3 + 128 * (64 + 4) + 8192 + 128
        if artifact_bound > self.FIRST_USE_ARTIFACT_LIMIT:
            raise ResolutionError("first-use artifact envelope exceeds budget")
        td, repo, commit, _, _, _ = self._checkout_branch(binding, branch_ref, allow_empty_root=True)
        try:
            tree, objects = self._commit_objects(repo, commit, allow_empty_root=True)
            entries = [item[:3] for item in objects if item[3] == "blob"]
            if any(path != "README.md" for path, _, _ in entries):
                raise ResolutionError("object_conflict")
            identities = {commit: "commit", tree: "tree", **{sha: "blob" for _, sha, _ in entries}}
            payload = 0
            headers = self._object_headers(repo, list(identities))
            for expected, (actual, size) in zip(identities.values(), headers):
                if actual != expected:
                    raise ResolutionError("Git object header is invalid")
                payload += size
            if payload > self.FIRST_USE_BASELINE_LIMIT:
                raise ResolutionError("first-use baseline objects exceed artifact budget")
            return dict(head=commit, tree=tree, entries=entries)
        finally:
            self._cleanup_checkout_tempdir(td)


class GitHubApiProvider:
    """Bounded REST materializer; legacy blob-CAS writes require host opt-in.

    Exact branch-head CAS remains unsupported, so this provider is not a
    replacement for GitCliProvider on broker-authorized write paths.
    """
    def __init__(
        self,
        token: str | None = None,
        api_url: str = "https://api.github.com",
        *,
        writable_repository_ids: tuple[int, ...] = (),
    ):
        # Host-owned opt-in for legacy blob-CAS callers; never inferred from
        # token scope, repository content, or a successful read.
        self.writable_repository_ids = frozenset(
            _positive_id(value, "writable_repository_ids")
            for value in writable_repository_ids
        )
        self.token = token or os.environ.get("LEARNING_OS_GITHUB_TOKEN")
        self.api_url = api_url.rstrip("/")
        self._tempdirs: list[tempfile.TemporaryDirectory] = []
        self._tempdirs_lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        first_error = None
        with self._tempdirs_lock:
            if self._closed:
                return
            self._closed = True
            while self._tempdirs:
                tempdir = self._tempdirs.pop()
                try:
                    tempdir.cleanup()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        if first_error is not None:
            raise ResolutionError("repository provider cleanup failed") from first_error

    def release_materialization(
        self, snapshot: MaterializedRepository
    ) -> None:
        target = snapshot.root.resolve()
        owned = None
        with self._tempdirs_lock:
            for tempdir in self._tempdirs:
                if Path(tempdir.name).resolve() == target:
                    owned = tempdir
                    self._tempdirs.remove(tempdir)
                    break
        if owned is not None:
            owned.cleanup()

    @staticmethod
    def _read_bounded(response, limit: int, where: str) -> bytes:
        """Bound actual bytes, including responses without Content-Length."""
        data = bytearray()
        while True:
            chunk = response.read(min(64 * 1024, limit - len(data) + 1))
            if not chunk:
                return bytes(data)
            data.extend(chunk)
            if len(data) > limit:
                raise ResolutionError(f"{where} exceeds the byte limit")

    def _request(self, method: str, path: str, payload: dict | None = None) -> object:
        body = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(self.api_url + path, data=body, method=method)
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "learning-os-v0.4-runtime")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        if body is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(self._read_bounded(
                    response, 2 * MAX_TEXT_BLOB_BYTES, "GitHub JSON response"
                ).decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (409, 412, 422):
                raise CasConflict(f"GitHub rejected compare-and-swap ({exc.code})") from None
            raise ResolutionError(f"GitHub request failed ({exc.code})") from None
        except (urllib.error.URLError, TimeoutError, UnicodeError, json.JSONDecodeError) as exc:
            raise ResolutionError(f"GitHub request failed: {exc.__class__.__name__}") from None

    def _request_bytes(self, path: str) -> bytes:
        request = urllib.request.Request(self.api_url + path, method="GET")
        request.add_header("Accept", "application/vnd.github+json")
        request.add_header("X-GitHub-Api-Version", "2022-11-28")
        request.add_header("User-Agent", "learning-os-v0.4-runtime")
        if self.token:
            request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return self._read_bounded(
                    response, MAX_FETCH_OBJECT_BYTES, "GitHub archive response"
                )
        except urllib.error.HTTPError as exc:
            raise ResolutionError(f"GitHub archive request failed ({exc.code})") from None
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ResolutionError(f"GitHub archive request failed: {exc.__class__.__name__}") from None

    def _repo(self, repository_id: int) -> dict:
        _positive_id(repository_id, "repository_id")
        data = self._request("GET", f"/repositories/{repository_id}")
        if not isinstance(data, dict) or data.get("id") != repository_id:
            raise ResolutionError("GitHub repository numeric identity mismatch")
        return data

    def _commit(self, full_name: str, ref: str) -> str:
        quoted = urllib.parse.quote(ref, safe="")
        data = self._request("GET", f"/repos/{full_name}/commits/{quoted}")
        sha = data.get("sha") if isinstance(data, dict) else None
        if not isinstance(sha, str) or not EXACT_COMMIT.fullmatch(sha):
            raise ResolutionError("GitHub did not return an exact commit")
        return sha

    @staticmethod
    def _safe_output(root: Path, repository_path: str) -> Path:
        pure = GitCliProvider._safe_path(repository_path)
        if not pure.parts:
            raise ResolutionError("repository tree contains an unsafe path")
        output = root.joinpath(*pure.parts)
        output.parent.mkdir(parents=True, exist_ok=True)
        return output

    @staticmethod
    def _archive_files(bundle: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, str]]:
        """Validate the complete namespace and expansion budget before writing."""
        entries = bundle.infolist()
        if len(entries) > MAX_SNAPSHOT_TREE_ENTRIES:
            raise ResolutionError("GitHub archive exceeds the entry limit")
        prefix = None
        total_size = total_path_bytes = namespace_bytes = 0
        explicit_paths: set[str] = set()
        namespaces: tuple[dict[str, tuple[str, bool]], ...] = ({}, {})
        files: list[tuple[zipfile.ZipInfo, str]] = []
        for entry in entries:
            name = entry.filename
            if entry.orig_filename != name or entry.flag_bits & 1:
                raise ResolutionError("GitHub archive entry is malformed or encrypted")
            is_dir = entry.is_dir()
            raw = name[:-1] if is_dir else name
            pure = GitCliProvider._safe_path(raw)
            if not pure.parts:
                raise ResolutionError("GitHub archive path is malformed")
            if prefix is None:
                prefix = pure.parts[0]
            if pure.parts[0] != prefix:
                raise ResolutionError("GitHub archive has an ambiguous root")
            mode = (entry.external_attr >> 16) & 0o170000
            if mode not in ((0, 0o040000) if is_dir else (0, 0o100000)):
                raise ResolutionError("snapshot archive contains a non-regular entry")
            if raw in explicit_paths:
                raise ResolutionError("GitHub archive contains duplicate entries")
            explicit_paths.add(raw)
            if len(pure.parts) == 1:
                if not is_dir:
                    raise ResolutionError("GitHub archive path is malformed")
                continue
            parts = pure.parts[1:]
            rel = "/".join(parts)
            path_bytes = len(rel.encode("utf-8"))
            total_path_bytes += path_bytes
            if (
                len(parts) > MAX_SNAPSHOT_PATH_DEPTH
                or path_bytes > MAX_SNAPSHOT_PATH_BYTES
                or any(len(part.encode("utf-8")) > MAX_SNAPSHOT_PATH_COMPONENT_BYTES for part in parts)
                or total_path_bytes > MAX_SNAPSHOT_EXPANDED_PATH_BYTES
            ):
                raise ResolutionError("GitHub archive exceeds the path budget")
            for depth in range(1, len(parts) + 1):
                partial = "/".join(parts[:depth])
                leaf_file = depth == len(parts) and not is_dir
                keys = GitCliProvider._portable_snapshot_keys(partial)
                if keys[0] not in namespaces[0]:
                    namespace_bytes += len(partial.encode("utf-8"))
                    if (
                        len(namespaces[0]) >= MAX_SNAPSHOT_TREE_ENTRIES
                        or namespace_bytes > MAX_SNAPSHOT_EXPANDED_PATH_BYTES
                    ):
                        raise ResolutionError("GitHub archive expanded namespace exceeds its budget")
                for namespace, key in zip(namespaces, keys):
                    previous = namespace.get(key)
                    if previous is not None and (previous[0] != partial or previous[1] != leaf_file):
                        raise ResolutionError("GitHub archive has a portable path collision")
                    namespace[key] = (partial, leaf_file)
            if not is_dir:
                if entry.file_size > MAX_SNAPSHOT_BLOB_BYTES:
                    raise ResolutionError("GitHub archive file exceeds the size budget")
                total_size += entry.file_size
                if total_size > MAX_SNAPSHOT_TOTAL_BLOB_BYTES:
                    raise ResolutionError("GitHub archive exceeds the total-size budget")
                files.append((entry, rel))
        if not files:
            raise ResolutionError("GitHub archive contains no regular files")
        return files

    def resolve_ref(self, repository_id: int, ref: str) -> str:
        repo = self._repo(repository_id)
        full_name = _nonempty(repo.get("full_name"), "repository.full_name")
        return self._commit(full_name, ref)

    def materialize(self, repository_id: int, ref: str) -> MaterializedRepository:
        with self._tempdirs_lock:
            if self._closed:
                raise ResolutionError("repository provider is closed")
        repo = self._repo(repository_id)
        full_name = _nonempty(repo.get("full_name"), "repository.full_name")
        commit = self._commit(full_name, ref)
        archive = self._request_bytes(f"/repos/{full_name}/zipball/{commit}")
        td = tempfile.TemporaryDirectory(prefix="learning-os-snapshot-")
        root = Path(td.name)
        try:
            if len(archive) > MAX_FETCH_OBJECT_BYTES:
                raise ResolutionError("GitHub archive exceeds the byte limit")
            with zipfile.ZipFile(BytesIO(archive)) as bundle:
                files = self._archive_files(bundle)
                for entry, rel in files:
                    output = self._safe_output(root, rel)
                    with bundle.open(entry) as source, output.open("xb") as target:
                        written = 0
                        while True:
                            chunk = source.read(min(64 * 1024, entry.file_size - written + 1))
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > entry.file_size or written > MAX_SNAPSHOT_BLOB_BYTES:
                                raise ResolutionError("GitHub archive expanded beyond its size budget")
                            target.write(chunk)
                        if written != entry.file_size:
                            raise ResolutionError("GitHub archive entry size is inconsistent")
        except zipfile.BadZipFile:
            td.cleanup()
            raise ResolutionError("GitHub archive is not a valid ZIP") from None
        except Exception:
            td.cleanup()
            raise
        with self._tempdirs_lock:
            if self._closed:
                td.cleanup()
                raise ResolutionError("repository provider closed during materialization")
            self._tempdirs.append(td)
        return MaterializedRepository(
            root,
            repository_id,
            commit,
            full_name,
            paths=tuple(rel for _, rel in files),
        )

    def read_materialized_text(
        self, snapshot: MaterializedRepository, path: str
    ) -> tuple[str, str]:
        text, blob_sha, commit = self.read_text(
            snapshot.repository_id, snapshot.commit_sha, path
        )
        if commit != snapshot.commit_sha:
            raise ResolutionError(
                "GitHub materialized content provenance changed"
            )
        return text, blob_sha

    def read_text(self, repository_id: int, ref: str, path: str) -> tuple[str, str, str]:
        pure = GitCliProvider._safe_path(path)
        if not pure.parts:
            raise ResolutionError("GitHub text path must identify a file")
        repo = self._repo(repository_id)
        full_name = _nonempty(repo.get("full_name"), "repository.full_name")
        commit = self._commit(full_name, ref)
        quoted_path = urllib.parse.quote(pure.as_posix(), safe="/")
        quoted_commit = urllib.parse.quote(commit, safe="")
        data = self._request(
            "GET",
            f"/repos/{full_name}/contents/{quoted_path}?ref={quoted_commit}",
        )
        if (not isinstance(data, dict) or data.get("type") != "file"
                or data.get("encoding") != "base64"):
            raise ResolutionError("GitHub content response is not a base64 file")
        blob_sha = data.get("sha")
        if not isinstance(blob_sha, str) or not EXACT_COMMIT.fullmatch(blob_sha):
            raise ResolutionError("GitHub content returned no exact blob SHA")
        encoded = data.get("content")
        if not isinstance(encoded, str):
            raise ResolutionError("GitHub content is not valid base64")
        # GitHub wraps base64 with newlines. Accept CR/LF, not arbitrary junk
        # silently discarded by b64decode's permissive default.
        encoded = encoded.replace("\r", "").replace("\n", "")
        if len(encoded) > 4 * ((MAX_TEXT_BLOB_BYTES + 2) // 3):
            raise ResolutionError("GitHub text exceeds the Runtime read limit")
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (TypeError, ValueError):
            raise ResolutionError("GitHub content is not valid base64") from None
        if len(raw) > MAX_TEXT_BLOB_BYTES:
            raise ResolutionError("GitHub text exceeds the Runtime read limit")
        # validate=True checks alphabet/padding placement, not unused pad bits.
        # Compare the canonical encoding after accepting only CR/LF wrapping.
        if base64.b64encode(raw).decode("ascii") != encoded:
            raise ResolutionError("GitHub content is not canonical base64")
        try:
            text = raw.decode("utf-8")
        except UnicodeError:
            raise ResolutionError("GitHub content is not valid UTF-8") from None
        return text, blob_sha, commit

    def update_text(
        self,
        repository_id: int,
        branch: str,
        path: str,
        content: str,
        expected_blob_sha: str,
        message: str,
        expected_ref_sha: str | None = None,
    ) -> str:
        if expected_ref_sha is not None:
            raise CasConflict(
                "exact branch-head CAS is unsupported by GitHub REST provider"
            )
        _positive_id(repository_id, "repository_id")
        if repository_id not in self.writable_repository_ids:
            raise GuardRejected("GitHub repository binding is read-only")
        GitCliProvider._safe_path(path)
        if len(content.encode("utf-8")) > MAX_TEXT_BLOB_BYTES:
            raise GuardRejected("GitHub write exceeds the text byte limit")
        repo = self._repo(repository_id)
        full_name = _nonempty(repo.get("full_name"), "repository.full_name")
        if not EXACT_COMMIT.fullmatch(str(expected_blob_sha)):
            raise CasConflict("expected blob SHA must be exact")

        quoted_path = urllib.parse.quote(path, safe="/")
        data = self._request(
            "PUT",
            f"/repos/{full_name}/contents/{quoted_path}",
            {
                "message": message,
                "content": base64.b64encode(
                    content.encode("utf-8")
                ).decode("ascii"),
                "sha": expected_blob_sha,
                "branch": branch,
            },
        )
        commit = data.get("commit") if isinstance(data, dict) else None
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not EXACT_COMMIT.fullmatch(sha):
            raise CasConflict("GitHub update returned no exact commit")
        return sha


    def create_text(
        self,
        repository_id: int,
        branch: str,
        path: str,
        content: str,
        message: str,
        expected_ref_sha: str | None = None,
    ) -> str:
        if expected_ref_sha is not None:
            raise CasConflict(
                "exact branch-head CAS is unsupported by GitHub REST provider"
            )
        raise GuardRejected(
            "GitHub REST provider does not expose create-only Runtime writes"
        )
