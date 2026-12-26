"""Exact-range Integration, independent review, I2 landing, and recovery."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from . import worktree_location as location
from .changes import (
    change_evidence_complete,
    change_record_path,
    contract_record_path,
    contract_records,
    legacy_change_dependency_ids,
    load_change_record,
    load_contract_record,
    locate_change_evidence,
    normalize_change_dependencies,
    require_physical_change_evidence,
    validate_contract,
)
from .core import HarnessError, SCHEMA_VERSION, atomic_create_json, atomic_write_json, canonical_id, file_fingerprint, git, git_baseline_relation, git_value, is_within, read_json, safe_relative, stable_hash, tree_junctions, utc_now
from .links import detach_worktree_links
from .project import project_context, require_skill
from .registry import bound_records, lane_id, registry_root
from .reviews import validate_integration_review
from .transactions import durable_atomic_write_json, acquire_writer, guard_project_skill, release_writer, writer_lock_path

def integration_record_path(skill_root: Path, integration_id: str) -> Path:
    identifier = canonical_id(integration_id, "Integration id")
    return registry_root(skill_root) / "integrations" / f"{identifier}.json"

def load_integration_record(skill_root: Path, integration_id: str, *, required: bool = False) -> dict[str, Any]:
    identifier = canonical_id(integration_id, "Integration id")
    value = read_json(integration_record_path(skill_root, identifier), {})
    if not value:
        if required:
            raise HarnessError(f"Unknown Integration: {identifier}")
        return {}
    if not isinstance(value, dict) or value.get("integration_id") != identifier:
        raise HarnessError(f"Integration record id mismatch: {identifier}")
    change_ids = value.get("change_ids", [])
    if not isinstance(change_ids, list):
        raise HarnessError(f"Integration record has invalid change_ids: {identifier}")
    for change_id in change_ids:
        if canonical_id(change_id, "Integration Change id") != change_id:
            raise HarnessError(f"Integration record has non-canonical Change id: {identifier}")
    return value

def integration_records(skill_root: Path) -> list[dict[str, Any]]:
    return bound_records(registry_root(skill_root) / "integrations", "integration_id", "Integration")

def integration_review_report(
    report_path: str,
    record: dict[str, Any],
    candidate_commit: str,
) -> dict[str, Any]:
    try:
        return validate_integration_review(report_path, record, candidate_commit, canonical_id)
    except ValueError as exc:
        raise HarnessError(str(exc)) from exc

def refresh_baseline_from_canonical(
    skill_root: Path,
    context: dict[str, Any],
) -> dict[str, Any]:
    path = registry_root(skill_root) / "baseline.json"
    baseline = read_json(path, {})
    canonical_branch = baseline.get("canonical_branch")
    if context.get("branch") != canonical_branch:
        return baseline
    if git(context["project_root"], "status", "--porcelain").stdout.strip():
        raise HarnessError("Canonical worktree must be clean before Integration starts.")
    current = context.get("head")
    previous = baseline.get("canonical_commit")
    if current and previous and current != previous:
        relation = git_baseline_relation(context["project_root"], previous, current)
        if relation != "canonical_advanced":
            raise HarnessError(
                f"Canonical branch relation to the Registry baseline is {relation}; audit it before Integration."
            )
        baseline["canonical_commit"] = current
        baseline["updated_at"] = utc_now()
        atomic_write_json(path, baseline)
    return baseline

def exact_change_commits(project_root: Path, change: dict[str, Any]) -> list[str]:
    base = change.get("base_commit")
    completion = change.get("completion_commit")
    if not base or not completion:
        raise HarnessError(f"Change has no exact base/completion range: {change.get('change_id')}")
    if git(project_root, "cat-file", "-e", f"{base}^{{commit}}", check=False).returncode != 0:
        raise HarnessError(f"Base commit is unavailable for {change.get('change_id')}: {base}")
    if git(project_root, "cat-file", "-e", f"{completion}^{{commit}}", check=False).returncode != 0:
        raise HarnessError(f"Completion commit is unavailable: {completion}")
    if git(project_root, "merge-base", "--is-ancestor", base, completion, check=False).returncode != 0:
        raise HarnessError(f"Completion commit is not descended from base for {change.get('change_id')}.")
    output = git(project_root, "rev-list", "--reverse", "--topo-order", f"{base}..{completion}").stdout
    commits = [line.strip() for line in output.splitlines() if line.strip()]
    if not commits:
        raise HarnessError(f"Change has an empty commit range: {change.get('change_id')}")
    for commit in commits:
        parent_line = git(project_root, "rev-list", "--parents", "-n", "1", commit).stdout.split()
        if len(parent_line) > 2:
            raise HarnessError(
                f"Change {change.get('change_id')} contains merge commit {commit}; use a linear Change range."
            )
    return commits


def json_content_digest(value: Any) -> str:
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return stable_hash(serialized, 64)


def completed_change_snapshot(skill_root: Path, change_id: str) -> dict[str, Any]:
    change = load_change_record(skill_root, change_id, required=True)
    if change.get("status") != "completed":
        raise HarnessError(f"Evidence dependency is not completed: {change_id}")
    if change.get("validation_passed") is not True:
        raise HarnessError(f"Evidence dependency validation did not pass: {change_id}")
    if change.get("evidence_complete") is not True:
        raise HarnessError(f"Evidence dependency is not evidence-complete: {change_id}")
    state, evidence_path = locate_change_evidence(skill_root, change_id)
    if state != "archive" or evidence_path is None:
        raise HarnessError(f"Completed evidence dependency has no immutable archive: {change_id}")
    require_physical_change_evidence(evidence_path, "Evidence dependency archive")
    complete, missing = change_evidence_complete(evidence_path)
    if not complete:
        raise HarnessError(
            f"Evidence dependency archive is incomplete for {change_id}: {'; '.join(missing)}"
        )
    evidence_files = [path for path in evidence_path.rglob("*") if path.is_file()]
    contract = load_contract_record(skill_root, change_id)
    return {
        "change_id": change_id,
        "change_record_digest": json_content_digest(change),
        "evidence_digest": file_fingerprint(evidence_files, evidence_path),
        "contract_digest": json_content_digest(contract) if contract else None,
    }


def dependency_correction(
    skill_root: Path,
    target_change_id: str,
    target_contract: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    legacy_ids = legacy_change_dependency_ids(target_contract)
    matches = [
        item for item in contract_records(skill_root)
        if item.get("kind") == "dependency_classification"
        and item.get("classifies_change_id") == target_change_id
    ]
    if len(matches) != 1:
        detail = "missing" if not matches else "ambiguous"
        raise HarnessError(
            f"Historical dependency classification for {target_change_id} is {detail}; "
            "exactly one completed correction Change is required."
        )
    correction_contract = dict(matches[0])
    correction_change_id = correction_contract["change_id"]
    validate_contract(correction_contract, correction_change_id)
    dependencies = correction_contract["change_dependencies"]
    if [item["change_id"] for item in dependencies] != legacy_ids:
        raise HarnessError(
            f"Dependency classification for {target_change_id} does not exactly match its legacy ids."
        )
    authorization = completed_change_snapshot(skill_root, correction_change_id)
    return dependencies, {
        "dependent_change_id": target_change_id,
        "source": "dependency_classification",
        "legacy_contract_digest": json_content_digest(target_contract),
        "declaration_authorization": completed_change_snapshot(skill_root, target_change_id),
        "correction_change_id": correction_change_id,
        "correction_contract_digest": json_content_digest(correction_contract),
        "correction_authorization": authorization,
        "dependencies": dependencies,
    }


def dependency_declaration(
    skill_root: Path,
    change_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    contract = load_contract_record(skill_root, change_id)
    if not contract:
        return [], {
            "dependent_change_id": change_id,
            "source": "no_contract",
            "contract_digest": None,
            "dependencies": [],
        }
    if contract.get("kind") == "dependency_classification":
        raise HarnessError(f"Dependency classification Change cannot be selected for Integration: {change_id}")
    if "depends_on_changes" in contract:
        if "change_dependencies" in contract:
            raise HarnessError(
                f"Dependency classification is ambiguous for {change_id}: both fields are present."
            )
        return dependency_correction(skill_root, change_id, contract)
    normalized_contract = dict(contract)
    validate_contract(normalized_contract, change_id)
    dependencies = normalize_change_dependencies(normalized_contract.get("change_dependencies", []))
    return dependencies, {
        "dependent_change_id": change_id,
        "source": "contract",
        "contract_digest": json_content_digest(contract),
        "declaration_authorization": completed_change_snapshot(skill_root, change_id),
        "dependencies": dependencies,
    }


def resolve_change_dependencies(
    skill_root: Path,
    selected: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str]:
    by_id = {item["change_id"]: item for item in selected}
    integration_edges: dict[str, set[str]] = {}
    declarations: list[dict[str, Any]] = []
    evidence_required_by: dict[str, set[str]] = {}
    for item in selected:
        change_id = item["change_id"]
        dependencies, declaration = dependency_declaration(skill_root, change_id)
        declarations.append(declaration)
        integration_edges[change_id] = set()
        for dependency in dependencies:
            dependency_id = dependency["change_id"]
            if dependency["kind"] == "evidence":
                evidence_required_by.setdefault(dependency_id, set()).add(change_id)
                continue
            if dependency_id in by_id:
                integration_edges[change_id].add(dependency_id)
                continue
            dependency_change = load_change_record(skill_root, dependency_id, required=True)
            if (
                dependency_change.get("integration_status") != "integrated"
                or not dependency_change.get("integrated_by")
            ):
                raise HarnessError(
                    f"Change {change_id} has an integration dependency that is neither selected "
                    f"nor integrated: {dependency_id}"
                )
            integrated_by = canonical_id(
                dependency_change["integrated_by"], "Dependency Integration id",
            )
            integration = load_integration_record(skill_root, integrated_by, required=True)
            if integration.get("status") != "integrated" or dependency_id not in integration.get("change_ids", []):
                raise HarnessError(
                    f"Integrated dependency record does not bind Change {dependency_id}: {integrated_by}"
                )

    remaining = list(selected)
    ordered: list[dict[str, Any]] = []
    ordered_ids: set[str] = set()
    while remaining:
        progressed = False
        for item in list(remaining):
            if integration_edges[item["change_id"]] <= ordered_ids:
                ordered.append(item)
                ordered_ids.add(item["change_id"])
                remaining.remove(item)
                progressed = True
        if not progressed:
            cycle = ", ".join(item["change_id"] for item in remaining)
            raise HarnessError(f"Integration dependency cycle among: {cycle}")

    evidence_dependencies = []
    for dependency_id, required_by in sorted(evidence_required_by.items()):
        snapshot = completed_change_snapshot(skill_root, dependency_id)
        snapshot.update({
            "required_status": "completed",
            "validation_passed": True,
            "evidence_complete": True,
            "required_by": sorted(required_by),
        })
        evidence_dependencies.append(snapshot)
    declarations.sort(key=lambda item: item["dependent_change_id"])
    binding = {
        "dependency_declarations": declarations,
        "satisfied_evidence_dependencies": evidence_dependencies,
    }
    return ordered, declarations, evidence_dependencies, json_content_digest(binding)


def revalidate_dependency_bindings(skill_root: Path, record: dict[str, Any]) -> None:
    selected = [
        load_change_record(skill_root, change_id, required=True)
        for change_id in record["change_ids"]
    ]
    ordered, declarations, evidence_dependencies, digest = resolve_change_dependencies(
        skill_root, selected,
    )
    if [item["change_id"] for item in ordered] != record["change_ids"]:
        raise HarnessError("Integration dependency order changed after staging.")
    if (
        declarations != record.get("dependency_declarations")
        or evidence_dependencies != record.get("satisfied_evidence_dependencies")
        or digest != record.get("dependency_binding_digest")
    ):
        raise HarnessError("Integration evidence or dependency classification changed after staging.")


def parse_completion_commit_overrides(values: list[str], change_ids: set[str]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for value in values:
        change_id, separator, commit = value.partition("=")
        if not separator or not commit.strip():
            raise HarnessError("Integration completion commits must use <change-id>=<sha>.")
        identifier = canonical_id(change_id.strip(), "Integration completion Change id")
        if identifier not in change_ids:
            raise HarnessError(f"Completion commit was provided for an unselected Change: {identifier}")
        if identifier in overrides:
            raise HarnessError(f"Completion commit was provided more than once for Change: {identifier}")
        overrides[identifier] = commit.strip()
    return overrides

def portable_error(error: Exception) -> str:
    detail = str(error)
    if any(char in detail for char in "/\\\r\n"):
        return f"{type(error).__name__} during Integration. Inspect local diagnostics with project doctor."
    return detail


def require_portable_evidence(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            require_portable_evidence(key)
            require_portable_evidence(item)
    elif isinstance(value, list):
        for item in value:
            require_portable_evidence(item)
    elif isinstance(value, str) and re.search(r"""(?i)(?:^|[\s="'(])(?:[a-z]:[\\/]|/[^/\s]|\\\\)""", value):
        raise HarnessError("Use portable relative paths in Integration validation and review evidence.")


def checkout(context: dict, skill: Path, record: dict, args: argparse.Namespace) -> Path:
    selected = location.resolve(context, skill, record, args)
    if "location" not in record:
        # Make migration retryable across marker, binding and Registry writes.
        record["location"] = location.new_location(selected.internal)
        record["location"]["binding_id"] = json_content_digest([
            context["project_id"], record["integration_id"], record.get("created_at"),
            record["canonical_base"], record.get("external_checkout"),
        ])[:32]
        location.bind_checkout(context, skill, record, selected, legacy=True)
        atomic_write_json(integration_record_path(skill, record["integration_id"]), record)
    intent = location.read_binding(context, record).get("action")
    if intent and intent != args.action:
        raise HarnessError(f"Resume interrupted Integration {intent} before any other operation.")
    return selected.path


def describe_checkout(context: dict, skill: Path, record: dict, args: argparse.Namespace) -> dict:
    if record.get("status") in location.TERMINAL:
        return {**record, "binding_status": "terminal"}
    try:
        selected = location.resolve(context, skill, record, args)
        state = location.read_binding(context, record)["stage"] if "location" in record else "legacy"
        return {**record, "resolved_worktree": str(selected.path),
                "location_source": selected.source, "binding_status": state}
    except (HarnessError, OSError) as exc:
        return {**record, "binding_status": "unverified", "worktree_error": str(exc)}


def check_visible_index(worktree: Path) -> None:
    # Both status and worktree remove can overlook edits hidden by these index flags.
    for entry in git(worktree, "ls-files", "-v", "-z").stdout.split("\0"):
        if entry and (entry[0].islower() or entry[0] == "S"):
            if entry[0].islower() or os.path.lexists(worktree / entry[2:]):
                raise HarnessError("Inspect assume-unchanged or skip-worktree files before Integration cleanup.")


def conflict_snapshot(worktree: Path) -> str | None:
    """Bind automatic cherry-pick cancellation to the untouched conflict, including the index."""
    staged = git(worktree, "ls-files", "--stage", "-z").stdout
    changed = git(worktree, "diff", "--no-ext-diff", "--name-only", "-z").stdout
    digest = hashlib.sha256(staged.encode("utf-8"))
    for name in sorted(set(changed.split("\0")) - {""}):
        if "\ufffd" in name or "\n" in name or "\\" in name:
            return None
        path = worktree / safe_relative(name, "Conflict file")
        if path.is_symlink() or not path.is_file() or not is_within(path, worktree):
            return None
        digest.update(name.encode("utf-8") + b"\0")
        with path.open("rb") as stream:
            content = hashlib.sha256()
            for block in iter(lambda: stream.read(65536), b""):
                content.update(block)
            digest.update(content.digest())
    return digest.hexdigest()


def remove_integration_worktree(context: dict, skill: Path, record: dict, args: argparse.Namespace,
                                *, abort: bool) -> None:
    path = checkout(context, skill, record, args)
    file = location.binding_file(context, record["integration_id"])
    binding = location.read_binding(context, record)
    action = "abort" if abort else "complete"
    if binding.get("action", action) != action:
        raise HarnessError("An interrupted cleanup must resume its original operation.")
    branch = record["branch"]
    if os.path.lexists(path):
        head = git_value(path, "rev-parse", "HEAD")
        expected = location.cleanup_head(record, action)
        check_visible_index(path)
        if abort and record.get("status") == "conflict":
            conflict = record["conflicts"][-1]
            pending = git_value(path, "rev-parse", "--verify", "CHERRY_PICK_HEAD")
            if pending:
                if head != expected or pending != conflict["commit"]:
                    raise HarnessError("Unexpected Git conflict operation. Refusing to abort.")
                if not conflict.get("snapshot") or conflict_snapshot(path) != conflict["snapshot"]:
                    raise HarnessError("Conflict files or index changed. Preserve local edits and finish "
                                       "or cancel the cherry-pick explicitly before retrying.")
                git(path, "cherry-pick", "--abort")
        if head != expected:
            raise HarnessError("Integration branch has unexpected commits. Preserve and inspect them before cleanup.")
        if binding.get("cleanup_head", head) != head:
            raise HarnessError("Cleanup target changed since the previous attempt.")
        binding.update(stage="detaching", cleanup_head=head, action=action)
        durable_atomic_write_json(file, binding)
        location.resolve(context, skill, record, args)
        detach_worktree_links(path, skill)
        junctions = tree_junctions(path)
        if junctions:
            relative = [item.relative_to(path).as_posix() for item in junctions]
            raise HarnessError("Integration worktree still contains directory junctions: " + ", ".join(relative))
        from .hooks import pristine_hook
        status = git(path, "status", "--porcelain", "--ignored", "-uall", "-z").stdout
        if any(row and not (row.startswith("!! ") and pristine_hook(path, skill.name, row[3:]))
               for row in status.split("\0")):
            raise HarnessError("Integration contains changes or ignored files. Inspect them before retrying cleanup.")
        location.resolve(context, skill, record, args)
        if location.branch_tip(context, branch) != head:
            raise HarnessError("Integration branch changed before worktree removal.")
        binding["stage"] = "removing"
        durable_atomic_write_json(file, binding)
        result = git(context["project_root"], "worktree", "remove", str(path), check=False)
        if result.returncode:
            raise HarnessError(f"Git could not remove the Integration worktree: {(result.stderr or result.stdout).strip()}")
    location.resolve(context, skill, record, args)
    if os.path.lexists(path):
        raise HarnessError("Worktree still exists after removal.")
    if binding["stage"] == "removing":
        binding["stage"] = "removed"
        durable_atomic_write_json(file, binding)
    tip = location.branch_tip(context, branch)
    if tip is not None:
        if (binding["stage"] != "removed" or tip != binding["cleanup_head"]
                or location.registration(context, record, path) is not None):
            raise HarnessError("Refusing to delete a replaced or checked-out Integration branch.")
        # Delete only our exact, unregistered ref. Never follow a symbolic ref.
        git(context["project_root"], "update-ref", "--no-deref", "-d", "refs/heads/" + branch, tip)
    if location.branch_tip(context, branch) is not None:
        raise HarnessError("Integration branch cleanup is incomplete.")
    require_skill(context, args)
    binding["stage"] = "cleaned"
    durable_atomic_write_json(file, binding)


@guard_project_skill
def integrate_start(args: argparse.Namespace) -> dict[str, Any]:
    context = project_context(Path(args.project_root))
    if context["mode"] != "multi_lane":
        raise HarnessError("Integration is unavailable in single-Lane non-Git mode.")
    skill_root = require_skill(context, args)
    integration_id = canonical_id(args.integration_id, "Integration id")
    record_path = integration_record_path(skill_root, integration_id)
    if record_path.exists():
        raise HarnessError(f"Integration id already exists: {integration_id}")
    change_ids = [canonical_id(item, "Change id") for item in args.change_ids]
    if len(set(change_ids)) != len(change_ids):
        raise HarnessError("Integration Change ids must be unique.")
    overrides = parse_completion_commit_overrides(args.completion_commit, set(change_ids))
    selected = []
    for change_id in change_ids:
        value = load_change_record(skill_root, change_id, required=True)
        if (
            not value
            or value.get("status") != "completed"
            or not value.get("validation_passed")
            or not value.get("evidence_complete")
        ):
            raise HarnessError(f"Change is not integration-ready: {change_id}")
        if value.get("integrated_by"):
            raise HarnessError(f"Change is already integrated: {change_id}")
        stored_commit = value.get("completion_commit")
        override = overrides.get(change_id)
        stored_resolved = (
            git_value(context["project_root"], "rev-parse", "--verify", f"{stored_commit}^{{commit}}")
            if stored_commit else None
        )
        override_resolved = (
            git_value(context["project_root"], "rev-parse", "--verify", f"{override}^{{commit}}")
            if override else None
        )
        if stored_commit and not stored_resolved:
            raise HarnessError(f"Recorded completion commit is unavailable for Change: {change_id}")
        if override and not override_resolved:
            raise HarnessError(f"Completion commit is unavailable for Change {change_id}: {override}")
        if stored_resolved and override_resolved and stored_resolved != override_resolved:
            raise HarnessError(f"Completion commit conflicts with the boundary recorded for Change: {change_id}")
        completion = stored_resolved or override_resolved
        if not completion:
            raise HarnessError(
                f"Change has no Integration commit boundary: {change_id}. "
                "Provide --completion-commit <change-id>=<sha> when starting Integration."
            )
        selected_value = dict(value)
        selected_value["completion_commit"] = completion
        selected.append(selected_value)
    selected, dependency_declarations, evidence_dependencies, dependency_binding_digest = (
        resolve_change_dependencies(skill_root, selected)
    )
    ranges = {item["change_id"]: exact_change_commits(context["project_root"], item) for item in selected}
    flattened = [commit for item in selected for commit in ranges[item["change_id"]]]
    if len(flattened) != len(set(flattened)):
        raise HarnessError("Selected Change commit ranges overlap; split or rebase them before Integration.")
    selected_location = location.select_location(context, skill_root, args, integration_id)
    worktree = selected_location.path
    location.check_vacant(context, worktree, integration_id)
    baseline = refresh_baseline_from_canonical(skill_root, context)
    base_commit = baseline.get("canonical_commit") or context["head"]
    branch = f"integration/{integration_id}"
    record = {
        "schema_version": SCHEMA_VERSION,
        "integration_id": integration_id,
        "status": "preparing",
        "canonical_base": base_commit,
        "canonical_branch": baseline.get("canonical_branch"),
        "change_ids": [item["change_id"] for item in selected],
        "completion_commits": [item["completion_commit"] for item in selected],
        "change_commit_ranges": ranges,
        "dependency_declarations": dependency_declarations,
        "satisfied_evidence_dependencies": evidence_dependencies,
        "dependency_binding_digest": dependency_binding_digest,
        "applied_commits": [],
        "remaining_commits": flattened,
        "worktree": f"state/integrations/{integration_id}",
        "location": location.new_location(selected_location.internal),
        "branch": branch,
        "integrator_id": lane_id(context),
        "conflicts": [],
        "integrator_edits": [],
        "validation": [],
        "review": None,
        "review_report": None,
        "landing_commit": None,
        "landing_candidate_commit": None,
        "landing_phase": "not_started",
        "last_error": None,
        "candidate_commit": None,
        "created_at": utc_now(),
        "updated_at": utc_now(),
    }
    atomic_create_json(record_path, record)
    try:
        location.reserve(context, record, selected_location)
        git(context["project_root"], "worktree", "add", "-b", branch, str(worktree), str(base_commit))
        location.bind_checkout(context, skill_root, record, selected_location)
        location.resolve(context, skill_root, record, args)
    except Exception as exc:
        record["status"] = "preparing_failed"
        record["last_error"] = portable_error(exc)
        record["updated_at"] = utc_now()
        atomic_write_json(record_path, record)
        raise
    try:
        for item in selected:
            for commit in ranges[item["change_id"]]:
                result = git(worktree, "cherry-pick", commit, check=False)
                if result.returncode != 0:
                    record["status"] = "conflict"
                    record["conflicts"].append({
                        "change_id": item["change_id"], "commit": commit,
                        "head_before_conflict": git_value(worktree, "rev-parse", "HEAD"),
                        "snapshot": conflict_snapshot(worktree),
                        "detail": "Cherry-pick failed. Inspect the registered Integration worktree.",
                    })
                    break
                record["applied_commits"].append(commit)
                record["remaining_commits"].remove(commit)
                record["applied_head"] = git_value(worktree, "rev-parse", "HEAD")
                atomic_write_json(record_path, record)
            if record["status"] == "conflict":
                break
        if record["status"] != "conflict":
            record["status"] = "ready_for_review"
            record["candidate_commit"] = git_value(worktree, "rev-parse", "HEAD")
    finally:
        record["updated_at"] = utc_now()
        atomic_write_json(record_path, record)
    return {**record, "worktree": str(worktree), "resolved_worktree": str(worktree),
            "location_source": selected_location.source, "binding_status": "bound",
            "overridden_sources": list(selected_location.overridden)}

def resume_integration(context: dict, skill_root: Path, record: dict, args: argparse.Namespace) -> dict[str, Any]:
    if record.get("status") != "conflict":
        raise HarnessError("Only a conflict Integration can be resumed.")
    worktree = checkout(context, skill_root, record, args)
    if not worktree.exists():
        raise HarnessError("Integration worktree is missing.")
    unresolved = git(worktree, "diff", "--name-only", "--diff-filter=U", check=False).stdout.strip()
    if unresolved:
        raise HarnessError(f"Integration still has unresolved conflicts:\n{unresolved}")
    if git_value(worktree, "rev-parse", "--verify", "CHERRY_PICK_HEAD"):
        raise HarnessError("Run git cherry-pick --continue after resolving the current conflict.")
    if git(worktree, "status", "--porcelain").stdout.strip():
        raise HarnessError("Commit the resolved conflict before resuming Integration.")
    last_conflict = record.get("conflicts", [])[-1]
    if git_value(worktree, "rev-parse", "HEAD") == last_conflict.get("head_before_conflict"):
        raise HarnessError("The conflicted commit was not completed; resolve and commit it before resume.")
    conflicted = last_conflict.get("commit")
    if conflicted in record.get("remaining_commits", []):
        record["remaining_commits"].remove(conflicted)
        record["applied_commits"].append(conflicted)
    record["status"] = "applying"
    while record.get("remaining_commits"):
        commit = record["remaining_commits"][0]
        result = git(worktree, "cherry-pick", commit, check=False)
        if result.returncode != 0:
            record["status"] = "conflict"
            record["conflicts"].append({
                "change_id": None, "commit": commit,
                "head_before_conflict": git_value(worktree, "rev-parse", "HEAD"),
                "snapshot": conflict_snapshot(worktree),
                "detail": "Cherry-pick failed. Inspect the registered Integration worktree.",
            })
            break
        record["remaining_commits"].pop(0)
        record["applied_commits"].append(commit)
    if not record.get("remaining_commits"):
        record["status"] = "ready_for_review"
        record["candidate_commit"] = git_value(worktree, "rev-parse", "HEAD")
    record["updated_at"] = utc_now()
    atomic_write_json(integration_record_path(skill_root, record["integration_id"]), record)
    return {**record, "worktree": str(worktree), "resolved_worktree": str(worktree),
            "location_source": location.read_binding(context, record)["source"], "binding_status": "bound"}

@guard_project_skill
def integrate_status(args: argparse.Namespace) -> dict[str, Any]:
    context = project_context(Path(args.project_root))
    skill_root = require_skill(context, args)
    if args.integration_id:
        integration_id = canonical_id(args.integration_id, "Integration id")
        value = load_integration_record(skill_root, integration_id, required=True)
        if args.resume:
            value = resume_integration(context, skill_root, value, args)
        else:
            value = describe_checkout(context, skill_root, value, args)
        return {"integration": value}
    if args.resume:
        raise HarnessError("--resume requires --integration-id.")
    return {"integrations": [describe_checkout(context, skill_root, item, args)
                             for item in integration_records(skill_root)]}

def integration_contract_snapshots(skill_root: Path, change_ids: list[str]) -> list[dict[str, Any]]:
    snapshots = []
    for change_id in change_ids:
        contract = load_contract_record(skill_root, change_id)
        if contract:
            snapshot = json.loads(json.dumps(contract))
            snapshot["status"] = "integrated"
            snapshots.append(snapshot)
    return snapshots

def commit_integration_registry(
    skill_root: Path,
    context: dict[str, Any],
    record: dict[str, Any],
) -> dict[str, Any]:
    landing = record["landing_commit"]
    previous = record.get("canonical_base")
    affected_paths = sorted(set(
        git(context["project_root"], "diff", "--name-only", previous, landing).stdout.splitlines()
    ))
    contract_snapshots = integration_contract_snapshots(skill_root, record["change_ids"])
    for change_id in record["change_ids"]:
        change_path = change_record_path(skill_root, change_id)
        change = load_change_record(skill_root, change_id, required=True)
        change["integrated_by"] = record["integration_id"]
        change["integration_status"] = "integrated"
        change["updated_at"] = utc_now()
        atomic_write_json(change_path, change)
        contract_path = contract_record_path(skill_root, change_id)
        contract = load_contract_record(skill_root, change_id)
        if contract:
            contract["status"] = "integrated"
            contract["updated_at"] = utc_now()
            atomic_write_json(contract_path, contract)
    record["evolution_signals"] = {
        "conflicts": record.get("conflicts", []),
        "integrator_edits": record.get("integrator_edits", []),
        "contracts": [item["change_id"] for item in contract_snapshots],
        "knowledge_refresh_deferred_to_evolution": True,
    }
    event_id = f"{record['integration_id']}-{stable_hash(landing, 12)}"
    atomic_write_json(
        registry_root(skill_root) / "baseline-events" / f"{event_id}.json",
        {
            "schema_version": SCHEMA_VERSION,
            "event": "canonical-baseline-advanced",
            "integration_id": record["integration_id"],
            "previous_canonical_commit": previous,
            "canonical_commit": landing,
            "change_ids": record["change_ids"],
            "affected_paths": affected_paths,
            "contracts": contract_snapshots,
            "knowledge_status": "refresh-needed-for-affected-scopes",
            "knowledge_refresh_deferred_to_evolution": True,
            "evolution_signals": record["evolution_signals"],
            "updated_at": utc_now(),
        },
    )
    baseline_path = registry_root(skill_root) / "baseline.json"
    baseline = read_json(baseline_path, {})
    baseline["canonical_commit"] = landing
    baseline["updated_at"] = utc_now()
    atomic_write_json(baseline_path, baseline)
    return {
        "affected_paths": affected_paths,
        "contract_snapshots": contract_snapshots,
        "event_id": event_id,
    }

def persist_integration_recovery(
    path: Path,
    record: dict[str, Any],
    error: Exception,
    phase: str,
) -> None:
    record["status"] = "landing_recovery_required" if phase != "pre_merge" else "ready_for_review"
    record["landing_phase"] = phase
    record["last_error"] = portable_error(error)
    record["updated_at"] = utc_now()
    try:
        atomic_write_json(path, record)
    except Exception:
        pass

@guard_project_skill
def integrate_complete(args: argparse.Namespace) -> dict[str, Any]:
    if not args.confirm_i2:
        raise HarnessError("Integration completion requires explicit --confirm-i2.")
    context = project_context(Path(args.project_root))
    skill_root = require_skill(context, args)
    integration_id = canonical_id(args.integration_id, "Integration id")
    path = integration_record_path(skill_root, integration_id)
    record = load_integration_record(skill_root, integration_id, required=True)
    if record.get("status") in {"aborted", "preparing_failed", "preparing"}:
        raise HarnessError("Integration is not ready for completion.")
    if record.get("status") == "integrated":
        current = git_value(context["project_root"], "rev-parse", "HEAD")
        if current != record.get("landing_commit"):
            raise HarnessError("Integration is recorded as landed but canonical HEAD no longer matches it.")
        writer = read_json(writer_lock_path(skill_root) / "owner.json", {})
        if writer.get("kind") == "integration" and writer.get("owner_id") == integration_id:
            release_writer(skill_root, "integration", integration_id)
        return {"status": "already_integrated", "landing_commit": current, "record": record}
    phase = record.get("landing_phase", "not_started")
    if record.get("status") == "conflict" and phase in {"not_started", "pre_merge"}:
        conflict_worktree = checkout(context, skill_root, record, args)
        unresolved = git(conflict_worktree, "diff", "--name-only", "--diff-filter=U", check=False).stdout.strip()
        if unresolved:
            raise HarnessError(f"Integration still has unresolved conflicts:\n{unresolved}")
        if (conflict_worktree / ".git").exists() and git_value(conflict_worktree, "rev-parse", "--verify", "CHERRY_PICK_HEAD"):
            raise HarnessError("Finish the current cherry-pick before completing Integration.")
    if record.get("remaining_commits") and phase in {"not_started", "pre_merge"}:
        raise HarnessError(
            "Integration has unapplied commits after a conflict; apply the recorded remaining commits before completion."
        )
    validation = args.validation or record.get("validation", [])
    review_report = record.get("review_report")
    validation_passed = bool(args.validation_passed or record.get("validation_passed"))
    if not validation or not validation_passed:
        raise HarnessError("Integration requires passing aggregate validation evidence.")
    worktree = checkout(context, skill_root, record, args)
    integration_head = record.get("landing_candidate_commit")
    if phase in {"not_started", "pre_merge"}:
        if not worktree.exists():
            raise HarnessError("Integration worktree is missing before canonical landing.")
        dirty = git(worktree, "status", "--porcelain").stdout.strip()
        if dirty:
            raise HarnessError("Commit Integrator edits and validation evidence before completion.")
        integration_head = git_value(worktree, "rev-parse", "HEAD")
        if not integration_head:
            raise HarnessError("Integration worktree has no candidate commit.")
        if (not record.get("candidate_commit") or git(worktree, "merge-base", "--is-ancestor",
                record["candidate_commit"], integration_head, check=False).returncode != 0):
            raise HarnessError("The reviewed branch no longer contains the staged Integration candidate.")
        if not args.review_report:
            raise HarnessError("I2 requires --review-report for the independently reviewed candidate.")
        review_report = integration_review_report(args.review_report, record, integration_head)
        reviewed_commit = integration_head
    elif args.review_report:
        review_report = integration_review_report(args.review_report, record, record.get("reviewed_commit", ""))
        reviewed_commit = review_report["reviewed_commit"]
    else:
        reviewed_commit = record.get("reviewed_commit")
    if not review_report:
        raise HarnessError("Integration requires a bound independent review report before I2.")
    if not integration_head:
        raise HarnessError("Integration recovery record has no landing candidate commit.")
    canonical_branch = record.get("canonical_branch")
    if not canonical_branch:
        raise HarnessError("Canonical branch is unknown; update baseline before completing Integration.")
    current_branch = git_value(context["project_root"], "branch", "--show-current")
    if current_branch != canonical_branch:
        raise HarnessError(f"Run complete from the canonical worktree on branch {canonical_branch}.")
    if git(context["project_root"], "status", "--porcelain").stdout.strip():
        raise HarnessError("Canonical worktree must be clean before I2 landing.")
    acquire_writer(skill_root, "integration", record["integration_id"])
    try:
        if phase in {"not_started", "pre_merge"}:
            require_portable_evidence([validation, review_report])
            location.resolve(context, skill_root, record, args)
            if git_value(worktree, "rev-parse", "HEAD") != integration_head:
                raise HarnessError("Integration candidate changed during I2 verification.")
            revalidate_dependency_bindings(skill_root, record)
            record["status"] = "landing"
            record["landing_phase"] = "pre_merge"
            record["landing_candidate_commit"] = integration_head
            record["reviewed_commit"] = reviewed_commit
            record["validation"] = validation
            record["validation_passed"] = True
            record["review"] = review_report.get("verdict")
            record["review_report"] = review_report
            candidate = record.get("candidate_commit") or record.get("canonical_base")
            record["integrator_commits"] = (
                []
                if candidate == integration_head
                else git(
                    worktree, "rev-list", "--reverse", f"{candidate}..{integration_head}",
                ).stdout.splitlines()
            )
            record["integrator_edits"] = sorted(set(
                git(worktree, "diff", "--name-only", candidate, integration_head).stdout.splitlines()
            )) if record["integrator_commits"] else []
            record["last_error"] = None
            record["updated_at"] = utc_now()
            atomic_write_json(path, record)
            phase = "pre_merge"
            if (git_value(context["project_root"], "branch", "--show-current") != canonical_branch
                    or git(context["project_root"], "status", "--porcelain").stdout.strip()
                    or git(worktree, "status", "--porcelain").stdout.strip()
                    or git_value(worktree, "rev-parse", "HEAD") != integration_head):
                raise HarnessError("Canonical or candidate checkout changed during approval.")
            canonical_head = git_value(context["project_root"], "rev-parse", "HEAD")
            if canonical_head == integration_head:
                landing = integration_head
            elif canonical_head == record.get("canonical_base"):
                git(context["project_root"], "merge", "--ff-only", integration_head)
                landing = git_value(context["project_root"], "rev-parse", "HEAD")
            else:
                raise HarnessError("Canonical HEAD changed after Integration review; restart or audit the landing.")
            if landing != integration_head:
                raise HarnessError("Canonical landing did not produce the reviewed Integration commit.")
            record["landing_commit"] = landing
            record["landing_phase"] = "canonical_landed"
            record["status"] = "landing_recovery_required"
            record["updated_at"] = utc_now()
            atomic_write_json(path, record)
            phase = "canonical_landed"

        if phase == "canonical_landed":
            canonical_head = git_value(context["project_root"], "rev-parse", "HEAD")
            if canonical_head != record.get("landing_commit"):
                raise HarnessError("Canonical HEAD no longer matches the recorded landed Integration commit.")
            registry_result = commit_integration_registry(skill_root, context, record)
            record["registry_result"] = registry_result
            record["landing_phase"] = "registry_committed"
            record["status"] = "landing_recovery_required"
            record["updated_at"] = utc_now()
            atomic_write_json(path, record)
            phase = "registry_committed"

        if phase == "registry_committed":
            if git_value(context["project_root"], "rev-parse", "HEAD") != record["landing_commit"]:
                raise HarnessError("Canonical HEAD no longer matches the reviewed landing.")
            remove_integration_worktree(context, skill_root, record, args, abort=False)
            record["landing_phase"] = "cleanup_complete"
            record["status"] = "integrated"
            record["last_error"] = None
            record["updated_at"] = utc_now()
            atomic_write_json(path, record)
            phase = "cleanup_complete"
        if phase == "cleanup_complete" and record.get("status") != "integrated":
            record["status"] = "integrated"
            record["last_error"] = None
            record["updated_at"] = utc_now()
            atomic_write_json(path, record)
        release_writer(skill_root, "integration", record["integration_id"])
        return {"status": "integrated", "landing_commit": record["landing_commit"], "record": record}
    except Exception as exc:
        canonical_head = git_value(context["project_root"], "rev-parse", "HEAD")
        landed = bool(
            record.get("landing_commit")
            or canonical_head == integration_head
            or phase in {"canonical_landed", "registry_committed", "cleanup_complete"}
        )
        if landed:
            record["landing_commit"] = record.get("landing_commit") or integration_head
            recovery_phase = phase if phase != "pre_merge" else "canonical_landed"
            persist_integration_recovery(path, record, exc, recovery_phase)
        else:
            persist_integration_recovery(path, record, exc, "pre_merge")
            release_writer(skill_root, "integration", record["integration_id"])
        raise HarnessError(f"Integration landing failed during {record.get('landing_phase')}: {exc}") from exc

@guard_project_skill
def integrate_abort(args: argparse.Namespace) -> dict[str, Any]:
    context = project_context(Path(args.project_root))
    skill_root = require_skill(context, args)
    integration_id = canonical_id(args.integration_id, "Integration id")
    path = integration_record_path(skill_root, integration_id)
    record = load_integration_record(skill_root, integration_id, required=True)
    canonical_head = git_value(context["project_root"], "rev-parse", "--verify",
                               "refs/heads/" + record["canonical_branch"])
    if not canonical_head:
        raise HarnessError("Cannot verify the canonical branch before abort.")
    landed_candidate = record.get("landing_candidate_commit")
    if (
        record.get("landing_phase", "not_started") not in {"not_started", "pre_merge"}
        or (landed_candidate and git(context["project_root"], "merge-base", "--is-ancestor",
                                     landed_candidate, canonical_head, check=False).returncode != 1)
    ):
        raise HarnessError("A canonically landed Integration cannot be aborted; resume completion instead.")
    if record.get("status") == "aborted":
        writer = read_json(writer_lock_path(skill_root) / "owner.json", {})
        if writer.get("kind") == "integration" and writer.get("owner_id") == integration_id:
            release_writer(skill_root, "integration", integration_id)
        return {"status": "aborted", "integration_id": integration_id}
    location.validate_record(record)
    try:
        if record["status"] in {"preparing", "preparing_failed"}:
            # Git may have failed before creating either artifact. Never claim a leftover ref by name.
            file = location.binding_file(context, integration_id)
            pending = location.read_binding(context, record) if file.exists() and "location" in record else {}
            if pending.get("stage") in {"bound", "detaching", "removing", "removed", "cleaned"}:
                remove_integration_worktree(context, skill_root, record, args, abort=True)
            elif location.registration(context, record) or location.branch_tip(context, record["branch"]):
                raise HarnessError("Creation was interrupted. Verify ownership before attempting recovery.")
            elif pending:
                target = location.physical(pending.get("path"), "Reserved Integration target")
                location.check_host(args, target)
                if os.path.lexists(target):
                    info = target.stat()
                    if (pending.get("directory") != [info.st_dev, info.st_ino] or not info.st_ino
                            or not target.is_dir() or any(target.iterdir())):
                        raise HarnessError("Cannot confirm ownership of the reserved directory. Preserving it.")
                    target.rmdir()
        else:
            remove_integration_worktree(context, skill_root, record, args, abort=True)
    except Exception as exc:
        record["last_error"] = portable_error(exc)
        record["updated_at"] = utc_now()
        atomic_write_json(path, record)
        raise
    record["status"] = "aborted"
    record["updated_at"] = utc_now()
    atomic_write_json(path, record)
    lock = read_json(writer_lock_path(skill_root) / "owner.json", {})
    if lock.get("kind") == "integration" and lock.get("owner_id") == record.get("integration_id"):
        release_writer(skill_root, "integration", record["integration_id"])
    return {"status": "aborted", "integration_id": integration_id}
