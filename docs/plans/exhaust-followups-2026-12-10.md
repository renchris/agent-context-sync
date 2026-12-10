---
status: open
---

# Plan: correctness follow-ups from the 2026-12-10 exhaust-improvements pass

Scope (frozen, 2026-12-10): fix the verified data-integrity defects the first exhaust-improvements pass queued
(below), each with a test that fails on the old code. Security findings from the same pass are not here: the repo is
public, so they are held privately until fixed (report: `EXHAUST_IMPROVEMENTS_2026-12-10.md`).

Source: lens F (grok-wiki, a five-reader cross-file review at `0ea4234b7`), each finding then checked by its own Opus
xhigh refuter told to default to refuted (run `wf_dad15d60-6ef`). Every item below survived; the refuted ones are in
`IMPROVEMENT_LEDGER.md`. None was found recorded in `docs/plans`, `docs/design` or `docs/research` before.

**When.** The operator ruling of 2026-11-29 (B13 ends; release over polish) admits data loss, a stale or wrong page
published, and sync blockers. Every item here is one of those, but none is field-reported yet: start after the
release candidate's field paste, highest row first, unless a field report promotes one.

## Phase 0 (Agent Team Orchestration)

- **Execution locus per wave:** S (one dispatched session per wave). Wave 1 = Q1-Q3 (cycle and mail arm),
  Wave 2 = Q4-Q8 (drive arm, local arm, publish), Wave 3 = Q9-Q11 (locks, git, dead code). Q6 waits on its decision.
- **Lead budget:** the dispatching lead holds only this table; each wave session lands through `scripts/ship-land.sh`
  and reports its shas here.
- **Build readiness:** n/a — every unit is this repo's own Python, tested by its own gate; no other platform is named.

## Queue

| # | Defect | Where | Fix direction |
|---|---|---|---|
| Q1 | A mail FULL pass (hourly reconcile, a 410, an expired sync state) reads a message moved to another folder as deleted upstream: its page becomes a deletion notice and a history purge is queued. A delta poll of the same move records `moved` with no purge. `MailArm.confirm_removed` exists and has no caller. | `src/agentsync/cycle.py:7566`, `src/agentsync/graph/mail.py:350-386` | For `graph_mail` absence candidates, call `confirm_removed` (GET by immutable id) before tombstoning: a found message becomes `moved` with no purge, a 404 stays `deleted-upstream`, any other error holds the candidate this pass. Test: an absent message GET still finds is tombstoned `moved` and no purge is queued. Not reachable on the field Mac today (mail comes through the inbox until consent). |
| Q2 | An interrupted or failed publish of an edited file leaves its page stale until the source is edited again: the new content hash is stored before conversion, the batch's catch commits it with the old output rows, and the next cycle reads the row as unchanged. | `src/agentsync/cycle.py:5866-5875`, `8078-8085` | Run each row of `_process_batch` under `manifest.savepoint()`, as `_replan_recording_stubs` already does (C2249); restore the row's page files and books on a raise. Test: `convert_file` raises `clio.Terminated` after an edit; the next run publishes the new body. |
| Q3 | An edited mail draft's body is never re-downloaded: mail rows carry size 0 and the received time, so a new `changeKey` is always metadata-only. | `src/agentsync/graph/mail.py:154-157`, `src/agentsync/classifier.py:226-231` | Select `isDraft` and `lastModifiedDateTime`; for drafts use the modified time as mtime so an edit reaches MAYBE_CHANGED. Check the stored delta link's `$select` before relying on the new fields. |
| Q4 | A Graph drive folder moved back into scope leaves its children tombstoned until the next reconcile: the tombstoned folder row still counts as known, so a delta pass does not walk its children. | `src/agentsync/graph/drive.py:679`, `src/agentsync/manifest.py:2187-2197` | Let the arm see the row's state; walk a TOMBSTONE folder's children on reappearance. |
| Q5 | The local arm's empty-root guard is defeated by one `.DS_Store` or an empty subfolder, so a reset or remounted sync folder with 25 or fewer files reads as complete and two passes tombstone every page and queue purges. | `src/agentsync/arm_local.py:1612-1622`, `src/agentsync/config.py:169-178` | Count OS junk matched only by `always_excluded` separately; a root holding only junk stays incomplete. |
| Q6 | An incomplete Graph drive FULL pass still stages its fresh delta link, so deletes made between the last poll and that pass are never replayed or inferred. **Decision first:** this changes when the sync cursor is staged, an escalation surface. | `src/agentsync/graph/drive.py:739-740` | Stage no cursor from a FULL that held a known item (`held_known`), so the next poll replays from the old link. |
| Q7 | One unpublishable item (a folder `Notes.md` beside a file `Notes`) fails its whole source every cycle, and the source's removals never run. | `src/agentsync/publish.py:924-937`, `src/agentsync/cycle.py:5707-5708` | Catch `PublishError`/`OSError` per row in `_publish` as `_rewrite` does; have `allocate_path` treat an existing directory as taken. |
| Q8 | A source folder named `<stem>.files` beside `<stem>.md` shares the page's sidecar folder, whose cleanup unlinks files it does not own. | `src/agentsync/publish.py:509-513`, `993-1010` | Reserve the `.files` suffix for sidecars in `mirror_rel_path`. |
| Q9 | A SIGTERM while git holds `index.lock` can leave the lock behind (`subprocess.run` kills git on the exception), and nothing clears it, so every later cycle fails at `git add`. | `src/agentsync/gitops.py:273`, `581`, `601-615` | SIGTERM git first and wait before SIGKILL; under the single-writer lock, clear a stale `index.lock` no git process holds; add a doctor line. |
| Q10 | Non-cycle lock holders (`exclude-empty`, purge, compact, forget) overwrite a dead cycle's lock body, so the FULL pass a crash should force is skipped. | `src/agentsync/ops/lock.py:405-424`, `456` | Keep a stale body a non-cycle holder broke, and write it back on release. |
| Q11 | Built but unwired: `MailArm.confirm_removed` (Q1 wires it), `Publisher.check_deletions`/`deletion_findings`, `lint_double_conversion` outside the land gate, `LintError`, five unused `DocsLayout` properties. | `src/agentsync/paths.py:336-346`, `386-391`; `src/agentsync/publish.py:2166-2232`; `src/agentsync/errors.py:132` | Wire or delete each, with its CONTRACTS.md entry. Release-over-polish: last, and only beside a wave that touches the file. |
