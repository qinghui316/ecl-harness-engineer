# Existing Project Harness Migration

## Purpose

Use `project migrate` to install the supported Runtime, schema, and shared templates in an existing
project Harness. Migration preserves project knowledge and mutable Change, Registry, Integration,
and Evolution state. It is not a project-analysis or knowledge-refresh command.

Use a normal Structured Change for current, target, decision, guide, workflow, or project-rule
content. Use Evolution for cross-Change knowledge and rule improvement. Use `project init` only when no
project Harness exists.

## Inputs

- Project identity marker and current Git/worktree facts.
- Existing project Harness manifest and mutable state.
- Runtime and templates bundled with the currently executing ECL Harness Engineer Skill.

An existing-project migration rejects `--analysis-bundle`. It does not run the extractor,
Analyzer, Auditor, Creator, renderer, independent reviewer, or project test suite.

## Runtime And Checkout Preflight

Before H1 run `project migrate --check --project-root <path>` from ECL Harness Engineer.
This previews the distribution in temporary storage without changing project files or healing
unfinished transactions. Inspect `runtime_diff`, `customizations`, `blockers`, `worktree_locations`
and `diff_digest`. A project without an identity reports initialization separately.

Compare managed files with their installed Runtime baseline or the bundled legacy fingerprints.
Review unknown edits, retired launchers and additional package files before replacement. Preserve
needed custom code outside the mirrored package or reconcile it with the upgrade. Only after H1
explicitly approves the reviewed replacements, supply `--accept-runtime-diff <diff_digest>`.
A changed diff requires renewed review. Structural blockers require repair regardless of approval.
The managed location block in the Integration workflow is synchronized separately. Reconcile
conflicting unmarked checkout instructions manually, preserving project-specific workflow steps.

Preserve existing Git local configuration. Active legacy internal records must agree with the
exact historical directory. Legacy `external_checkout` records must match their original path
digest and actual Git registration, independent of the current preference. Verify them during
preflight and persist a local binding on first mutating use. Preserve terminal history. Resolve
missing registrations and interrupted landing/cleanup before an upgrade. Finish active external
Integrations using a compatible Runtime before any downgrade.

## Review legacy Evolution instructions

Read `legacy_e1` in `project migrate --check` for the current file, one-based line number and
original text of each E1 reference. After migration, use the new `legacy_e1` list for the
remaining instructions. The scan covers Skill documentation, workflows, templates and rules.
It skips project Wiki pages, archives, and runtime state.

The Agent performing migration must read each remaining clause in context and reconcile its
meaning with automatic Evolution. Preserve local requirements to report the five claimed
Change IDs, distinguish the queued Changes, and limit I2 to authorizing the reviewed Integration.
Replace any instruction to request a separate approval or wait before claiming a due batch.
For generated rule views, edit `references/rules/red_lines.yaml` and regenerate the views.
Run `project doctor` again and verify that `legacy_e1` is empty before reporting completion.

## Project Stop Hooks

Migration updates the automatic claim instructions, pending flow, affected rules, and generated
views while retaining project notes. It merges the ECL Stop entry into `.codex/hooks.json`,
`.claude/settings.local.json`, and `.agents/hooks.json` in existing checkouts. New files use
Git common local excludes. Report any changed tracked configuration. No user settings are needed.

For future worktrees, `project doctor` reports legacy connectors. Preserve any custom connector
extensions. For stock connectors use explicit `project doctor --repair-links` on the intended
branch and include the refreshed connectors when sharing that branch. An older branch can
register hooks after attaching by running `python <skill-dir>/scripts/ecl_stop.py --register .`
in its checkout.

## Preserved State

- Keep the opaque project id and analysis status.
- Preserve every project Wiki document body, ID, layer, kind, status, knowledge owner, module, and
  evidence declaration.
- Preserve Change evidence and INDEX, coordination Registry contracts and events, Integration
  records, Evolution windows/results, and project Skill Git sidecars.
- Preserve tracked business-project routes and connectors during a normal migration. Repair them
  only through an explicit `project doctor --repair-links` operation. A single-Lane-to-Git mode
  transition may install the required multi-Lane route and connectors as part of that transition.
- Persist only project-relative or Skill-relative paths.
- Rebind nonterminal Lane ownership only when a schema or Git-mode transition requires it.

## One-Time Knowledge Conversion

Migration converts the retired `managed_by: renderer` marker to `managed_by: agent`. The conversion
changes only that frontmatter field, then updates document content digests and the generated
Catalog. Existing source fingerprints remain unchanged so migration cannot erase an unresolved
source-drift signal.

A legacy `project_wiki/index.json` is also converted once: missing mechanical frontmatter is added,
source fingerprints are imported into `.ecl-baselines.json`, `catalog.md` is generated, and the old
index is removed. Document bodies are not regenerated. `doctor` reports either legacy format and
recommends migration; it never modifies knowledge automatically.

## Transaction

1. Validate project identity, manifest schema, physical paths, links, and exclusive-writer state.
2. Copy current non-state Harness content into a staged migration candidate.
3. Replace the bundled Runtime, shared Runtime references, and rendered route-repair templates in
   the candidate. Remove obsolete duplicate `.tpl` copies from an installed project Harness.
4. Perform legacy index and renderer-ownership conversions when present.
5. Rebuild the Catalog and baseline metadata, then run mechanical knowledge validation.
6. Compute the exact managed-file differences and apply them through the crash-recoverable file-set
   transaction while leaving mutable state and repository sidecars in place.
7. Repair untracked Runtime discovery links and portable Registry paths, increment
   `skill_revision`, and commit the transaction. Do not rewrite tracked business-project routes
   unless the migration is performing a single-Lane-to-Git mode transition.

Before the transaction enters `committing`, a failure restores content, manifest and mutable state
snapshots, routes, and newly created links. After `committing`, content and terminal state are kept
together and recovery only finishes candidate, backup, journal, and completion-marker cleanup. No
partial migration is reported as successful.

The transaction never renames the project Harness root. Each changed file is written through a
same-directory temporary file, flushed, and atomically replaced. The external recovery journal
stores affected-file backups and progress so the next Runtime command can rollback an interrupted
update. Ordinary Retire operations may leave empty directories; only an explicit file/directory
path conversion removes a required empty directory. Runtime commands wait for the filesystem
operation lock, and direct filesystem readers must not scan Harness content during migration.

## Acceptance

- Runtime/schema/templates match the current ECL distribution.
- A normal migration leaves tracked `AGENTS.md`, `CLAUDE.md`, and
  `scripts/harness-skill-link.*` bytes unchanged; explicit route repair uses the templates installed
  by the migration.
- Project knowledge bodies and semantic metadata are unchanged except the explicit ownership
  conversion.
- Catalog and source baseline are valid; old source fingerprints survive ownership conversion.
- Change, Registry, Integration, Evolution, project id, and Git-sharing state are preserved.
- `project doctor`, targeted knowledge check, rule views, and route checks are healthy apart from
  separately reported pre-existing findings.
