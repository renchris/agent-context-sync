---
status: complete
---

# Exhaust-improvements report — 2026-12-10 @ `0ea4234b7`

The first `/exhaust-improvements` pass on this repo (method: reso-management-app's canonical command; adapter:
`.claude/commands/exhaust-improvements.md`). No ledger existed, so every lens ran a full first enumeration. The repo
is public: **4 open security findings are held privately** and are not described here. Dedup ledger and pass log:
`IMPROVEMENT_LEDGER.md`.

Phase 0 (Agent Team Orchestration): none here, as this is a report; the queued work's execution locus is in
`exhaust-followups-2026-12-10.md`. Build readiness: n/a — this repo's own Python, no other platform.

## What it found

- **3 landed:** two disclosure fixes (an excluded file could be published; the shell fallback setup report named
  pages) and this repo's adapter.
- **11 queued:** verified data-integrity defects, in `exhaust-followups-2026-12-10.md`, to start after the release
  candidate's field paste (operator ruling 2026-11-29: release over polish). One of them waits on a decision about
  when the sync cursor is staged (`0b8810a2ffed`).
- **4 held privately:** open security findings. The highest-ranked cluster of the pass is one of them: three lenses
  (F, G, H) reached it independently, and H confirmed it with measurements.
- **13 rejected:** by design, false positive or low value, each with its reason in the ledger.
- **Plans reconciled (lens A):** `kiss-simplification.md` and `test-suite-performance.md` landed;
  `bring-back-ocr.md`, `cli-conventions.md`, `implementation.md` and `meeting-video.md` partial. Every status
  matches its frontmatter, so no plan needed a doc-truth edit.

## Lenses

| Lens | Decision | Result |
|---|---|---|
| A by-hand plan reconcile | full | 6 plan statuses, all verified; 1 net-new disclosure (landed), 1 rejected |
| B react-doctor, E composition, I react-best-practices, J Next.js docs | not applicable | no React or Next (`package.json` has neither; a Python CLI) |
| C the repo's gate | full | every static step green (ruff, format, mypy, shellcheck, scripts ruff, node, diagrams, probes); the scanner and deploy-pack test parts passed; the land gate ran the whole set |
| D security guidance, first principles | full (grep-led) | 1 candidate, refuted |
| F grok-wiki (cross-file) | full | 24 findings, each given its own refuter: 16 survived (1 landed, 11 queued, 4 held privately), 8 rejected |
| G Cloudflare security-audit (hunter) | full, partial coverage | 4 leads: 1 confirmed by H (held privately), 3 rejected |
| H codex-security (confirmer) | full, partial coverage | confirmed G's lead; its own scan reported nothing beyond it |
| K GPT-6-Astra | full, **no coverage** | all 5 shards stopped by OpenAI's cyber safeguard: a gap, not a clean result |

Every finding entered a default-to-refute verify stage on Opus at xhigh (two refuters for a security cluster).

## Tooling defects this pass hit (fixed for this run, reported to the sweep lead)

- The saved workflow's Astra drivers write to one shared `/tmp/exhaust-astra/` folder with no repo in the path, so
  lanes running at once overwrote or refused each other's prompts. K was re-run from a lane-private folder.
- Lens H hung for 46 minutes on a `git push` between scratch repos: that command waits at an operator permission
  prompt a workflow agent cannot answer. Its brief now forbids `git push`, and the run resumed from cache.
- The pre-gate's test phase took over an hour at a load near 320 and was stopped at 23% of its last part with no
  failure; `scripts/ship-land.sh` runs the whole gate before the push.
