# Periodic Harness Evolution Review

## Trigger

Maintain a global set of evaluated Change ids. A Change is eligible when it is unique, completed,
validated, evidence-complete, and not abandoned. Integration Records, Evolution work, and small
tasks without a Change are excluded.

When five unevaluated eligible Changes exist, create `state/evolution/pending.json`. Any parallel
work Lane may make the global count reach five. After `change close` returns `evolution.due`,
finish the handoff and run `evolve check --claim-owner <session-id>`. The first session to
claim runs one batch, regardless of worker role. Leave later batches queued.

The project Stop hook is a fallback. Codex and Claude Code receive `block`, Antigravity receives
`continue`. The English continuation identifies the owner, the five Changes, and the workflow.
Skip recursive continuations and Antigravity error or cancellation events. Missing scripts,
idle projects, contention, and adapter errors produce no continuation. Successful Stop claims and
resumes appear in `state/evolution/stop.jsonl`. Codex duplicate notifications with the same
session and turn ID produce one continuation for the active lease. Check `stop-errors.jsonl` in
the same directory for adapter exceptions and `results.tsv` for actual terminal outcomes.
Other hosts and untrusted checkouts can follow the same Skill workflow without a hook.

Order eligible Changes by `updated_at`, then `change_id`, and place the first five IDs in
`pending.json`. The automatic claim binds that recorded set. The lease copies the same IDs and rejects a
mismatch; later eligible Changes remain queued for the next review.

## Exclusive Evolution Lease

At claim time, acquire the exclusive Evolution lease at
`state/registry/locks/evolution-owner/` using an atomic directory create. If another process holds
the lease, leave it to that owner. The owner may resume with the same ID. An explicit claim by
that owner or a successful stage renews the lease. After two hours without progress another session
can take over. For manual recovery, inspect `evolve status` and run `evolve release --owner <id>`.
Both recovery paths discard abandoned staging and keep the batch eligible. Store the current
non-state Harness content digest in the lease record. This
verifies later changes but does not provide a snapshot or rollback. The lease records the fixed set
of Change IDs under review. Changes completed during the review queue for the next set and must not
be marked evaluated by the current proposal.

The automatic claim command first acquires the exclusive write lock, then creates the Evolution lease. It
holds both through proposal authoring, candidate staging, independent review, and terminal result;
retry `integrate complete` after Evolution finishes. Terminal cleanup
releases the lease before the write lock. The command-level filesystem lock remains outermost, and
the short `evolution-state` Registry lock is acquired only inside it.

## Evidence Set

Read the Change INDEX and compact Registry summaries first. Read project Harness Change
summaries and reviews only when needed.
Unintegrated Changes may reveal workflow, correction, or validation evidence, but their product
implementation details alone cannot become stable project rules before Integration into the
recorded target branch.

## Proposal

Create a proposal before editing current Harness content. Classify every candidate:

- Promote: repeated evidence warrants a current rule, template, script, test, or knowledge entry.
- Retain: the current rule still covers a live risk.
- Merge: duplicate current rules should become one shorter rule.
- Retire: current guidance is stale or mechanically superseded.
- Archive-only: evidence is historical or one-off and should not enter current context.

`Retain` is a proposal classification for existing content. Terminal status `keep` means the staged
candidate was accepted and applied; the two terms are not interchangeable.

Prefer improving an existing owner over adding a new file or workflow.
Before creating project knowledge, search the catalog by module, knowledge owner, kind, and task
terms; read documents with the same knowledge owner, directly linked documents, and likely semantic
neighbors. A proposal that adds
a document explains why Merge or Replace is not appropriate. Keep Change history in archive rather
than copying it into stable knowledge.

## Independent Review

Use a native independent agent that did not author the proposal. Score:

| Dimension | Weight |
| --- | ---: |
| Evidence grounding | 30 |
| Project relevance | 25 |
| Mechanical enforceability | 15 |
| Regression safety | 20 |
| Context cost | 10 |

