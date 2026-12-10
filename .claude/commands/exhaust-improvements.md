---
description: Exhaustive multi-lens improvement and security review of agent-context-sync (by-hand plan reconcile, the repo's own gate, Anthropic security guidance, grok-wiki, Cloudflare security-audit, Codex Security, GPT-6-Astra), adversarially verified into one ranked backlog. Thin adapter over the canonical command in reso-management-app.
argument-hint: "[all|gather-only|consolidate|<lens-name>] [--implement-safe|--plan-only]"
allowed-tools: ["Bash", "Glob", "Grep", "Read", "Edit", "Task", "Skill", "Workflow"]
---

# /exhaust-improvements — agent-context-sync adapter

**The method is not here.** Read it from trunk, including its § "Running in a sibling reso repo"
(everything it says about a sibling applies here too):

```bash
git -C ~/Development/reso-management-app fetch -q origin main
git -C ~/Development/reso-management-app show origin/main:.claude/commands/exhaust-improvements.md
```

Run its saved workflow from a copy: `git -C ~/Development/reso-management-app show
origin/main:.claude/workflows/exhaust-improvements.js > .claude/tmp/exhaust/exhaust-improvements.js`, then
`Workflow({ scriptPath, args })`. `.claude/tmp/` stays out of every commit (`.gitignore` tracks only
`.claude/commands/`).

## What differs here

- **Stack:** a Python 3.11 command-line tool (`agentsync`, `src/agentsync/`, uv, ruff, mypy strict, pytest-xdist)
  with a bash installer (`scripts/install.sh`), a Swift launcher and speech helper, C probes and a Node toolchain
  used only for diagrams and the launch film. No React, no Next, no web server: lenses B, E, I and J do not apply.
  Run lenses A (by hand), C, D, F, G, H and K.
- **Dedup ledger:** `docs/plans/IMPROVEMENT_LEDGER.md` (created by the first pass, 2026-12-10). Also dedup against
  `docs/plans/implementation.md`, `docs/design/CONTRACTS.md`, `docs/design/receipts/` and `docs/research/`: the
  repo went through 50 review rounds (B13), and most defect classes are already adjudicated there.
- **Lens C (gates)** is `scripts/gate.sh`, which runs exactly the list in `CLAUDE.md` § Gate and ends
  `GATE GREEN at <sha>`. Run it with `run_in_background`: it can print `QUEUED` while it waits for a test slot.
- **Security surface:** Microsoft Graph sign-in and token cache (`src/agentsync/graph/`), the delta and since-token
  cursors in the SQLite manifest, every path built from a remote name (drive items, mail subjects, Teams
  attachments) on its way to `docs/mirror/`, the converters' parsing of untrusted Office, PDF and `.eml` files,
  subprocess calls (git, pandoc, the Swift helpers), the installer and its download hosts, the LaunchAgent, and
  the setup report (`agentsync report`), which a user pastes into a public issue.
- **Public repo:** a security finding that is not yet fixed never goes into a committed file here. The committed
  report and ledger name only fixed or rejected items and say "N open findings held privately"; the open ones go
  to `~/Development/claude-private/reviews/<date>/agent-context-sync-exhaust.md`.

## DO-NOT-FIX landmines

- **No lens reads the mirrored company documents.** Never read, list, grep or open anything under `~/agent-context`
  or `~/Library/CloudStorage`, or the live agentsync state and config directories; review the code and its tests
  only, and no lens sends a mirrored document anywhere.
- **No lens executes agentsync or a repo script.** A run of `agentsync`, `scripts/install.sh`,
  `scripts/tenant-probes.sh` or the LaunchAgent can sync company documents, sign in to Microsoft Graph, or
  overwrite the live agentsync-docs skill; pytest runs only under `tests/` (its conftest isolates HOME).
- **Graph tokens and the sync cursor are credentials and durable state.** A change to how either is stored or
  refreshed is an escalation surface: file it with `cc-decide open`, never land it mid-sweep.
- **Never name the tenant.** The repo is public; use Contoso in every finding, plan and commit.
- **Zero-IT corporate Mac.** No Entra app registration, admin consent, code signing or MDM can be assumed on the
  target machine; a fix that needs one is not a drop-in.
- **Release over polish (operator ruling 2026-11-29).** Build only field-reported items and reproducible sync
  blockers, data loss or disclosure; wording, doc style and test-organisation nits go to the ledger as deferred.

## Landing

Landing to `main` is free: `scripts/ship-land.sh`, typed exactly so (`CLAUDE.md` § Landing), then read the push's
CI back. Installing a LaunchAgent and rewriting published history are the operator's.
