"""Project Stop adapters. Registration only touches the selected checkout."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .core import (HarnessError, atomic_write_bytes, git, is_link_like,
                   reject_linked_ancestors, utc_now)
from .project import project_context, require_skill, worktree_roots

FILES = {"codex": ".codex/hooks.json", "claude": ".claude/settings.local.json",
         "antigravity": ".agents/hooks.json"}
KEY = "ecl-harness-evolution"


def command(skill: str, agent: str) -> str:
    # A portable project-relative launcher, also usable from subdirectories.
    python = "python" if os.name == "nt" else "python3"
    path = f".agents/skills/{skill}/scripts/ecl_stop.py"
    return (f'{python} -I -B -c "import pathlib,runpy,sys; d=pathlib.Path.cwd(); '
            f"r=next((x for x in (d,*d.parents) if (x/'.git').exists() or (x/'{path}').is_file()),d); "
            f"p=r/'{path}'; p.is_file() and sys.path.insert(0,str(p.parent)); "
            f"p.is_file() and runpy.run_path(str(p),run_name='__main__')\" --agent {agent}")


def merge(data: dict, skill: str, agent: str) -> None:
    entry = {"type": "command", "command": command(skill, agent)}

    def foreign(handler: dict) -> bool:
        cmd = handler.get("command", "")
        return not (f".agents/skills/{skill}/scripts/ecl_stop.py" in cmd and
                    cmd.endswith("--agent " + agent))

    if agent == "antigravity":
        group = data.setdefault(KEY, {})
        group["Stop"] = [h for h in group.get("Stop", []) if foreign(h)] + [entry]
        return
    groups = data.setdefault("hooks", {}).setdefault("Stop", [])
    kept = []
    for group in groups:
        handlers = group["hooks"]
        others = [h for h in handlers if foreign(h)]
        if len(handlers) == len(others):
            kept.append(group)
        elif others:
            kept.append({**group, "hooks": others})
    groups[:] = [*kept, {"hooks": [entry]}]


def pristine_hook(root: Path, skill: str, relative: str) -> bool:
    """Allow only untouched, ignored connector output during checkout cleanup."""
    for agent, name in FILES.items():
        if name == relative:
            path = root / relative
            reject_linked_ancestors(root, path.parent, "Hook configuration")
            data = {}
            merge(data, skill, agent)
            expected = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()
            return not is_link_like(path) and path.is_file() and path.read_bytes() == expected
    return False


def configure(context: dict, roots: list[Path], *, dry_run: bool = False,
              snapshots: dict | None = None) -> list[dict[str, Any]]:
    changes = {}
    report = []
    ignore = set()
    common = context["git_common_dir"]
    for root in roots:
        if root.resolve() == Path.home().resolve():
            raise HarnessError("Project hooks cannot be installed in the user configuration directory.")
        tracked = set(git(root, "ls-files", "--", *FILES.values()).stdout.splitlines()) if common else set()
        for agent, relative in FILES.items():
            path = root / relative
            reject_linked_ancestors(root, path.parent, "Hook configuration")
            if is_link_like(path):
                raise HarnessError(f"Linked hook configuration: {path}")
            before = path.read_bytes() if path.exists() else None
            try:
                data = json.loads(before) if before is not None else {}
                original = json.dumps(data)
                merge(data, context["skill_name"], agent)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise HarnessError(f"Cannot merge project hooks in {path}: {exc}") from exc
            if relative not in tracked and (before is None or pristine_hook(root, context["skill_name"], relative)):
                ignore.add("/" + relative)
            if original == json.dumps(data):
                continue
            report.append({"path": str(path), "tracked": relative in tracked,
                           "action": "update" if before is not None else "create"})
            encoding = "utf-8-sig" if before and before.startswith(b"\xef\xbb\xbf") else "utf-8"
            text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
            if before and b"\r\n" in before:
                text = text.replace("\n", "\r\n")
            changes[path] = before, text.encode(encoding)
    if common and ignore:
        exclude = common / "info/exclude"
        before = exclude.read_bytes() if exclude.exists() else None
        raw = before or b""
        missing = sorted(ignore.difference(raw.decode("utf-8-sig").splitlines()))
        if missing:
            suffix = ("" if not raw or raw.endswith(b"\n") else "\n") + "\n".join(missing) + "\n"
            changes[exclude] = before, raw + suffix.encode()
            if dry_run and not report:
                report.append({"path": str(exclude), "tracked": False, "action": "exclude"})
    if not dry_run:
        for path, (old, new) in changes.items():
            if snapshots is not None:
                snapshots.setdefault(path, old)
            atomic_write_bytes(path, new)
    return report


def install(context: dict, snapshots: dict) -> list[dict]:
    return configure(context, worktree_roots(context), snapshots=snapshots)


def register_checkout(project: Path, root: Path) -> list[dict]:
    from .links import restore_route_snapshots
    context = project_context(project)
    if require_skill(context, None) != root:
        raise HarnessError("Connector targets a different project.")
    snapshots = {}
    try:
        return configure(context, [project], snapshots=snapshots)
    except Exception:
        restore_route_snapshots(snapshots)
        raise


def stop(root: Path, agent: str, event: dict) -> dict | None:
    from .evolution import claim_batch, session_id
    from .transactions import content_publication_guard, content_transaction_store
    if agent not in FILES:
        return None
    agy = agent == "antigravity"
    if event.get("continuationActive" if agy else "stop_hook_active"):
        return None
    if agy and (event.get("error") or event.get("terminationReason") in {"USER_CANCELED", "ERROR"}):
        return None
    owner = session_id(event.get("conversationId" if agy else "session_id"))
    cwd = Path(event.get("cwd") or Path.cwd()).resolve()
    project = next((p for p in (cwd, *cwd.parents)
                    if (p / ".git").exists() or (p / ".agents/skills" / root.name).exists()), cwd)
    if require_skill(project_context(project), None) != root:
        return None
    with content_publication_guard(root, timeout_seconds=0):
        store = content_transaction_store(root)
        if store.exists() and any(store.iterdir()):
            return None
        turn_id = event.get("turn_id") if agent == "codex" else None
        result = claim_batch(root, owner, from_stop=True, turn_id=turn_id)
        if result is None:
            return None
        action = "Resume" if result["resumed"] else "Run"
        reason = (f"{action} one automatic ECL Evolution batch as owner {owner}. "
                  f"Follow .agents/skills/{root.name}/references/workflows/evolve.md for "
                  f"{', '.join(result['eligible_unevaluated'])}. The lease is yours. "
                  "Complete independent review and validation, record the result, then stop.")
        try:
            with (root / "state/evolution/stop.jsonl").open("a", encoding="utf-8") as log:
                log.write(json.dumps({"at": utc_now(), "agent": agent, "owner": owner,
                                      "action": action, "batch": result["eligible_unevaluated"]}) + "\n")
        except OSError:
            pass
        return {"decision": "continue" if agy else "block", "reason": reason}
