"""Compare only files the distribution owns. Preserve project workflow prose."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from .core import HarnessError, atomic_write_text, is_link_like, read_json, safe_relative
from .links import (
    ROUTE_TEMPLATE_NAMES, copy_runtime, distribution_root, route_replacements, scaffold_root,
    sync_project_route_templates,
)
from .transactions import content_inventory

WORKFLOW = "references/workflows/integrate.md"
TEMPLATE = "assets/templates/integration.json"
BEGIN = "<!-- ECL-WORKTREE-LOCATION:BEGIN -->"
END = "<!-- ECL-WORKTREE-LOCATION:END -->"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def workflow_block(text: str) -> str:
    if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(BEGIN) > text.index(END):
        raise HarnessError("Repair malformed or duplicate Integration workflow location markers before migration.")
    return text[text.index(BEGIN):text.index(END) + len(END)]


def merge_workflow(text: str, block: str) -> str:
    if BEGIN in text or END in text:
        return text.replace(workflow_block(text), block)
    heading = "## Deterministic Commands\n"
    if text.count(heading) != 1:
        raise HarnessError("Restore the Integration workflow Deterministic Commands section before migration.")
    # A locally maintained location procedure may contradict the new one. Do not delete surrounding steps.
    if re.search(r"harness\.integrationWorktreeRoot|--(?:host-)?worktree-(?:root|path)|external_checkout", text):
        raise HarnessError("Reconcile custom location instructions in references/workflows/integrate.md "
                           "before migration. Preserve project-specific steps and rerun --check.")
    return text.replace(heading, heading + "\n" + block + "\n")


def inventory(root: Path, launchers: list[str]) -> dict[str, str]:
    names = ["scripts/" + safe_relative(name, "Runtime inventory") for name in launchers]
    names += ["assets/templates/" + name for name in ROUTE_TEMPLATE_NAMES]
    names += ["references/" + name for name in (
        "analysis-contract.md", "runtime-modules.md", "git-collaboration.md", "audit-rubric.json",
    )]
    values = {name: digest((root / name).read_bytes().replace(b"\r\n", b"\n")) for name in names + [TEMPLATE]}
    values[WORKFLOW] = digest(workflow_block((root / WORKFLOW).read_text(encoding="utf-8")).encode())
    return values


def sync_integration_templates(root: Path) -> None:
    template = scaffold_root()
    atomic_write_text(root / TEMPLATE, (template / TEMPLATE).read_text(encoding="utf-8"))
    workflow = root / WORKFLOW
    text = workflow.read_text(encoding="utf-8") if workflow.exists() else ""
    source = (template / WORKFLOW).read_text(encoding="utf-8")
    updated = merge_workflow(text, workflow_block(source)) if text else source
    updated = updated.replace("start E1/migrate/Judge", "start Evolution/migrate/Judge")
    retry = "If Evolution holds the writer, wait for it to finish and retry `integrate complete`."
    if retry not in updated:
        heading = "## Stop And Escalate\n"
        updated = updated.replace(heading, heading + "\n" + retry + "\n", 1)
    if updated != text:
        atomic_write_text(workflow, updated)


def preview(root: Path, context: dict, manifest: dict) -> dict:
    files, _ = content_inventory(root, "Installed Runtime")
    baseline = manifest.get("runtime_baseline", {})
    if not isinstance(baseline, dict):
        raise HarnessError("Invalid Runtime baseline in the manifest.")
    legacy = read_json(distribution_root() / "assets/legacy-runtime-5019d056.json", {})
    with tempfile.TemporaryDirectory(prefix="ecl-runtime-preview-") as directory:
        target = Path(directory)
        launchers = copy_runtime(target)
        sync_project_route_templates(target, route_replacements(context)[0])
        sync_integration_templates(target)
        expected = inventory(target, launchers)
    managed = set(expected)
    for name in manifest.get("launchers", []):
        relative = safe_relative(name, "Runtime inventory")
        if "/" not in relative:
            managed.add("scripts/" + relative)
    managed.update(name for name, info in files.items()
                   if name.startswith("scripts/harness_runtime/") and not info["ignored"])
    managed.update(f"assets/templates/{name}.tpl" for name in ROUTE_TEMPLATE_NAMES)
    differences, risks, blockers = [], [], []
    for name in sorted(managed):
        current = files.get(name)
        wanted = expected.get(name)
        before = None
        if current:
            data = (root / name).read_bytes().replace(b"\r\n", b"\n")
            if name == WORKFLOW:
                text = data.decode("utf-8")
                try:
                    merge_workflow(text, BEGIN + "\n" + END)
                    data = workflow_block(text).encode() if BEGIN in text else b""
                except HarnessError as exc:
                    blockers.append(str(exc))
            before = digest(data) if name != WORKFLOW or data else None
        if before == wanted:
            continue
        if before and before not in (baseline.get(name), legacy.get(name)):
            risks.append(name)
        differences.append({"path": name, "before": before, "after": wanted,
                            "action": "retire" if not wanted else "replace" if current else "create"})
    evidence = [context["project_id"], manifest.get("skill_revision"), differences, risks, blockers]
    return {"runtime_diff": differences, "customizations": risks, "blockers": blockers,
            "diff_digest": digest(json.dumps(evidence, sort_keys=True).encode())}


def legacy_e1_clauses(root: Path) -> list[dict]:
    """Report exact lines for semantic review. Never edit project prose by keyword."""
    marker = re.compile(r"(?<![a-z0-9])e1(?![a-z0-9])", re.IGNORECASE | re.ASCII)
    extensions = {".md", ".mdx", ".txt", ".rst", ".tpl", ".yaml", ".yml", ".json", ".toml"}
    skip = {"project_wiki", "archive", "archives", "history", "state", "scripts", "tests", ".git"}
    hits = []
    for folder, dirs, files in os.walk(root):
        directory = Path(folder)
        dirs[:] = sorted(d for d in dirs if d.casefold() not in skip
                         and not is_link_like(directory / d))
        for name in sorted(files):
            path = directory / name
            if path.suffix.lower() not in extensions or is_link_like(path):
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
                if marker.search(line):
                    hits.append({"path": path.relative_to(root).as_posix(), "line": number, "text": line})
    return hits


def sync_evolution(root: Path) -> None:
    """Upgrade the distributed approval clauses in place, retaining local notes and rules."""
    from .rendering import generate_rule_views

    source = scaffold_root()
    workflow = "references/workflows/evolve.md"
    current = (source / workflow).read_text(encoding="utf-8")
    steps = current[current.index("- On "):current.index("- Create ")]
    entry = (source / "SKILL.md.tpl").read_text(encoding="utf-8")
    trigger = entry[entry.index("When `change close"):entry.index("Start from those Changes")]
    for rel in ("SKILL.md", workflow, "references/workflows/close.md", "references/rules/red_lines.yaml"):
        path = root / rel
        if not path.exists():
            if rel == "SKILL.md":
                raise HarnessError("Cannot upgrade a missing project Skill entry.")
            atomic_write_text(path, (source / rel).read_text(encoding="utf-8"))
            continue
        old = text = path.read_text(encoding="utf-8")
        if rel == workflow:
            old_command = "- After E1 approval, run `evolve check --e1-confirmed --claim-owner <id>`."
            text = text.replace(old_command, steps.rstrip())
            if "--claim-owner" not in text:
                text += "\n" + steps
            text = text.replace("Stop on missing E1, write-lock collision,", "Stop on write-lock collision,")
            if "Concurrent knowledge edits block keep." not in text:
                drift = current[current.index("Concurrent knowledge edits"):current.index("On transaction failure,")]
                text = text.replace("On transaction failure,", drift + "On transaction failure,", 1)
        elif rel == "SKILL.md":
            text = text.replace(" E1 is the user approval checkpoint that\nstarts a periodic Harness review.", "")
            text = text.replace(" Both identifiers remain in commands and persisted state.", "")
            text = text.replace("Every fifth eligible Change creates a fixed set of Change IDs for periodic Harness review (E1).\n", trigger)
            if "evolution.due" not in text:
                text += "\n" + trigger
            text = text.replace("; there is no E2.", ".")
            for fragment in ("broad E1 analysis", "E1 follows", "migration, or E1;", "E1 bundles apply"):
                text = text.replace(fragment, fragment.replace("E1", "Evolution"))
        elif rel.endswith("close.md"):
            text = text.replace("- Run `evolve check` after terminal close.",
                                next(line for line in (source / rel).read_text(encoding="utf-8").splitlines()
                                     if "evolution.due" in line))
        else:
            for before, after in (
                ("Periodic Harness review requires E1 approval, one exclusive Evolution lease,",
                 "Automatically claim one due five-Change batch. Review requires one exclusive Evolution lease,"),
                ("Apply Accepted Evolution Without E2", "Apply Accepted Evolution"),
                ("After E1 approval, apply", "After claiming the batch, apply"),
                ("Rejected and noop preserve the pre-E1 Harness content digest.",
                 "Only keep requires an unchanged base. Rejected and noop preserve concurrent edits."),
                ("preserve the pre-E1 Harness content digest", "preserve current Harness content"),
                ("and E1 applies only", "and Evolution applies only"),
                ("or E1 according to", "or Evolution according to"),
            ):
                text = text.replace(before, after)
        if text != old:
            atomic_write_text(path, text)
    generate_rule_views(root)
