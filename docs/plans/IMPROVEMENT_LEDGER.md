---
status: complete
---

# Improvement ledger

The dedup ledger of `/exhaust-improvements` (adapter: `.claude/commands/exhaust-improvements.md`). Every pass reads
it first and raises nothing it already adjudicated without new evidence. The repo is public: a security finding that
is not fixed never appears here, only its count ("N open findings held privately").

## Pass log

| Date | Scanned sha | Lenses run | Security enumeration (tool, scope, complete or partial) | NOT covered |
|---|---|---|---|---|
| 2026-12-10 | `0ea4234b7` (H's bundle: `d4ec10eaa`, the same tree plus the adapter and the F6 fix) | A (by hand), C, D, F, G, H, K; B, E, I, J not applicable (no React or Next: `package.json` has no `react`/`next`, `pyproject.toml` is a Python CLI) | G (Cloudflare security-audit-skill @ `c1c8a8c`): whole repo, **partial** (single agent, no independent coverage critics). H (codex-security): whole repo, **partial** (13 surfaces sealed). K (GPT-6-Astra @ max): whole repo in 5 shards, **none** (all 5 stopped by OpenAI's cyber safeguard). D: first-principles, whole `src/`, partial (grep-led). | G deferred: `manifest.py`, `classifier.py`, `config.py`, `cycle.py`, `publish.py`, `materialise.py`, `paths.py`, `graph/drive.py`, `graph/mail.py`, `graph/discover.py`, `net.py`, the pdf/eml/msg/ocr/media converters, `ops/launchd.py`, `ops/doctor.py`. H deferred: `setup_report.py` and `report_cuts.py` (the public report's redaction engine), the body of `scripts/install.sh`, governance's destructive commands, the other converters, the Graph arms and `net.py`, the state and ops modules, CI/dev/docs. K: everything. A: `bring-back-ocr.md` rounds 1-49 and `cli-conventions.md` sections 2-7 read by heading only. C: the pre-gate's test phase was stopped at 23% of its last part (no failure so far); the land gate re-ran the full set. |

## Landed

| Pass | Item | Commit |
|---|---|---|
| 2026-12-10 | Exclude globs did not span a newline in an earlier path segment, so an excluded file could be published (lens F) | `d3cfda352` |
| 2026-12-10 | The shell fallback setup report's Doctor section printed status's `last_run.land_gate` row whole, naming pages; `10f84fc32` had cut it in the agentsync report only (lens A) | `221f40cf2` |
| 2026-12-10 | This adapter, and `.gitignore` tracking `.claude/commands/` only | `d4ec10eaa` |

## Queued

| Pass | Where | What |
|---|---|---|
| 2026-12-10 | `docs/plans/exhaust-followups-2026-12-10.md` | 11 verified data-integrity defects (Q1-Q11), after the release candidate's field paste; Q6 waits on decision `0b8810a2ffed` (cursor staging) |
| 2026-12-10 | held privately | 4 open security findings |

## Considered and rejected / by design (do not re-surface without new evidence)

| Pass | Finding | Where | Verdict | Why |
|---|---|---|---|---|
| 2026-12-10 | Explicit provider deletes and their folder descendants skip the deletion breaker | `src/agentsync/cycle.py:7350` | by design | CONTRACTS.md § 9 (durability order) and § 5 (Deletion): explicit tombstones always apply; the breaker gates absence-based candidates only |
| 2026-12-10 | The reconcile job is phase-locked behind the poll job and starves | `src/agentsync/cycle.py:9730` | false positive | The contention is accepted design (agent-context-sync.md § 4.7); a starved reconcile is not shown by source, and an interactive run promotes itself |
| 2026-12-10 | A future-dated inbox file makes every inbox pass incomplete | `src/agentsync/arm_local.py:1899` | by design | CONTRACTS.md `agentsync.arm_local` InboxArm.scan: withheld items make enumeration incomplete, pinned by tests |
| 2026-12-10 | `sources.toml` lost update between add-source and exclude-empty | `src/agentsync/config.py:1206` | low value | CONTRACTS.md F70: exclude-empty re-reads under the lock; the remaining window is milliseconds between two commands the person runs |
| 2026-12-10 | Graph error redaction stops at a quote inside a path-style delta URL | `src/agentsync/graph/client.py:81` | refuted | Only Graph's own error text could carry one, and real deltaLinks use the `?token=` query form |
| 2026-12-10 | `[graph] base_url` and `[convert] pandoc_path` are unchecked | `src/agentsync/config.py:643` | by design | `sources.toml` is the same user's config, code-equivalent by design (the launcher's header documents the trust boundary) |
| 2026-12-10 | Inbox (name, size) duplicate decided without reading bytes | `src/agentsync/cycle.py:7923` | by design | agent-context-sync.md § 4.2 (Arm C): the inbox dedup key is intentional |
| 2026-12-10 | Unlocked `Manifest()` opens could race a schema migration's backup | `src/agentsync/manifest.py:1441` | low value | Latent while `MANIFEST_SCHEMA_VERSION = 1`; no migration exists to race |
| 2026-12-10 | A Graph item flagged as malware is downloaded and published | `src/agentsync/graph/drive.py:275` | false positive | The Graph API refuses to download an infected file (receipts/C4-rclone.md:269); the unread `extra["malware"]` is a note, not a path to publish |
| 2026-12-10 | The tenant-remote allowlist reads the first fetch URL, while `purge --push` follows pushurl and pushInsteadOf | `src/agentsync/governance.py:4057` | low value | Both refuters: only the same user's own `.git/config` can set a pushurl; not a boundary an outsider crosses |
| 2026-12-10 | install.sh exports dependency constraints with `--no-hashes` | `scripts/install.sh:13702` | by design | CONTRACTS.md:23795-23799: the pins stop version drift; the uv installer itself is sha256-pinned |
| 2026-12-10 | `gitops.push_if_allowed` skips the remote allowlist | `src/agentsync/gitops.py:810` | low value | No caller in `src/`; CONTRACTS.md:3170 records the stub as intentionally unwired |
| 2026-12-10 | The blocked-run carry asks git about every carried page in one argv | `src/agentsync/cycle.py:4338` | low value | Only the commit message's and console line's counts are affected; nothing is lost or published wrong |
