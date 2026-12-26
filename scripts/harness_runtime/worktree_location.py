"""Host-neutral Integration locations and checkout ownership. Never mutate Git here."""

from __future__ import annotations

import argparse
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path, PurePath, PureWindowsPath

from .core import (
    HarnessError, atomic_create_json, canonical_id, git, git_value, is_link_like,
    read_json, reject_linked_ancestors, stable_hash,
)
from .project import primary_worktree_root, worktree_registrations
from .transactions import durable_atomic_write_json

GIT_ROOT = "harness.integrationWorktreeRoot"
ENV_ROOT = "ECL_INTEGRATION_WORKTREE_ROOT"
TERMINAL = {"integrated", "aborted"}


@dataclass(frozen=True)
class Location:
    path: Path
    source: str
    overridden: tuple[str, ...] = ()

    @property
    def internal(self) -> bool:
        return self.source == "default"


def valid_absolute(path: PurePath) -> bool:
    if not path.is_absolute() or path.parent == path or ".." in path.parts or str(path).startswith("//"):
        return False
    if any(c in str(path) for c in ("\0", "\r", "\n", "\ufffd")):
        return False
    if isinstance(path, PureWindowsPath):
        if not re.fullmatch("[a-zA-Z]:", path.drive):
            return False
        for part in path.parts[1:]:
            if (part.endswith((".", " ")) or re.search(r'[<>:"|?*\x00-\x1f]', part)
                    or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", part.split(".")[0])):
                return False
    return True


def physical(raw: str, label: str, *, directory: bool = False) -> Path:
    if not isinstance(raw, str) or not valid_absolute(Path(raw)):
        raise HarnessError(f"{label} requires an absolute local path below the volume root, without traversal.")
    path = Path(raw)
    reject_linked_ancestors(Path(path.anchor), path, label)
    if directory and not path.is_dir():
        raise HarnessError(f"{label} must name an existing physical directory: {path}")
    return path


def preference(context: dict, args: argparse.Namespace) -> tuple[Path | None, str, bool, tuple[str, ...]]:
    result = git(context["project_root"], "config", "--local", "--no-includes", "-z",
                 "--get-all", GIT_ROOT, check=False)
    lower = (ENV_ROOT,) if ENV_ROOT in os.environ else ()
    for key in ("worktree_root", "worktree_path"):
        raw = getattr(args, key, None)
        if raw is not None:
            if result.returncode == 0:
                lower = (GIT_ROOT, *lower)
            return physical(raw, key, directory=key == "worktree_root"), "cli", key == "worktree_path", lower
    if result.returncode == 0:
        raw = result.stdout.removesuffix("\0")
        if not raw or "\0" in raw:
            raise HarnessError(f"Set exactly one nonempty local Git value for {GIT_ROOT}.")
        return physical(raw, GIT_ROOT, directory=True), "git-local", False, lower
    if result.returncode != 1 or result.stdout or result.stderr:
        raise HarnessError(f"Cannot read {GIT_ROOT}. Check the local Git configuration.")
    if ENV_ROOT in os.environ:
        return physical(os.environ[ENV_ROOT], ENV_ROOT, directory=True), "environment", False, ()
    return None, "default", False, ()


def check_host(args: argparse.Namespace, path: Path) -> None:
    root = getattr(args, "host_worktree_root", None)
    exact = getattr(args, "host_worktree_path", None)
    if root is not None and physical(root, "--host-worktree-root", directory=True) not in path.parents:
        raise HarnessError(f"Host worktree root excludes {path}. Supply a compatible location or host.")
    if exact is not None and physical(exact, "--host-worktree-path") != path:
        raise HarnessError(f"Host requires the exact worktree path {exact}, found {path}.")


def protect_target(context: dict, skill: Path, target: Path, internal: bool) -> None:
    physical(str(target), "Integration worktree")
    if internal:
        if target.parent != skill / "state/integrations":
            raise HarnessError("Internal checkout escaped the Integration directory.")
        return
    for protected in (primary_worktree_root(context), context["git_common_dir"], skill):
        if target.is_relative_to(protected) or protected.is_relative_to(target):
            raise HarnessError(f"External Integration location overlaps a protected directory: {protected}")
    for parent in target.parents:
        if os.path.lexists(parent / ".git") or (parent / "HEAD").is_file() and (parent / "objects").is_dir():
            raise HarnessError(f"External Integration location is inside another Git repository: {parent}")
        if os.path.lexists(parent) and not parent.is_dir():
            raise HarnessError(f"Integration parent is occupied: {parent}")


def select_location(context: dict, skill: Path, args: argparse.Namespace, identifier: str) -> Location:
    if canonical_id(identifier, "Integration id") != identifier:
        raise HarnessError("Integration location requires a canonical id.")
    value, source, exact, overridden = preference(context, args)
    host_path = getattr(args, "host_worktree_path", None)
    host_root = getattr(args, "host_worktree_root", None)
    if host_path is not None:
        target = physical(host_path, "--host-worktree-path")
        if value and (target != value if exact else value not in target.parents):
            raise HarnessError(f"Host path conflicts with {source}. Align {GIT_ROOT}, {ENV_ROOT} or --worktree-path.")
        source = "host-path"
    elif exact:
        target = value
    elif value is not None or host_root is not None:
        if value is None:
            value = physical(host_root, "--host-worktree-root", directory=True)
            source = "host-root"
        target = value / identifier / primary_worktree_root(context).name
    else:
        target = skill / "state/integrations" / identifier
    try:
        check_host(args, target)
    except HarnessError as exc:
        raise HarnessError(f"{source} conflicts with the host. Check --worktree-root, {GIT_ROOT} or {ENV_ROOT}. {exc}") from exc
    protect_target(context, skill, target, source == "default")
    return Location(target, source, overridden)


def validate_record(record: dict) -> str:
    identifier = canonical_id(record.get("integration_id"), "Integration id")
    if (identifier != record["integration_id"] or record.get("branch") != f"integration/{identifier}"
            or record.get("worktree") != f"state/integrations/{identifier}"):
        raise HarnessError("Integration record id, branch or portable worktree key mismatch.")
    if "location" in record:
        loc = record["location"]
        if (not isinstance(loc, dict) or loc.get("version") != 1
                or loc.get("kind") not in {"internal", "external"}
                or not re.fullmatch("[0-9a-f]{32}", str(loc.get("binding_id", "")))):
            raise HarnessError("Unsupported or invalid Integration location binding.")
    return identifier


def binding_file(context: dict, identifier: str) -> Path:
    common = context["git_common_dir"]
    path = common / "ecl-harness/integrations" / context["project_id"] / f"{identifier}.json"
    if canonical_id(identifier, "Integration id") != identifier:
        raise HarnessError("Local Integration binding requires a canonical id.")
    return physical(str(path), "Local Integration binding")


def branch_tip(context: dict, branch: str) -> str | None:
    result = git(context["project_root"], "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    if result.returncode == 1:
        return None
    if result.returncode:
        raise HarnessError("Git could not verify the Integration branch.")
    return git(context["project_root"], "rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip()


def check_vacant(context: dict, target: Path, identifier: str) -> None:
    branch = f"integration/{identifier}"
    if target == context["project_root"] or os.path.lexists(target):
        raise HarnessError(f"Integration path is occupied: {target}. Choose another ID or path.")
    if branch_tip(context, branch):
        raise HarnessError(f"Branch {branch} already exists. Choose another Integration ID.")
    for item in worktree_registrations(context):
        other = Path(item["worktree"])
        if (other == target or target in other.parents or item.get("branch") == f"refs/heads/{branch}"
                or (other in target.parents and other != primary_worktree_root(context))):
            raise HarnessError("Integration path or branch already registered. Inspect git worktree list.")
    if os.path.lexists(binding_file(context, identifier)):
        raise HarnessError("Existing local Integration binding. Inspect project doctor or choose a fresh ID.")


def registration(context: dict, record: dict, path: Path | None = None) -> Path | None:
    branch = "refs/heads/" + record["branch"]
    entries = [item for item in worktree_registrations(context)
               if item.get("branch") == branch or Path(item["worktree"]) == path]
    if not entries:
        return None
    if len(entries) != 1 or entries[0].get("branch") != branch:
        raise HarnessError("Git worktree registration has an unexpected branch or duplicate location.")
    entry = entries[0]
    if "locked" in entry or "prunable" in entry:
        raise HarnessError("Git worktree registration is locked or stale. Inspect git worktree list before recovery.")
    return Path(entry["worktree"])


def verify_checkout(context: dict, skill: Path, record: dict, path: Path, internal: bool) -> Path:
    protect_target(context, skill, path, internal)
    dotgit = path / ".git"
    if not dotgit.is_file() or is_link_like(dotgit) or path == primary_worktree_root(context):
        raise HarnessError("Expected a linked Git worktree, not a missing, primary or replaced checkout.")
    if registration(context, record, path) != path:
        raise HarnessError("Git registration differs from the expected worktree. Inspect project doctor.")
    common = context["git_common_dir"]
    admin = physical(git(path, "rev-parse", "--absolute-git-dir").stdout.rstrip("\n"),
                     "Git worktree administration directory", directory=True)
    backlink = admin / "gitdir"
    if (admin.parent != common / "worktrees" or is_link_like(backlink) or not backlink.is_file()
            or (admin / backlink.read_text(encoding="utf-8").rstrip("\n")).resolve() != dotgit.resolve()
            or Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.rstrip("\n")) != common
            or Path(git(path, "rev-parse", "--show-toplevel").stdout.rstrip("\n")) != path
            or git_value(path, "symbolic-ref", "-q", "HEAD") != "refs/heads/" + record["branch"]):
        raise HarnessError("Integration common-dir, branch, top-level or Git worktree identity changed.")
    return admin


def identity(context: dict, record: dict) -> dict[str, str]:
    return {"project_id": context["project_id"], "integration_id": record["integration_id"],
            "branch": record["branch"], "binding_id": record["location"]["binding_id"]}


def new_location(internal: bool) -> dict:
    return {"version": 1, "kind": "internal" if internal else "external", "binding_id": secrets.token_hex(16)}


def directory_id(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_dev, info.st_ino]


def reserve(context: dict, record: dict, location: Location) -> None:
    path = location.path
    path.mkdir(parents=True, exist_ok=False)
    physical(str(path), "Reserved Integration target", directory=True)
    atomic_create_json(binding_file(context, record["integration_id"]), {
        **identity(context, record), "path": str(path), "source": location.source,
        "stage": "creating", "directory": directory_id(path),
    })


def marker_file(admin: Path) -> Path:
    return physical(str(admin / "ecl-integration.json"), "Git worktree ownership marker")


def bind_checkout(context: dict, skill: Path, record: dict, location: Location, *, legacy: bool = False) -> None:
    path = location.path
    admin = verify_checkout(context, skill, record, path, location.internal)
    file = binding_file(context, record["integration_id"])
    if not legacy:
        binding = read_json(file, {})
        if (binding.get("directory") != directory_id(path)
                or binding.get("path") != str(path) or binding.get("stage") != "creating"
                or any(binding.get(k) != v for k, v in identity(context, record).items())
                or git_value(path, "rev-parse", "HEAD") != record["canonical_base"]):
            raise HarnessError("Reserved Integration checkout changed during creation.")
    owner = {**identity(context, record), "admin": admin.name}
    bound = {**owner, "path": str(path), "source": location.source, "stage": "bound",
             "directory": directory_id(path)}
    marker = marker_file(admin)
    if legacy and os.path.lexists(file) and read_json(file) != bound:
        raise HarnessError("Legacy Integration already has a conflicting local binding.")
    if legacy and marker.exists():
        if read_json(marker) != owner:
            raise HarnessError("Legacy checkout has an unrelated ownership marker.")
    else:
        atomic_create_json(marker, owner)
    durable_atomic_write_json(file, bound)


def legacy_location(context: dict, skill: Path, record: dict) -> Location:
    identifier = validate_record(record)
    if "external_checkout" not in record:
        return Location(skill / record["worktree"], "default")
    path = registration(context, record)
    if not path or stable_hash(os.path.normcase(str(path)), 64) != record["external_checkout"]:
        raise HarnessError(f"Legacy external checkout for {identifier} has no matching registered path digest.")
    return Location(path, "legacy-external")


def cleanup_head(record: dict, action: str) -> str:
    if action == "complete":
        head = record.get("landing_commit")
    elif action == "abort" and record.get("status") == "conflict":
        conflicts = record.get("conflicts") or []
        head = conflicts[-1].get("head_before_conflict") if conflicts else None
    elif action == "abort":
        head = record.get("candidate_commit") or record.get("applied_head") or record.get("canonical_base")
    else:
        head = None
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head):
        raise HarnessError("Invalid Integration cleanup operation or commit.")
    return head


def read_binding(context: dict, record: dict) -> dict:
    value = read_json(binding_file(context, validate_record(record)), {})
    if (not isinstance(value, dict) or any(value.get(k) != v for k, v in identity(context, record).items())
            or value.get("stage") not in {"creating", "bound", "detaching", "removing", "removed", "cleaned"}):
        raise HarnessError("Local binding missing or inconsistent. Inspect project doctor --rebind-integration.")
    admin = value.get("admin")
    if (not isinstance(value.get("source"), str) or not isinstance(value.get("path"), str)
            or value["stage"] != "creating" and (not isinstance(admin, str) or not admin
            or admin in {".", ".."} or Path(admin).name != admin or "\\" in admin)):
        raise HarnessError("Malformed local Integration binding.")
    if value["stage"] in {"detaching", "removing", "removed", "cleaned"}:
        if value.get("cleanup_head") != cleanup_head(record, value.get("action")):
            raise HarnessError("Invalid or inconsistent cleanup intent.")
    return value


def resolve(context: dict, skill: Path, record: dict, args: argparse.Namespace, *, rebind: bool = False) -> Location:
    """Never consult current location preferences for an existing Integration."""
    identifier = validate_record(record)
    if "location" not in record:
        loc = legacy_location(context, skill, record)
        check_host(args, loc.path)
        verify_checkout(context, skill, record, loc.path, loc.internal)
        head = git_value(loc.path, "rev-parse", "HEAD")
        base = record.get("candidate_commit") or record.get("canonical_base")
        if (not base or not head or record.get("status") in {"preparing", "preparing_failed"}
                or git(loc.path, "merge-base", "--is-ancestor", base, head, check=False).returncode):
            raise HarnessError("Legacy Integration ownership cannot be proven. Inspect its branch and commits.")
        return loc
    file = binding_file(context, identifier)
    binding = read_binding(context, record) if not rebind or os.path.lexists(file) else {}
    internal = record["location"]["kind"] == "internal"
    if rebind:
        if binding.get("stage") in {"detaching", "removing", "removed", "cleaned"}:
            raise HarnessError("Cannot rebind a checkout during cleanup.")
        path = registration(context, record)
        if not path:
            raise HarnessError("No unique registered checkout to rebind.")
        if binding.get("path") and Path(binding["path"]) != path and os.path.lexists(binding["path"]):
            raise HarnessError("The original Integration directory is occupied. Inspect both paths.")
    else:
        path = physical(binding.get("path"), "Bound Integration path")
    check_host(args, path)
    internal = internal and path == skill / record["worktree"]
    protect_target(context, skill, path, internal)
    if not rebind and binding["stage"] in {"removing", "removed", "cleaned"} and not os.path.lexists(path):
        if registration(context, record, path) is not None or not binding.get("cleanup_head"):
            raise HarnessError("Missing checkout still registered or cleanup intent missing.")
        if os.path.lexists(context["git_common_dir"] / "worktrees" / binding["admin"]):
            raise HarnessError("Git management directory remains after removal.")
        return Location(path, binding["source"])
    if not rebind and binding["stage"] not in {"bound", "detaching", "removing"}:
        raise HarnessError("Incomplete creation or replaced Integration checkout. Inspect project doctor.")
    admin = verify_checkout(context, skill, record, path, internal)
    if not rebind and binding.get("directory") != directory_id(path):
        raise HarnessError("Integration directory was replaced. Inspect the Git registration and ownership.")
    owner = {**identity(context, record), "admin": admin.name}
    if rebind and binding.get("stage") == "creating" and not os.path.lexists(marker_file(admin)):
        info = path.stat()
        if (not info.st_ino or binding.get("directory") != [info.st_dev, info.st_ino]
                or path != Path(binding["path"]) or git_value(path, "rev-parse", "HEAD") != record["canonical_base"]
                or record["status"] not in {"preparing", "preparing_failed"}):
            raise HarnessError("Cannot prove ownership of interrupted creation.")
        atomic_create_json(marker_file(admin), owner)
    if binding.get("admin", admin.name) != admin.name or read_json(marker_file(admin), {}) != owner:
        raise HarnessError("Git worktree ownership marker mismatch. Refusing to adopt this checkout.")
    source = binding.get("source", "recovered")
    if rebind:
        durable_atomic_write_json(file, {**owner, "path": str(path), "source": source,
                                         "directory": directory_id(path), "stage": "bound"})
    return Location(path, source)
