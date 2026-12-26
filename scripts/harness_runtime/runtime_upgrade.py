"""Compare only files the distribution owns. Preserve project workflow prose."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from pathlib import Path

from .core import HarnessError, atomic_write_text, read_json, safe_relative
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