Apply only when score is at least 80, no blocking issue exists, and the stated Harness/project
validation passes, including any declared required full test. A dry-run score can never produce
`keep`. Status `keep` means accepted and applied. Status `noop` means review completed with no
candidate because no lasting update was needed. If no independent reviewer is available, record a
staged candidate as `rejected --judge-unavailable`; use `noop --judge-unavailable` only when no
candidate was formed.
The candidate must preserve `references/audit-rubric.json`; Evolution cannot change the formula or
weaken the acceptance checks used for its own review.

## Apply The Accepted Update

A passing proposal applies automatically. Validate intended files before
applying the update. Apply the complete candidate through a file-set transaction: back up affected
files in the external recovery journal, replace each changed file atomically in its own directory,
and rollback the original file set if any operation or terminal-state write fails. Temporary
staging and recovery backups are implementation details and must be deleted after commit; do not
create a persistent snapshot, rollback product, or second project Harness root.

Before the transaction enters `committing`, recovery rolls back content and Evolution state
together. After `committing`, the accepted content and terminal state remain authoritative;
recovery only completes candidate, backup, journal, and completion-marker cleanup.

Record one terminal row in `state/evolution/results.tsv` with timestamp, proposal id, evaluated
Change ids, score, status, eval mode, and note. Allowed statuses are `keep`, `rejected`, and `noop`.
Update the evaluated id set and clear pending only after the terminal result is durable.

Concurrent edits to the project Wiki or other Harness content prevent `keep`. Preserve those edits
and finish with `rejected` for a staged candidate or `noop` if none exists. When review is available,
`keep` and `rejected` require a staged candidate and an
independent report bound to its exact candidate digest; only `keep` applies it. `noop` requires no
candidate and a null candidate digest. A kept result increments `manifest.skill_revision`.

Default to `creation-delta.json + artifacts/` for agent-maintained L1/L2/L3 documents, rules,
workflows, templates, checks, helpers, and routes. Start from the five Change summaries/reviews,
Integration signals, knowledge impacts, affected catalog entries, matching knowledge owners and
direct links. Review retained, merged, removed, and archived knowledge. Expand to the complete
Catalog, complete rule source, or wider source analysis only when evidence reveals cross-owner
duplication, broad drift, a global rule conflict, or structural change.

When broad source analysis is useful, Evolution may accept the complete four-file analysis bundle as
evidence. It still applies only the Create/Replace/Merge/Retire entries explicitly named in
`creation-delta.json`; profile, architecture, and audit are not installed into `state/analysis` and
do not invoke the project Wiki renderer. An explicit semantic audit remains read-only.

Stage a complete non-state Skill candidate. Recompute its managed-content digest immediately before
the transaction and reject any candidate modification after validation. For `keep`, also reject a
source-state change made after staging. A rejected candidate may still be recorded after source
drift because it is never applied. Compute the exact Create, Replace, Retire, and required path-type
conversion operations from that candidate. Apply ordinary content first, generated navigation and
source baselines next, `SKILL.md` as the final content entrypoint, and retire unreferenced files
last. Recompute the complete managed-content digest before writing terminal Evolution state.

Never rename the project Harness root, move mutable `state`, or move project Skill repository
sidecars. The external recovery journal stores affected-file backups, operation progress, and
state-file snapshots only until commit or rollback. The filesystem operation lock serializes
Runtime readers and writers during the file-set transaction, while the exclusive write lock
prevents Integration finalization from overlapping Evolution. Direct filesystem readers do not
participate in that lock and must not scan Harness content during an accepted Evolution update.

Hold the Evolution state lock while validating the fixed set of Change IDs, applying the candidate,
appending the terminal result, updating evaluated IDs, and computing the next set. On failure,
restore both content and persisted state snapshots while retaining the Evolution lease and
exclusive-write-lock records for diagnosis and retry. Changes completed during proposal or staging
remain allowed and queue normally.

Do not run an Evolution reviewer for Changes one through four. Integration records canonical and
Registry outcomes as evidence; after landing, the same task directly synchronizes affected current
Markdown and runs `change reindex`. That lightweight synchronization does not trigger Evolution.
