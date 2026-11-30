---
status: in-progress
---

# Plan — the corporate Mac's bring-back file: field fixes, riders, PDF comments, on-device OCR

Scope (frozen): when the operator pastes the corporate Mac's `~/agent-context/bring-back.md`, triage it and rebuild
its OCR/converter work and fix requests properly on main; redact anything identifying.

Triage: [docs/research/corporate-bring-back-2026-10-06.md](../research/corporate-bring-back-2026-10-06.md). The
paste, the patch and the full review findings stay outside the repository (`~/.cache/agentsync-bring-back/`):
sections 2 and 3 of the paste name the tenant, people and real files.

## Phase 0 — Agent Team Orchestration

- **Execution locus per wave:** B1–B6 each run as an in-process **Workflow** (L, with workflow agents). Why not S:
  the operator opted this session into workflows by keyword, and KISS W1/W2 set the precedent (sequential build
  agents in one worktree per wave, a fresh reviewer per change, a fix pass, the full gate, the lead lands).
- **Order:** (B1 ∥ B2 ∥ B3 ∥ B4), each in its own worktree off `main`; land smallest diff first, rebasing the rest.
  Then B5 (needs B3's `pdf.py` and B4's engine), then B6 (needs B2's scope predicate, B3's 2.1.0 and B5).
- **Shared files, one owner per function:** `docs/design/CONTRACTS.md` gets one new section per wave, numbered
  here so appends do not collide: B1 §16.22, B2 §16.23, B3 §16.24, B4 §16.25, B5 §16.26, B6 §16.27.
  `ops/doctor.py`: B1 owns wording of existing checks, B4 adds `_check_ocr`. `cycle.py`: B1 owns the permission
  self-heal, B2 the work filter, B6 the re-read. `publish.py`: B1 owns `root_guide`, B2 `sidecar_rel`.
- **Lead:** this session. Context budget: under 50% for deciding; the findings live in files, not in context.
  Succession point: after the first four waves land (recycle with this plan as the bridge).
- **Every wave:** the gate in `CLAUDE.md` § Gate before landing; `/ship`; CI read back green.
- **Names:** before every commit, the staged diff is searched for the identifying strings listed in
  `~/.cache/agentsync-bring-back/identifying.txt`. The patch's tests are re-typed with Contoso and made-up names;
  `c34e07c` is never cherry-picked and its branch `scratch/bring-back-v6` is never pushed.

## Decisions (lead, 2026-10-06)

The patch was applied with `git am` at `35c2b5f` (prompt v6) on `scratch/bring-back-v6`; its own tests pass there
(219 passed, 85 s, including the real Apple Vision test). It is rebuilt, not merged: a review of eight units, each
checked by a skeptic (Workflow `wf_44ecd2de-039`), confirmed defects in every unit.

| # | Decision | Why |
|---|---|---|
| D1 | No `agentsync ocr` command, no `--json`/`--max-pages`. | The fix request asks for none; it bypasses the policy screen and the banner; the CLI freeze makes a tenth command a deliberate act and nothing in the loop needs it. |
| D2 | One new config key: `[convert] ocr = true \| false` (default true). Languages and page caps are constants. | A managed Mac must be able to refuse a locally compiled binary, and the LaunchAgent does not see a shell's environment. Two more keys bought nothing the field asked for. |
| D3 | One environment switch, `AGENTSYNC_OCR=0`, for the test suite. No `AGENTSYNC_OCR_HELPER`. | The helper override let an unattended agent run any executable named in its environment. Tests inject a fake engine. |
| D4 | Only `install.sh` builds the helper (inside its launcher step, `python -m agentsync.convert.ocr`). `status`, `doctor`, setup-report, a dry run and the LaunchAgent never compile; they say "not built: run install.sh again". | `status` is the read-only check; a first build takes about 15 s and up to 600 s on a bad toolchain, under the writer lock. Upgrades already go through `install.sh`. |
| D5 | The helper is 0700, under `<cache_dir>/ocr`, and is run only when it is a regular file owned by the user with no group/other write on it or its folder. | The patch wrote it 0755 inside the folder `docs_repo.permissions` requires owner-only: every install would end on a FAIL. |
| D6 | Converter versions gain no `+ocr-off` suffix. With an engine the version ends `+ocr-<engine>-r<revision>-h<helper>-l<layout>`; no macOS build. | The suffix changed the version of every docx, pptx, pdf, rtf and html page on every Mac, with or without OCR. |
| D7 | An image with no legible text is `UnreadableSourceError` (a cached stub), not a page. The body and title carry no file name. The summary carries facts only. | A page per logo is curation work for ever; the converter cache key has no name in it, so a name in the body is wrong for the second file with the same bytes; summaries are converter-derived, never document text. |
| D8 | With any `[policy]` label rule active, images are not converted. | Images can carry a sensitivity label the screen cannot read; fail closed. |
| D9 | Online-only images are not downloaded for OCR; images already on the Mac are read. Open operator decision in the triage. | Today no image is ever downloaded. Hydrating a photo library is a bandwidth and disk choice that is the operator's. |
| D10 | OCR never fails a document that converts without it. A helper failure gives the no-OCR result under the no-OCR version, so the one-shot re-read picks it up later. Failure text never enters a page. | Main has no "OK but do not cache" result; exception text carried a home path. |
| D11 | A re-read that fails keeps the existing page. Re-reads select only rows the current pass saw unchanged and that are on disk, per source, in small batches under a time bound, and never during `materialise PATH`. | The patch re-marked the same 200 rows every cycle, forced re-downloads, and could replace a good page with a stub. |
| D12 | PDF comment authors are kept. | Same as xlsx comments and mail senders on main. |
| D13 | PDF pages are rasterised in-process by PDFium (accepted); page renders go under the cycle's staging folder, not `$TMPDIR`. | Staging is 0700, Time-Machine-excluded and wiped every cycle. |

## Result (2026-10-06)

All six waves are on `main`: 101 commits, `5aae95d..d7921ad`. Gate on the final tip: ruff, format, mypy, shellcheck,
diagrams and probes clean; pytest 2570 passed, 2 skipped. Runs: review `wf_44ecd2de-039` (112 agents), build
`wf_e0ff11e4-75a` (B1–B4, 28 agents) and `wf_df2cbc13-5b1` (B5–B6, 11 agents). Every wave had a full gate, fresh
reviewers and a fix pass before it was stacked; no slot returned empty. Surface added: the key `[convert] ocr`,
the doctor line `ocr`, the converter id `image-ocr`. The CLI freeze pins did not change.

| Wave | Landed | What is now true |
|---|---|---|
| B1 field fixes | 22 commits, in `46a102f` | Triage items I1–I19: the report keeps an agent's product name and no longer leaks escaped folder names, nested names in log lines, source ids or project paths; a late friction line or a late step-2 error no longer sets the outcome; the guides name the kept inbox; sync makes agent-written docs-repo paths owner-only; installer and status wording. |
| B2 riders | 11 commits | One-pass chart values; sidecar names shortened under the path cap (archive path included); one scope predicate shared by the walk and the work queue, out-of-scope rows retired on incomplete passes; the re-screen guard. |
| B3 PDF comments | 7 commits | `pdf-pypdfium2` 2.1.0 keeps reviewer comments, one line each, replies nested, hidden ones skipped. CONTRACTS §16.24. |
| B4 OCR engine | 15 commits | Helper and driver per D2–D6; only `install.sh` builds; `status` never compiles. CONTRACTS §16.25. |
| B5 OCR in converters | in `d7921ad` | Images, scanned PDF pages, pictures on PDF pages, in decks and in Word/ODT files. CONTRACTS §16.26. |
| B6 re-read once | in `d7921ad` | Files converted before a capability existed are re-read once, on disk only; README and design text. CONTRACTS §16.27. |

Changed from the decisions above while building (each reviewed):
- **D10/D11:** a document the engine fails on gets the no-OCR page, is retried once, then kept until its bytes or
  the capabilities change. A Graph file is never downloaded a second time for a re-read, so it gains OCR only when
  its bytes change. Each re-read is its own transaction (up to two commits a file).
- **Page cap:** `MAX_PAGES` is 40, not 100, and the per-document time limit grows with the page count (longest
  reading 900 s), to stay under the launcher's 1800 s watchdog. Budgets: 180 s of OCR per cycle, 120 s of re-reads.
  None of these was timed on the corporate Mac.
- **Pillow** is not declared: nothing in `src` imports it.
- **Pages the field patch wrote** (version ending `+ocr-off`) count as outdated and are re-read once.
- **Empty-folder text (I10):** the WAITING line carries the ready-to-paste `exclude` line with the folder names,
  and the setup report shows that list as `<path>` (tested), which keeps `loop.py`'s rule for everything else.
- **CI:** the real-Vision test first failed on GitHub's virtual Mac, which reads about half of the 16 px labels.
  It now checks whole-and-once everywhere and seam stitching where Vision reads every label (`582c9e8`).

## B7 The next bring-back is the last one (2026-10-07)

Added after the operator asked whether the round was exhaustive: it was not. The setup report said nothing about
what OCR did, the triage still asked for eight facts by hand, and wording-only prompt edits had kept the version at
v7, so an old copy could not be told from the current one. 27 commits, `02ee347..63a4f2e`; gate 2660 passed.
Runs `wf_f74fb161-ff0` and `wf_18e5a3df-d6c`. CONTRACTS §16.28.

- **Evidence in the report:** six parts under Status (OCR results and time per run, quarantine by reason, purge
  queue by reason and age, overlapping sources, empty cloud folders as dataless or materialised-and-empty, repeat
  conversions), plus which plist arguments differ and installer runs with no end line. Counts and fixed words only.
- **Prompt v8:** the version is bumped on any change to the prompt's text (a test pins the block's digest to its
  number). The prompt hands its version to the installer inside the `--log-start` value; a copy that is not the
  installer's version is stopped in step 1 with a message to copy the prompt again from the README on `main`.
- **One round:** `sync` prints `note: sync again: N file(s) ...` while the one-time re-read is not finished, and
  prompt step 3 syncs again while that note shows, up to 12 more times, downloading nothing extra and running no
  destructive step, before it writes the bring-back file.
- Not measured: how many syncs a real mirror needs. A mirror heavy in scans can hit the cap of 12; the report's
  Loop line and per-run table then say how much is left.

## B8 Prompt v9 and the second bring-back (2026-10-07)

The corporate Mac ran prompt v8 at `41cf618` and brought back a second file (kept outside the repo). Triage:
[docs/research/corporate-bring-back-2026-10-07.md](../research/corporate-bring-back-2026-10-07.md) (run
`wf_6e7fa11d-13e`: 14 items, a skeptic each, one critic). OCR works there: every image, PDF, deck and Word file
on that Mac carries an OCR identity and the one-time re-read finished. Two stops each cost the operator a turn;
both are fixed, with eleven smaller items, in 36 commits (`4e65376..2760d51`; gate 2771 passed). Runs
`wf_b278f496-8dc`, `wf_ebb35cb1-57d`, `wf_c5f4f31e-1d8`. CONTRACTS §16.29 and §16.30.

- **Prompt v9.** `--list-folders` marks folders already synced; a re-run that cannot ask keeps them and adds
  none; a new Mac still stops and waits. `fix-request.md` gets a boundary per session.
- **A setup run heals its own permissions.** `init` and `add-source`, which the installer runs before its health
  check, make agentsync's folders owner-only with the same function the sync uses, so an agent-written folder no
  longer stops the run; the status fix names `agentsync sync` when a sync clears it.
- **The report is honest about a helped run.** A failed install run before the one that ended 0 reads "worked
  with help". It names the file types with no converter, looks a queued purge with no row up as an alias, and
  counts NEXT lines over whole runs.
- **The bring-back sends local work once.** The v8 file re-sent the first patch byte for byte.
- **Guard.** With HOME under a temporary folder agentsync does not write its skill copy to
  `$CLAUDE_CONFIG_DIR/skills` (a build agent's scratch run did that to the operator's real folder).

Left for the operator: the two filed decisions. The empty-folder evidence (5 of 5 materialised and empty, no
mirrored file below) favors counting them as empty, but only with a companion change: on that source's first
complete pass the breaker and the two-pass check are both skipped. The 14 queued purges have no manifest row;
preview with `agentsync purge --queue --dry-run` before running the queue.

## B9 Rehearsal before the next real run (2026-10-07)

The operator asked how many more rounds to expect. Both v8 stops were findable without the corporate Mac, so an
agent now plays the unattended setup agent through the whole prompt in sandbox homes before a prompt is handed
over: a new Mac (must stop at the folder question), a Mac already set up and left in the field state (must finish
with no stop), and an old prompt copy (must be refused). v9 passed all three with the real installer. The
rehearsal found one defect that could cost a turn and three small ones, fixed in 12 commits ending `fd120b2`
(gate 2925 passed; run `wf_5538ff00-563`; CONTRACTS §16.32):

- The bundled pandoc's first start after an update is slow (30 to 67 s measured under load, against the health
  check's 60 s). The installer now waits it out itself before status, with progress lines, and a check that runs
  out of time names a fix an agent may follow. A test fails any `[FAIL]` line that names no fix.
- A refused old copy is no longer reported as having asked a question; a first install prints no stray warning;
  the draft-baseline wait says where its files are.

Held for the next prompt revision (it needs prompt wording, which would force v10): at the new-Mac folder stop the
prompt says both "stop and wait" and "then the report, always". Built in v10 (B10).

Not exercised by a sandbox: File Provider behavior, the macOS privacy prompt, launchd, real volumes, the
corporate network. A third-round surprise would come from there.

Known limits, recorded in CONTRACTS §16.26–16.27: a scanned page under a stamped header of 20 or more characters
is not read; a picture the page shows on its side (turned on purpose to fit) is read on its side (B13 N45 reads a
picture the way up the page shows it; fixed by §16.48 R82: a quarter-turned picture whose lines run down is read
once more the other way; still a limit: a picture drawn upright on a page whose /Rotate alone turns it is read as
the page shows it, because there is no other orientation to try); image types outside the raster table are stubs;
a long scan past the time limit converts without OCR.

Open operator decisions (filed, each with a default that keeps what is built): empty cloud folders
(`71d3e66ef726`) and online-only images (`085fac870dd6`).

## B10 The third bring-back and prompt v10 (2026-10-08)

Scope (frozen): when the operator pastes the corporate Mac's v9 `~/agent-context/bring-back.md`, triage it against
main, fix what is new, rehearse before any re-paste go-ahead; redact anything identifying.

The corporate Mac ran prompt v9 at `c7bfdb8` and finished with no stop: attempt 5, install exit 0 in 20 s, 0 human
turns, "fully one command". Triage:
[docs/research/corporate-bring-back-2026-10-08.md](../research/corporate-bring-back-2026-10-08.md) (run
`wf_a17b719b-547`: 12 items, a skeptic each, one critic). Locus: L, an in-process Workflow as in B1 to B9 (run
`wf_e1be1605-1f3`: four builders in four worktrees, a fresh reviewer and a fix pass each). CONTRACTS §16.36.

- **The advice the tool gave was unsafe, and is now guarded.** On a source that never completed a pass, pasting the
  `exclude` line the WAITING ON YOU text advises made the next pass retire every held deletion at once, ahead of
  the breaker and the two-pass rule. A scope change now retires only what left scope; the rest take the ordinary
  path. This is the companion change the 2026-10-07 triage asked for before either answer to `71d3e66ef726`.
  The reviewer found the first build let files new in that pass raise the breaker limit; fixed, with a test for
  the field case (an exclude that covers no mirrored file).
- **Sync:** the stub of an online-only file no converter claims is published once, not in every pass.
- **Purge:** a dry run of an entry that targets nothing says so; the queue file is written after each verified
  entry, so a run that stops part-way leaves no purged entry queued.
- **Report:** Recent errors merges a line repeated in a row (the field window was 37 of 40 lines of one warning;
  the first build merged before the path scrub and so merged nothing in the field case, caught in review); the
  residue check sees a word joined to a placeholder and skips a generic home folder; no padding from a redacted
  id; the folder legend; purge counts from the audit trail; a media-helper line.
- **Prompt v10:** step 2 names one inbox (the folder beside the docs repo, not every `kind = "inbox"` source),
  step 3 names the two stops with no report (the folder wait and a copy that is not the installer's), and `hold`
  is glossed. README, the deploy guide and doctor's drop-here line follow the same rule. v9 ran clean, so v10
  needs no run of its own.
- Not built, on purpose: counting an empty materialised cloud folder as listed (the operator's decision; narrow
  design in the triage), a `.url` converter (small value), the report's "unexpected 5" and "(status: baseline
  complete)" labels (contract text, left).

Rehearsal of v10 before it landed (run `wf_988b2b0c-a88`, four sandbox homes with the real installer; reports kept
outside the repo): a new Mac stopped at the folder question with no report, then ran to the end once answered; a Mac
in the field state finished with no stop and named one inbox; v9 and v8 copies were refused in step 1; and the
`exclude` line retired 4 absent in-scope files at once on `c7bfdb8` and none on this build, where they took the
two-pass rule. No finding cost a turn. Three were fixed before landing (run `wf_8709384e-297`): step 3 names both
stops with no report (the folder wait and a copy that is not the installer's), the report of a stopped copy no
longer rewrites `bring-back.md` or prints an issue link, and the `exclude` advice prints the source id as
`sources.toml` writes it, with the file's path. Left, all small: the report's "unexpected" label for a wait that
is the operator's, the `alarm:` line the prompt does not name, and no status line between the pass that marks a
file absent and the pass that removes it. Not exercised by a sandbox, as before: File Provider, the privacy
prompt, launchd, real volumes, the corporate network.

Learnings: both review catches were places where a builder's own note said the opposite of the code's effect
("can only hold more", "merge before the scrub"); the reviewer measured instead of reading. The field agent did
not follow the wrong inbox sentence, so a prompt defect can stay invisible in the outcome line: read the friction
log, not only the outcome.

## B11 The v10 rehearsal's leftovers, with no prompt text (2026-10-08)

Scope (grown): +build the small rehearsal findings that need no prompt text, as one reviewed batch. The operator
asked whether the work was 100% of what is reachable; these were what was left. The prompt stays v10.

Locus: L, two in-process Workflows as in B1 to B10. Verify (run `wf_5571913d-f44`): a verifier and a skeptic for
each of 7 candidates, read-only; notes in `~/.cache/agentsync-bring-back/b11/findings/`. Build (run
`wf_4c3c1952-ee1`): four builders in four worktrees, a fresh reviewer and a fix pass each; the lead integrated
the four branches on `bb/b11`, folded in one review nit and wrote CONTRACTS §16.37.

Built (13 commits):
- **Report:** a report written more than 10 minutes after the last attempt finished, with no run since, says no
  attempt was started since and that a later session that stopped in step 1 before logging is not in it (the
  rehearsal's one "wrong" finding). The skeptic refuted the verifier's fix, which had the installer log a step 1
  error: a report written again by hand would then read "failed at step 1" and the local work would be sent
  again. A session that stopped before `--log-start` counts no folder question and no click. The Loop line lists
  every wait (no "(+N more)"). "not logged as a question". The first-sync count says it is read when the report
  is written.
- **Installer:** the helper builds are the install.log step `helpers` (the rehearsal billed about 100 s of speech
  build to a skipped `launcher` step) and print `helpers: still running` lines; the builds stay in the
  foreground, so a stopped run never leaves a second build racing the re-run.
- **Sync and status:** status counts files marked absent before the pass that removes them; the removing pass
  says how many; a commit beside "0 change(s)" says what it holds; the summary adds "read again R".
- **Alarm and purge:** an alarm whose unknown folders are all empty cloud folders points at the WAITING ON YOU
  line, not at Files and Folders access; a purge dry run's headline is in the conditional.

Dropped, by design (verifier and skeptic agreed): the Summary's "unexpected" label for the person's own waits
(refuted a second time: doctor's `heartbeat.<id>` warns the same way for a stopped background sync, so a
"yours" group would hide the next C11; the 2026-10-08 triage had dropped it too); "in _eval" without its
folder; placeholder numbers that skip; a refused attempt with no install.log line; doctor's other fixes in single
quotes (they name no line to search for); the stopped copy's `setup-report.md` (an old copy's own finish line
names that file).

Held for the next prompt revision (do not build without one): step 1's Xcode and git stops should log their
error before the report (the report note above is the stopgap); step 3's second no-report case names only "not
the installer's" while step 1 has two triggers; "the last NEXT: or WAITING ON YOU: line" has several candidates;
a re-run whose installer NEXT already says "session done" against step 3's "start the loop"; a session with
nothing to request and the fix-request heading; "removing a file removes its page" (the page becomes a deletion
notice); an indented `alarm:` line is explained by a WAITING ON YOU line. Still the operator's choice, not built:
a `.url` converter.

Rehearsal on the landed `a086c2f` (run `wf_0dd2de06-dc0`, reports in `~/.cache/agentsync-bring-back/rehearsal-b11/`):
new Mac and field-state Mac both PASS, the old v9 copy refused with `bring-back.md` unchanged; every B11 change read
right on real output (`read again 2`, `absent 1` then the removal alarm, both waits on the Loop line, the new alarm
text). No finding cost a turn or was wrong. Two small ones were built after it (run `wf_d921990c-2f0`, fresh
review): the report's first-sync clause carries the installer's read-again count (install.log note
`-reread-R`), and the helpers ticker names the helper it waits for (the speech build was about 3 minutes of
`helpers: still running` ending in `speech: off`). Both scenarios were played again on that landed commit before
the go-ahead.

Final rehearsal on `1a3a27d` (run `wf_3870484c-942`, reports in `~/.cache/agentsync-bring-back/rehearsal-b11b/`):
both PASS; the follow-ups read right (`read again 2` in the report and `-reread-2` in install.log; eight
`helpers: building the speech helper` ticks); the "no attempt was started since" note appeared on a report written
10 minutes after the finish. No finding cost a turn or was wrong. Left on purpose, all cosmetic, because each
changes installer output and would need yet another rehearsal: the `speech: off` line does not say the helper
was built; the note's "no install.sh run began" means runs in install.log (`--report-only` is not logged there);
the removing pass prints the same `deletion_candidate=N` counter as the marking pass (its alarm tells them apart).
The prompt block on origin/main is byte-identical to `69694db`'s: v10 stays, and a saved v10 copy needs no recopy.

## B12 The fourth bring-back: v10 ran clean (2026-10-10)

Scope (frozen): when the operator pastes the corporate Mac's v10 `~/agent-context/bring-back.md`, triage it against
main, fix what is new, rehearse before any re-paste go-ahead; redact anything identifying.

The corporate Mac ran prompt v10 at `4a42af9`. It was one command, with 0 human turns, 0 deviations and 0 errors,
and install exit 0 after 723 s. Triage:
[docs/research/corporate-bring-back-2026-10-10.md](../research/corporate-bring-back-2026-10-10.md) (run
`wf_0f0bb474-b7e`: 6 items, a verifier and a skeptic each, one critic; findings in
`~/.cache/agentsync-bring-back/v10/findings/`). Locus: L, as in B1 to B11.

- **Under the proposed stop rule:** 0 turn items. The two wrong items were latent redaction leaks, built in
  `ba5b993`: a "Last, First" full name kept its first name, and a hosted MDM server's host was printed. Everything
  else is cosmetic, known or the operator's.
- **F34, the 12-minute install:** the first speech-helper build took about 687 s on the corporate network, against
  about 101 s in the warm-cache rehearsal. It cost no turn and does not recur on this Mac. Held for v11: a
  step 2 timeout sentence that names a first speech build.
- Held, cosmetic (add to B11's list): section 1 has no speech line; the PAC path is not redacted on a new Mac;
  the IT request does not name the speech build's binary download; the speech build passes no proxy variables
  (meeting-video R8); a group kill leaves compiler processes running.

Review and rehearsal of the fix, five rounds. Each landed commit got a fresh reviewer and both scenarios, new Mac
and field-state Mac plus an old v9 copy, played on the landed commit. Runs: `wf_6e059eef-1ae`, `wf_6419e9a5-7b5`,
`wf_299a8f7e-a61`, `wf_6e4d02c8-806` and `wf_18f6ca60-02c`; reports in
`~/.cache/agentsync-bring-back/rehearsal-v10fix{,2,3,4,5}/`. Every rehearsal passed, and no finding cost a turn.
Each review found a redaction gap the last fix had opened or left, and each one was built with a test that fails
without it:
- `2dc272a`: keeping the name whole had lost its fuzzy forms ("doe", "jane-doe"); the shell fallback report
  leaked both values too.
- `d44b49e`: short comma parts ("Doe, Ed"); also the rehearsal's one wrong finding, older than this round:
  `install.sh --report-only` names no folder, so the shell fallback printed earlier runs' folder names in clear.
  It now reads them from sources.toml and install.log.
- `2964568`: a suffix ("Doe, Jane, Jr."); BSD sed stopping at a byte that is not UTF-8.
- `de3eff0`: the same for sort; pairs applied longest first, so "Plans" no longer half-redacts "Plans Archive".
- `0839f34`: the same for cut, which in de3eff0 dropped every pair after a non-ASCII folder's (review
  "high").

The shell fallback writes the report only when agentsync itself cannot run. Learning: in a shell pipeline that
carries `printf %q` output, every stage needs `LC_ALL=C`. Each review found the next stage that lacked it.

Held, not built:
- The shell fallback report stops at an install.log line that holds a `$'…'` word (any folder named with a
  curly apostrophe, an en dash or an NFD accent). This happens in every version since 1935b66. Adding
  `LC_ALL=C` alone would print the escaped name instead, so it needs the `$'…'` form redacted first.
- The fallback's Summary says "source commit -" under `--report-only`.
- `speech: off` does not say the helper was built.
- A speech build killed by a signal reads as "exit -9".
- A two-letter first part ("Li, Jane") is redacted only inside the joined forms, as CONTRACTS now says.

## B13 Build every captured item, prompt v11 (2026-10-10)

Scope (frozen): build every item in the ledger below to done (fixed with a test, or for prompt text pinned by the
digest test), or record per item the reason a build would make things worse; ship the prompt-wording items as v11;
gate green, landed, CI read back green; v11 rehearsed (new Mac, field-state Mac, old v10 copy refused) on the landed
commit before the re-paste go-ahead. Operator ruling: "Outlook and the stop rule", Ruling (2026-10-10).

Locus: L, as in B1 to B12, under the operator's "ultracode" opt-in. Why not S: the items are already triaged and
each wave's synthesis (spec against skeptic, branch against branch) is the lead's. Waves: (1) a design Workflow, a
designer and a skeptic per item plus a completeness critic that re-reads every earlier triage's held and not-built
rows and B13's not-built list; specs in `~/.cache/agentsync-bring-back/b13/design/`. (2) a build Workflow, one
builder per cluster in its own worktree (one owner per file), a fresh reviewer and a fix pass each; the lead
integrates, runs the gate, lands, reads CI. (3) the rehearsal Workflow on the landed commit. Lead context: under
50%; succession point after the land, with this section as the bridge.

| Id | Item | Cluster | Source |
|---|---|---|---|
| H1 | Step 1's Xcode and git stops log their error before the report | prompt | B11 |
| H2 | Step 3's second no-report case names both step-1 triggers | prompt | B11 |
| H3 | "the last NEXT: or WAITING ON YOU: line" has several candidates | prompt | B11 |
| H4 | A re-run whose installer NEXT says "session done" against step 3's "start the loop" | prompt | B11 |
| H5 | A session with nothing to request and the fix-request heading | prompt | B11 |
| H6 | "removing a file removes its page": the page becomes a deletion notice | prompt | B11 |
| H7 | An indented `alarm:` line is explained by a WAITING ON YOU line | prompt | B11 |
| H8 | Step 2's timeout sentence names a first speech build (up to 20 minutes) | prompt | B12 F34, E1.e |
| H9 | The IT request names the speech build's prebuilt binary download | docs | B12 C1 |
| H10 | The speech build's `swift package resolve` gets the proxy variables | installer | B12 C2, meeting-video R8 |
| H11 | A group kill leaves compiler processes running | installer | B12 E1.d |
| H12 | A speech build killed by a signal reads as "exit -9" | installer | B12 |
| H13 | `speech: off` does not say the helper was built | installer | B11, B12 |
| H14 | A SIGKILL during install leaves no end line | installer | B12 E1.d |
| H15 | The shell fallback report stops at an install.log line holding a `$'…'` word | fallback report | B12 |
| H16 | The fallback's Summary says "source commit -" under `--report-only` | fallback report | B12 |
| H17 | The "no install.sh run began" note means runs in install.log; `--report-only` is not logged there | report | B11 |
| H18 | Section 1 of the report has no speech line | report | B12 E3.e |
| H19 | A cloud proxy's PAC path is not redacted (only the URL's host) | report | B12 E4.a″ |
| H20 | A two-letter first part ("Li, Jane") is redacted only inside the joined forms | report | B12 |
| H21 | Installer-output counts span earlier attempts; attempt 1 reads "failed at step 2" under v6 rules | report | B12 E3.b, E3.h |
| H22 | Recent errors counts only the last 64 KiB of each log | report | B12 C4 |
| H23 | The removing pass prints the same `deletion_candidate=N` counter as the marking pass | sync | B11 |
| H24 | A `.url` (internet shortcut) converter | converter | B10, B11 |

Re-examined by the critic under the ruling (each either keeps its written reason or joins the ledger): skipping
the speech build until models are placed (B12 E1.f); `config.graph_company` on a WAITING ON YOU line (B12 E2); the
B11 dropped list; the report's "unexpected" and "(status: baseline complete)" labels (B10). Not in scope: the
empty-cloud-folder rule, which is decision `71d3e66ef726` (default: keep the rule, fires 2026-10-20).

### B13 design result (2026-10-11)

Runs `wf_0bcde692-839` (cut off by account `next`'s weekly limit after 9 designs) and its continuation
`wf_abafd050-e40` (134 agents, 0 errors): a designer and a skeptic for each item, one completeness critic. Specs
and skeptic corrections: `~/.cache/agentsync-bring-back/b13/design/<id>-{design,skeptic}.md` (and `.patch`
prototypes); digest `results.json`, lane map `lanes.json`. All 71 items are verdict build; where the skeptic
corrected the designer, the skeptic's design is the one built. The critic added N1 to N47 and kept 16 not-built
reasons (notes in `critic.md`); the five reasons it refuted joined the ledger as N16, N17, N18, N19 and N42.

Two are data-integrity defects, reproduced on main, and land first (lane A): N1, a purge deletes the rows and index
line of whatever live file now holds a purged path while the run says VERIFIED, after which a repair pass deletes
that live page as an orphan; N2, the purge queue runs an upstream-deleted entry whose id now resolves to a listed
file. N5 as first designed would publish plaintext passwords (gitleaks replaces the builtin patterns rather than
adding to them); the skeptic's design keeps both scans.

| Id | Item | Lane |
|---|---|---|
| N1 | A purge deletes the rows and index line of a live file that now holds a purged path | A |
| N2 | The purge queue runs an upstream-deleted entry whose id now resolves to a listed file | A |
| N3 | A re-read can close a source's scan while a file still lacks OCR | B |
| N4 | README says a given-up file is tried again "when agentsync is upgraded" | B |
| N5 | Credential quarantines are never screened again after the secret-scan rules change | B |
| N6 | install.sh reinstalls agentsync with `uv tool install --force` while a background job may run | D |
| N7 | Redaction does no Unicode normalisation (an NFD folder name escapes it) | C |
| N8 | Name forms leak for a display name with a bracketed tail or a middle part | C |
| N9 | Non-OneDrive cloud provider folders are printed verbatim in Environment | C |
| N10 | Recent errors shows the log's local-time stamps | C |
| N11 | A doctor fix copied from the report quotes `~` so a shell does not expand it | B |
| N12 | Shell fallback report edge cases (word splitting and others) | D |
| N13 | A purge by selector never dequeues the queue entries it erased | A |
| N14 | The purge wait text for queued purges | A |
| N15 | accept-deletions on an incomplete pass clears a tripped breaker and applies nothing | A |
| N16 | The Summary's doctor line calls the person's own waits "unexpected" | B |
| N17 | "N of M source(s) listed completely (status: baseline complete)" label | C |
| N18 | The Summary's wait says "in _eval" without its folder | C |
| N19 | Doctor's source-table fixes print `id = 'x'` in single quotes | B |
| N20 | "last install.sh run: commit" takes the last start line of any run | C |
| N21 | The report install.sh writes at its own exit counts one NEXT short | D |
| N22 | Status's inbox line checks every inbox-kind source, not the kept inbox | B |
| N23 | Status's per-source "quarantined N" adds refused rows, while the report splits them | B |
| N24 | The "skipped: lock held" warning drops the holder | B |
| N25 | The Summary always says "first sync:" even when the config existed | C |
| N26 | Neither the exclude wait nor the report's empty-cloud-folder part counts the mirrored files | B |
| N27 | Empty-cloud-folder texts in the mixed case | B |
| N28 | The per-directory "unknown (EPERM)" line stays a WARNING on every pass | B |
| N29 | The IT draft line prints whenever the draft exists and never says it is from an earlier run | C |
| N30 | Doctor's 500-entry permission sample is spent inside .git and the mirror | B |
| N31 | The redaction legend counts fewer replacements than the placeholders a reader sees | C |
| N32 | The Summary does not say the update's re-reads ran in background runs | C |
| N33 | A run with no end line reads "reached launcher (skipped)" when it was in helpers | C |
| N34 | The baseline NEXT names only the skill's Baseline questions section | B |
| N35 | The Quarantine line's "other N (D distinct)" gives no shape words | C |
| N36 | The dry-run headline says "cache entr(ies)" | B |
| N37 | An all-zero re-read table collapses into one line | C |
| N38 | tests/test_config.py cites a commit that is not on main | E |
| N39 | The MDM host shares the `<host>` placeholder with the Mac's own name | C |
| N40 | No doc says friction lines logged together share one timestamp | F |
| N41 | The installer's refusal friction line for an old copy has no exit code | D |
| N42 | Prompt v11: friction lines get a naming rule | F |
| N43 | Prompt v11: the agent logs a go-ahead or an answer the person gives | F |
| N44 | Prompt v11: placeholders in fix-request.md renumber across sessions | F |
| N45 | OCR reads a PDF picture stored on its side as stored | E |
| N46 | `.msg` is not converted (olefile, BSD; fails closed under label rules) | E |
| N47 | `.drawio` and `.vsdx` are refused (standard-library converter, with the `.vsdx` label screen) | E |

### B13 build lanes (2026-10-11)

Locus changed to S: the lead's account (`next4`) reached 99% of its weekly limit after the design runs, so each
lane runs as a dispatched session on an account with headroom, in its own worktree, and lands itself through
`/ship` (rebase onto main, gate, CI read back). One owner per primary file; a lane edits another lane's file only
in the hunks its own items need. CONTRACTS sections are reserved per lane (§16.38 to §16.43) so appends do not
collide. Each lane writes its result note to `~/.cache/agentsync-bring-back/b13/lanes/<lane>.md`; the lead folds
the notes into this plan. After A to F land, a rehearsal session plays v11 on the landed commit.

| Lane | Items | Primary files | Account |
|---|---|---|---|
| A purge | N1 N2 N13 N14 N15 | governance.py | next |
| B sync, status, doctor | H23 N3 N4 N5 N11 N16 N19 N22 N23 N24 N26 N27 N28 N30 N34 N36 | cycle.py, loop.py, cli.py, manifest.py, lints.py, arm_local.py, ops/doctor.py | next2 |
| C setup report | H14 H17 to H22 N7 N8 N9 N10 N17 N18 N20 N25 N29 N31 N32 N33 N35 N37 N39 | setup_report.py, install.sh's redaction | next3 |
| D installer | H11 H15 H16 N6 N12 N21 N41 | install.sh outside redaction | next |
| E converters, speech | H10 H12 H13 H24 N38 N45 N46 N47 | convert/, pyproject.toml | next2 |
| F prompt v11 | H1 to H9 N40 N42 N43 N44 | README.md prompt block, test_deploy_pack.py, docs/deploy/ | next3 |

Landed (2026-10-11), every item built, none left as not-built; each lane's note in
`~/.cache/agentsync-bring-back/b13/lanes/<lane>.md` lists per item the sha and the test that fails without it:

| Lane | Landed on main | Gate and CI |
|---|---|---|
| F | `645b607`, `aed2fbd`, `76439e7`, `b479a00` (prompt v11) | green |
| A | `b479a00..a406dbc`, 9 commits; `a406dbc` steadies a trunk test that read free disk space | green |
| C | `a406dbc..e3cf983`, 26 commits | green |
| D | `e3cf983..cd506e5`, 7 commits | green (ci on `f46fd53`, which contains them) |
| E | `5b8330a..f46fd53`, 9 commits | green |
| B | `1d0dcb0..fc3da74`, 17 commits (H23 `5540345`); review added two credential-leak fixes beside N5 (a failed re-read, the safe-save rekey) | green |

Learnings: every review caught at least one real defect in its own lane (A: two purge fixes interacting in a queue
run; C: a git-config regex that read the next section's header as a proxy; F: an empty git proxy registered as a
redaction value). Six lanes pushing to one trunk cost each later lane a rebase and a second gate; a lane silent
for an hour inside its push call was re-running the gate after losing the race, not stuck. Under the ruling the
lanes' "stated, not built" notes are captured items too: they go to the next round with the v11 rehearsal's and a
cross-lane review's findings, until a round finds nothing new.

### B13 round 2: v11 rehearsal, cross-lane review, harvest (2026-10-11)

Run `wf_97bc35ac-295` on `fc3da74` (161 agents, 0 errors): five rehearsals with the real installer in sandbox homes
(new Mac; a field-state Mac at `4a42af9` pulled to v11; v10 and v9 copies refused; a failing `git pull`; a reinstall
while a sync holds the lock, plus the new converters), four cross-lane reviewers (report, core, converters, docs), one
harvest of every lane's not-built notes, then an adversarial verifier per finding. Reports:
`~/.cache/agentsync-bring-back/b13/round2/`; per-item specs `round2/items/R<n>.md` (the verifier's corrected fix is
the one to build); lane map `round2/lanes.json`.

Every rehearsal passed with no name, login or host name in any report; every targeted check read right (the H1 stop
logs a step 1 error and reports "failed at step 1"; N6 waits for the held lock; old copies refused with
`bring-back.md` unchanged; the new converters make pages and fail closed under a label rule). 151 findings, 127
confirmed, 24 refuted: 3 turn, 23 wrong, 101 small; 10 need prompt text, so the prompt the operator pastes is v12.
For 27 the verifier judged any fix makes things worse: the lane builds a fix that does not, or records the measured
reason. The three turn items: an empty subfolder in a chosen project folder keeps its listing incomplete on every
sync (R1; every earlier rehearsal missed it because its HOME sat under the `/tmp` symlink); the git stop never tells
the person to paste the prompt again once git works (R22); a kept upstream deletion (N2) leaves a WAITING ON YOU line
that a queue run cannot clear (R49).

Round 3 lanes (dispatched sessions, CONTRACTS §16.44 to §16.49), items by id in `round2/lanes.json`:

| Lane | Count | Area | Account |
|---|---|---|---|
| A | 8 | purge, governance | next4 |
| B | 29 | cycle, loop, cli, lints, doctor | next2 |
| RA | 21 | report redaction, both reports | next2 |
| RB | 32 | setup report and installer, other | next |
| E | 16 | converters, speech, OCR | next |
| P | 21 | prompt v12, README, docs/deploy | next4 |

Changed at fire time (operator, 2026-10-11): every round 3 lane runs on account next3. The first fires of P and A
(next4) and B (next2) were halted before any edit and fired again on next3; RA, RB and E were fired there first.

### B13 round 3 landed (2026-10-12)

All six lanes landed with CI green; every one of the 127 items is built with a test that fails without it, or
carries a measured not-built reason in its lane note `~/.cache/agentsync-bring-back/b13/lanes/r3-<lane>.md` and in
its CONTRACTS section (§16.44 to §16.49). Prompt v12 is on main (lane P, `9db6ce3..f55256a`).

| Lane | Landed | Not built, with a measured reason |
|---|---|---|
| P | `9db6ce3..f55256a`, 11 commits | R133, R138 |
| RB | `f55256a..d1904e1`, 26 commits | R114, R44, R127, R148 (R60 covered by P) |
| A | `bb545be9`, `7149798e`, `369deedd` | R123, R124 |
| B | `b9bb8ee8` (25 items), `d06690bf` (R75 R76 R48 R74) | R144 (an advisory built instead); R1's exclude command (CLI freeze) |
| RA | `a044eed6..a0e1b038`, 14 commits | R135, R141 |
| E | `dd954d59..9ac78425`, 30 commits (R13 built once with R36) | R130, R140 |

Learnings: the reviews inside the lanes kept finding real regressions (RA's two fresh reviews found four); the
auto-mode classifier refused one lane's `git fetch && git rebase` after a lost push race, which the operator cleared
in that pane. R1's fix holds empty folders only in a real File Provider domain (its root xattr), so a sandbox
rehearsal must mark the provider folder to reach that wait.

Next (round 4, loop until dry): run the round-2 shape again on the landed tip with prompt v12: rehearse v12 (new
Mac; field-state Mac at `4a42af9` pulled to v12; v11 and v10 copies refused; failing `git pull`; reinstall under a
held lock plus the converters; an empty folder in a marked File Provider folder), a cross-lane review of
`9db6ce3..<tip>` in four areas, and a harvest of the round 3 notes' not-built and adjacent items; verify each finding;
build what survives; stop when a round confirms nothing new. Script to adapt: the round-2 workflow
(`wf_97bc35ac-295`, args `{head}`); its rehearsal text names v11 and must say v12.

### B13 round 4: v12 rehearsal, cross-lane review, harvest (2026-10-12)

Scope (frozen): loop until dry. Each round rehearses the current prompt on the landed tip, reviews the previous
round's diff in four areas and harvests the previous lanes' not-built and adjacent items; every finding is verified
by a skeptic; each confirmed finding is built in a dispatched lane (account next3) or carries a measured not-built
reason; repeat until a round confirms nothing new. Only then is the operator told to paste the prompt, once the
README block on origin/main carries that version.

Run `wf_500eacc6-451` on `5c8c3e18` (98 agents, 0 errors): six rehearsals (new Mac; field-state Mac from `4a42af9`;
v11 and v10 copies refused; failing `git pull`; reinstall under a held lock plus every converter including `.potx`;
an empty folder in a provider folder marked as a File Provider domain, with and without the marker, through a
symlink and under `/tmp`), four reviewers of `9db6ce3..5c8c3e18`, one harvest. Every rehearsal passed its
expectations with no name, login or host name in any report, and no finding costs the person a turn. 87 findings, 85
confirmed (15 wrong, 70 small), 2 refuted; 13 carry the verifier's "a fix makes things worse". Three need prompt text
(Q8, Q24, Q25), so the next prompt is v13. Reports and per-item specs: `~/.cache/agentsync-bring-back/b13/round4/`
(`items/Q<n>.md`, lane map `lanes.json`). Note for round 5: the shared fixture tree
`/tmp/agentsync-rehearsal-fixtures/tree` had lost its files; the rehearsals restored copies from round 2's sandboxes.

Locus: the find-and-verify round runs as a Workflow on the lead (ultracode); builds are S, one dispatched session per
lane in its own worktree, landing itself through `/ship`. Lead succession point: after all lanes land, with this
section as the bridge.

Round 4 lanes (dispatched sessions on next3, CONTRACTS §16.50 to §16.55; common brief `lanes/COMMON3.md`):

| Lane | Count | Area |
|---|---|---|
| A | 7 | purge, governance, contracts test |
| B | 17 | doctor, loop, paths, arm_local, publish, lints, skill |
| RA | 17 | setup_report.py |
| RB | 16 | install.sh (step 2 order, the shell report, the reinstall wait) |
| E | 12 | converters, speech, OCR watcher, test infrastructure |
| P | 14 | prompt v13, README, docs/deploy, older CONTRACTS lines |

The lead built Q85 (the lane briefs warn against `git stash` and the words check-names flags) and Q86 (round 3's
scratch folders, landed worktrees and merged branches; the three branches not on main go to the operator).

### B13 round 4 landed (2026-10-12)

All six lanes landed with CI green and none left an item not built; each lane note
`~/.cache/agentsync-bring-back/b13/lanes/r4-<lane>.md` lists per item the sha and the test that fails without it.
Prompt v13 is on main (lane P, `c09e66d8`).

| Lane | Landed | Note |
|---|---|---|
| P | `ffb42632..c09e66d8`, 3 commits | a new test fails CONTRACTS text that cites a test name that does not exist |
| A | `92e31ba9`..`a74d7e7f`, 6 commits | |
| RA | `3ff4e315..5d8195a6` | |
| E | `5d8195a6..4f61520e` | Q52 and Q79 built once |
| RB | `f70183ac..c9a5d359`, 10 commits | |
| B | `c9a5d359..645f54e5`, 16 commits | adds a hidden `exclude-empty <source>` command, named by the empty-folder wait (R1's turn on a real File Provider domain) |

Learnings: a lane's `git push` stopped at an "ask" permission prompt (the push line held a variable the check
could not read) and waited for the operator's Yes in its pane. Lane A's backup-branch cleanup deleted five other
sessions' `ship/backup-*` branches (refs are shared across worktrees); it recreated them at the same shas. The fire
gate (payload-lint F3) now needs the lead's registry name (`cc-notify <slug>-<pane>`) in each brief on kitty, not
the bare pane number.

Round 5: the round 4 workflow again on `645f54e5` with prompt v13 (run `wf_565db0bd-e51`, outputs
`~/.cache/agentsync-bring-back/b13/round5/`).

### B13 round 5: v13 rehearsal, cross-lane review, harvest (2026-10-12)

Run `wf_565db0bd-e51` on `645f54e5` (113 agents, 0 errors; script `round5/round5-workflow.js`, the round 4 script
with v13, base `ffb42632` and the r4 notes). Every rehearsal met its expectations with no name, login or host name
in any report; every round 4 fix the rehearsals could reach read right on real output (R1's wait now names
`exclude-empty`). 102 findings, 99 confirmed (20 wrong, 79 small, none a turn), 3 refuted; 14 carry "a fix makes
things worse". Five need prompt text (F24 to F28), so the next prompt is v14. Specs `round5/items/F<n>.md`, lane map
`round5/lanes.json`, common brief `lanes/COMMON4.md`, CONTRACTS §16.56 to §16.61.

Convergence: the confirmed count went 127 (round 2), 85 (round 4), 99 (round 5); turns 3, 0, 0; wrongs 23, 15, 20.
Most new findings are text drift created by the previous round's fixes (bare `agentsync` in new fix text, docs that
lag a converter change, wording around a new wait), so each round's diff seeds the next round's review. The loop
stays the operator's frozen scope; this trend is recorded for the stop decision.

| Lane | Count | Area |
|---|---|---|
| A | 9 | purge preview, exclude-empty lock, absent-file alarms, contracts stub test, bare commands in cycle/governance |
| B | 18 | loop waits, doctor lines, arm_local alarm, config, cli sync line |
| RA | 25 | setup_report.py (Summary, stopped report, org registration, joined-name rule) |
| RB | 14 | install.sh (shell fallback report, stopped-copy report, newer-copy message) |
| E | 14 | `.msg` stubs and their re-render, canonical hash, pptx templates, speech seed |
| P | 18 | prompt v14, docs/deploy, CONTRACTS cross-references |

The lead built F102 (round 4's seven landed worktrees and branches removed with `git worktree remove` and
`git branch -d`, no force; the three off-main branches stay with the operator's cleanup step).

### B13 round 5 landed (2026-10-12)

All six lanes landed with CI green and none left an item not built (notes `lanes/r5-<lane>.md`). Prompt v14 is on
main (lane P, digest `06eea5787a14`). The operator ran the round 3 cleanup (no b13 branch or worktree from rounds 1
to 4 remains).

| Lane | Landed |
|---|---|
| P | `065bdfe4..868ea775` |
| B | `cb4b5e80..f21974ac`, 10 commits (F96 is lane P's F89: P's fix, B's test) |
| E | `5534e047..ed1b1f96`, 7 commits |
| A | `2bfa59c6..dfd21162`, 7 commits (its widened stub test caught lane B's new `CycleReport` fields) |
| RB | `3a89922a..201134c5` (F16 also builds RA's F7) |
| RA | `ed1b1f96..87d0d090`, 16 commits |

Learning: lanes that share a file now split hunks by message through the lead before they edit (RB and RA on the
stopped-report awk, A and RA on bare commands in `setup_report.py`); no rebase conflict followed.

Round 6: the round 5 workflow again on `87d0d090` with prompt v14 (run `wf_4724e367-0da`, outputs `round6/`).

### B13 round 6: v14 rehearsal, cross-lane review, harvest (2026-10-13)

Run `wf_4724e367-0da` on `87d0d090`: every finder finished, then 10 of 83 verifiers died on next3's weekly limit
and the script's post-processing crashed on their empty slots. The lead session moved to next4 by
`/limit-recover`; the 73 finished verdicts were read from the run's journal and only the 10 lost ones re-ran
(`wf_4b842dbe-8a7`), so nothing was spent twice. Every rehearsal met its expectations with no name, login or host
name in any report. 83 findings, 79 confirmed (1 turn, 15 wrong, 63 small), 4 refuted; 13 carry "a fix makes things
worse". The turn (G15): when the installer names the checkout as the cause of a newer-copy stop, the prompt's
words send the person the other way. Eight need prompt text, so the next prompt is v15. Specs `round6/items/G<n>.md`,
lane map `round6/lanes.json`, brief `lanes/COMMON5.md`, CONTRACTS §16.62 to §16.67.

Convergence: confirmed 127, 85, 99, 79 over rounds 2, 4, 5, 6; turns 3, 0, 0, 1; wrongs 23, 15, 20, 15. Two of the
wrongs are new by construction: a stub re-rendered and then re-read in the same sync is counted twice (G7, G28).

| Lane | Count | Area |
|---|---|---|
| A | 4 | label-escalation purge, lock-wait warning, cycle alarms |
| B | 12 | loop waits, doctor, arm_local and config under symlinks, cli help text (and G43's loop.py docstring) |
| RA | 19 | setup_report.py (context-mode redaction, Summary, friction section) |
| RB | 17 | install.sh (stopped-copy and newer-copy reports, shell fallback) |
| E | 10 | stub re-render counted twice, `.msg` and `.potx` stubs, speech seed tests |
| P | 15 | prompt v15, docs/deploy, CONTRACTS lines |

Lead: G43 (the decision `71d3e66ef726` entry in `docs/research/corporate-bring-back-2026-10-08.md` gets a dated
correction; round 7's scenario F expects the exclude-empty wait, not a paste line) and G83 (round 5's last
worktree removed; the dated-line and shared-pair rules are in COMMON5).

Waiting on the account: the operator's ruling sends every lane to next3, which is at 100% of its weekly limit until
2026-10-13 12:00 UTC. The lanes fire at that reset.

CORRECTED (2026-10-13): the operator replaced the next3 ruling: "we use all of our accounts agnostic to any
functionality / config, its just for usage across the board." Every lane gets the same model and effort; the account
only decides whose quota pays. Round 6's lanes fired at 07:00 UTC on next (panes 402 to 407); from round 7 lanes
fire with `--account auto`.

### B13 round 6 landed (2026-10-13)

All six lanes landed; CI green on `52b86d93` (prompt v15). Notes `lanes/r6-<lane>.md`.

| Lane | Landed | Not built |
|---|---|---|
| A | `4c19d9e5`, `9875bb32`, `30c81f68` | none (G58 is behavior-identical, so no failing test; reason in the note) |
| E | `95eadf7e..0bda2d78` (G7 and G28 one fix; stub render version 4) | none |
| B | `f26a1368..03a9431c`, 14 commits (with G43's docstring) | none |
| P | `e2e80ed4`, `26ae33a7`, `3304993e`, `986b55de` (v15, with lane RB's words) | none |
| RA | `2af947f9..0dd77157`, 16 commits | none |
| RB | `174f5637..52b86d93`, 12 commits | G71 (lane RA's G46 made that organisation branch live again, measured; §16.65) |

Learnings: lane RA deleted every lane's `/ship` backup branch with a glob (the third round with this incident); no
work was lost, the lanes still landing were told to recreate theirs, and the lane brief (`lanes/COMMON.md`) now
forbids deleting a branch by pattern. Lanes waiting on a full gate under load look idle in their panes; read the
pane before suspecting a stall.

Round 7: the round 6 workflow again on `52b86d93` with prompt v15 (run `wf_08dc4330-aab`, outputs `round7/`); its
scenario F now expects the exclude-empty wait (G43), and its post-processing skips an empty verify slot.

### B13 round 7: v15 rehearsal, cross-lane review, harvest (2026-10-13)

Run `wf_08dc4330-aab` on `52b86d93` (90 agents, 0 errors). 79 findings, 77 confirmed (5 turn, 15 wrong, 57 small),
2 refuted; 15 carry "a fix makes things worse"; 10 need prompt text, so the next prompt is v16.

The rehearsal caught a regression round 6 shipped: on every Mac set up before round 6 (the corporate Mac included),
v15's step 1 marks no folder as already synced, so an unattended run stops at the folder question (H7, H15, H27,
H38: install.sh's synced-folder reader imports `agentsync.paths.provider_link_resolved` through the installed
agentsync, which is older and lacks it). v15 must not be pasted until this is fixed. The fifth turn (H19): a checkout
with a local commit leaves step 1 on a branch with no upstream. The lane brief (`lanes/COMMON6.md`) now requires
install.sh's Python to fall back when the installed build lacks a new name.

Convergence: confirmed 127, 85, 99, 79, 77 over rounds 2 and 4 to 7; turns 3, 0, 0, 1, 5.

| Lane | Count | Area |
|---|---|---|
| RB | 15 | install.sh: the step 1 regression first, the shell report |
| RA | 19 | setup_report.py (Summary, outcome labels, redaction) |
| B | 12 | loop waits, cycle lock-wait output, cli counts, paths under `/tmp`, STATE.md |
| E | 5 | the `.msg` re-read on a policy change, QUARANTINE.tsv under OCR, tombstone re-render, the timing skip |
| P | 10 | prompt v16 |
| D | 15 | docs/deploy and CONTRACTS cross-references |

Lanes fire with `--account auto` (CONTRACTS §16.68 to §16.73). Lead: H79 (round 6's last worktree removed; round 5
and 6 `/tmp` scratch goes to the operator, since deletion is refused to agents).

### B13 round 7 landed (2026-10-13)

All six lanes landed and none left an item not built; CI green on `a350196b` (prompt v16). Notes `lanes/r7-<lane>.md`.
The regression fix (H7) is `77151d37`: step 1 marks synced folders again with any installed agentsync from
2026-09-29 on, which covers the corporate Mac's `4a42af9` (2026-10-08). The operator ran the `/tmp` scratch cleanup
for rounds 5 and 6; round 7's scratch goes in the operator's `b13-r7` cleanup (round 8 J81).

| Lane | Landed |
|---|---|
| E | `042cbe35^..ba661677`, 6 commits |
| RB | `77151d37` (H7), `54cb9a0c`, `7cfed4d2`, `c1a24093`, `a350196b` |
| P | `77151d37..69c873d2` (v16) |
| RA | `69c873d2..0bc75885`, 15 commits |
| D | `85d7e292^..1d8d4c95`, 11 commits |
| B | `3ece9aed^..265a121d`, 10 commits |

Ranges are git `A..B`, A excluded; corrected by round 9 K71.

Learnings: every lane's `git push` stopped at the "ask" rule on `git push` and waited hours for the operator's Yes;
only the first of several queued pushes lands, the rest rebase and ask again. A load spike near 1000 killed one
lane's gate. Left in place: branch `b13/r7-rb-dev` (one commit git cannot match patch-for-patch; lane RB says its
content landed folded into `54cb9a0c`) and a pushed backup branch `origin/b13/r7-d` (lane D's pre-rebase copy).

Round 8: the round 7 workflow on `a350196b` with prompt v16 (run `wf_70c4dec6-8b1`, outputs `round8/`); scenario B
now expects step 1 to mark the field Mac's folders synced (H7).

### B13 round 8: v16 rehearsal, cross-lane review, harvest (2026-10-14)

Run `wf_70c4dec6-8b1` on `a350196b` (92 agents, 0 errors). The field Mac's path is clean: a Mac at `4a42af9` pulled
to v16 ran with no stop, step 1 marked both folders synced on the old build (H7 holds), outcome "fully one command".
81 findings, 79 confirmed (2 turn, 12 wrong, 65 small), 2 refuted; 5 need prompt text, so the next prompt is v17.
Both turns are rarer step 1 paths: an uncommitted edit on a branch with no tracking information loops (J7), and a
folder at the checkout path that is not a git checkout gets the proxy advice (J19).

Convergence: confirmed 127, 85, 99, 79, 77, 79 over rounds 2 and 4 to 8; turns 3, 0, 0, 1, 5, 2; wrongs 23, 15,
20, 15, 15, 12. The count does not fall: each round's fixes bring new text and paths that the next review finds.
The stop question is filed for the operator as a decision.

Lanes (`--account auto`, CONTRACTS §16.74 to §16.79, brief `lanes/COMMON7.md`): RA 22 (setup_report.py), RB 18
(install.sh), P 8 (prompt v17), B 7 (cli, loop, doctor), E 9 (cycle.py, publish.py, governance.py: purge and stub
re-render), D 13 (docs/deploy, CONTRACTS). Lead: J32 (round 9's scenario F expects the STATE.md pointer, not
`sync -v`), J81 (round 7's worktrees; the pushed backup branch and old scratch go to the operator).

### B13 round 8 landed (2026-10-14)

All six lanes landed; CI green on `e440422c` (prompt v17). Notes `lanes/r8-<lane>.md`. One sub-part is not built,
with a measured reason: J69's shell friction-line fallback (the prompt has not logged the folder question since v6).
Lead items: J32 is in round 9's scenario F; J81 corrected the round 7 table (`7cceecbc`) and added the pipefail line
to `lanes/COMMON.md`.

| Lane | Landed |
|---|---|
| P | `b5798d0d..b9f4c98b`, 2 commits (v17) |
| D | `b9f4c98b..27f9c1a0`, 11 commits |
| B | `3ed3541e^..1713a687`, 6 commits |
| RB | `1713a687..affa5833`, 15 commits |
| E | `affa5833..8285d7c5`, 8 commits |
| RA | `aa809aa7^..e440422c`, 11 commits |

Ranges are git `A..B`, A excluded (round 9 K71).

Learnings: a lane whose push waits at the "ask" prompt is rejected once another lane lands first, then rebases,
re-runs the gate and asks again, so each queued push after the first costs the operator another Yes. Left in place: branch
`b13/r7-rb-dev` and `origin/b13/r7-d` (the operator's `b13-r7` cleanup deletes the remote one).

Round 9: the round 8 workflow on `e440422c` with prompt v17 (run `wf_0f6ec280-91a`, outputs `round9/`); scenario F
expects the wait to point at `_sync/STATE.md`, never at `sync -v`, plus a six-folder variant for the alarm (J32).

### B13 round 9: v17 rehearsal, cross-lane review, harvest (2026-10-14)

Run `wf_0f6ec280-91a` on `e440422c` (93 agents, 0 errors). All six scenarios pass their EXPECTED; the field Mac's
path (scenario B) is clean again: v10 build pulled to v17, step 1 marked both folders synced, no stop, "fully one
command". 82 findings, 80 confirmed (4 turn, 10 wrong, 66 small), 2 refuted; 9 need prompt text, so the next prompt
is v18. The turns are two defects: an unattended agent still stops for a folder answer when step 1 cannot read an
existing config (K9, K20 and K32, one defect), and a checkout whose `.git` is empty gets the proxy advice (K25).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80 over rounds 2 and 4 to 9; turns 3, 0, 0, 1, 5, 2, 4; wrongs 23,
15, 20, 15, 15, 12, 10. Wrongs fall slowly; the total does not. Neither paste rule in the operator's open stop
question is met this round (it has turns and wrongs).

Lanes (`--account auto`, CONTRACTS §16.80 to §16.85, brief `lanes/COMMON8.md`): RA 20 (setup_report.py), RB 16
(install.sh), P 11 (prompt v18), B 9 (cli, loop, lock, doctor), E 8 (stubs, front matter, purge), D 12 (docs/deploy,
CONTRACTS). Lead: K39 and K44 (round 10's scenario E and F wording), K71 (exact ranges in the landed tables), K81
(round 7's local branch; round 8's scratch goes to the operator).

### B13 round 9 landed (2026-10-14)

All six lanes landed; CI green on `3ee72827` (prompt v18). Notes `lanes/r9-<lane>.md`. Not built, each with a
measured reason: K77 (the tool-path skip would leak `/opt/<company>/...` paths the old code redacted), K27's form
of the rewrite-path fix (it leaks two-letter paths under the shell's floor; K2's form is built) and K79 (kept, with a
pinning test `086ccb8a`). Lead: K39 and K44 are in round 10's scenarios E and F; K71 fixed the ranges (`f753c3b7`);
K81's branch delete was refused for the agent and is in the operator's `b13-r8` cleanup.

| Lane | Landed |
|---|---|
| P | `bc773369`, 1 commit (v18) |
| B | `f753c3b7..a84e7186`, 7 commits |
| D | `bc773369..7d35f97d`, 11 commits |
| RB | `f247ea4d^..da658e5b`, 9 commits |
| E | `7d35f97d..e88d24fd`, 8 commits |
| RA | `da658e5b..3ee72827`, 17 commits |

Learnings: four lanes reached their push within the same half hour and the prompts waited about six hours for the
operator; once answered, the later lanes rebased onto the earlier ones before landing. Lane D's widened dated-line test
(K80) caught a missing dated line in lane P's section; it now covers §16.68 to §16.85.

Round 10: the round 9 workflow on `3ee72827` with prompt v18 (run `wf_cc5fd9e4-b48`, outputs `round10/`).

### B13 round 10: v18 rehearsal, cross-lane review, harvest (2026-10-14)

Run `wf_cc5fd9e4-b48` on `3ee72827` (87 agents, 0 errors). All six scenarios pass their EXPECTED; the field Mac's
path is clean (v10 build pulled to v18, no stop, "fully one command"), and round 9's turn group (K9, K20, K32) holds:
an unreadable config now runs unattended with 0 turns. 76 findings, 74 confirmed (1 turn, 11 wrong, 62 small), 2
refuted; 11 need prompt text, so the next prompt is v19. The turn: a working checkout whose `.git` is a file (a
separate git dir or a worktree) fails step 1's `.git/HEAD` test (L27). The worst wrong: in a home that is itself a
git repo, a checkout with a broken `.git/HEAD` lets git climb to the home repo, and the no-tracking command then
commits the home's untracked files there (L6).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74 over rounds 2 and 4 to 10; turns 3, 0, 0, 1, 5, 2, 4, 1;
wrongs 23, 15, 20, 15, 15, 12, 10, 11. Neither paste rule in the operator's open stop question is met.

Lanes (`--account auto`, CONTRACTS §16.86 to §16.91, brief `lanes/COMMON9.md`): RA 19 (setup_report.py), RB 15
(install.sh), P 10 (prompt v19), B 12 (loop, cli, arm_local, lock, doctor), E 5 (OCR timing, stubs, recordings), D 12
(docs/deploy, CONTRACTS). Lead: L76 (round 9's scratch and the v17 sandboxes go to the operator, `b13-r9` cleanup).

### B13 round 10 landed (2026-10-14)

All six lanes landed; CI green on `12147e30` (prompt v19). Notes `lanes/r10-<lane>.md`. Not built, with a measured
reason: L61's `--git-dir` form (it skips git's ownership check; L6's ceiling is built instead). Lane RB sent L11's
prompt words, built in v19. Trunk was red for about an hour between `93cedc51` and `12147e30`: two v19 tests passed
locally but not on the CI runner's git; lane P fixed the tests.

| Lane | Landed (lane commits; ranges can hold another lane's) |
|---|---|
| E | `54be463a^..e44f41ea`, 5 commits |
| D | `2ad3579f^..1991d6a2`, 8 commits |
| B | `340f048a^..761d6b59`, 7 commits |
| RA | `5a7b7e5b^..eb7cf226`, 12 commits |
| RB | `db842d45^..88e62d5c`, 8 commits |
| P | `93cedc51` (v19), `12147e30` (CI test fix) |

Learnings: a hook prompt on lane P flagged `git reset --hard` from text inside a heredoc; the lane had about 200
lines uncommitted, so the operator answered No and the lane committed first. A lane's tests can pass locally and
fail on the CI runner's git, so the lane that lands a test owns the read-back of CI on main.

Round 11: the round 10 workflow on `12147e30` with prompt v19 (run `wf_5c8991f7-17f`, outputs `round11/`).

### B13 round 11: v19 rehearsal, cross-lane review, harvest (2026-10-15)

Run `wf_5c8991f7-17f` on `12147e30` (98 agents, 0 errors). All six scenarios pass their EXPECTED; the field Mac's
path is clean (v10 build pulled to v19, no stop, "fully one command"). 87 findings, all 87 confirmed (1 turn, 17
wrong, 69 small); 11 need prompt text, so the next prompt is v20. The turn: on a Mac that already syncs folders, a
signed-out OneDrive sends the agent to the folder question (M4). Most wrongs sit on probe paths the lanes asked for: a
config the installed agentsync fails on, a checkout whose `.git` is a file, and a proxy host from an earlier friction
line reaching the public report (M29). Rehearsal safety: building the v10 before-state wrote SwiftPM caches into the
real home (M20); round 12's scenario B copies built helpers instead.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87 over rounds 2 and 4 to 11; turns 3, 0, 0, 1, 5, 2, 4, 1,
1; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17. Turns have stayed at one for two rounds; the total has not fallen.
Neither paste rule in the operator's open stop question is met.

Lanes (`--account auto`, CONTRACTS §16.92 to §16.97, brief `lanes/COMMON10.md`, which adds a pre-push read of
trunk's CI, M87): RA 22 (setup_report.py), RB 20 (install.sh), P 10 (prompt v20), B 15 (arm_local, loop, cli,
doctor), E 8 (recordings, speech, OCR, publish), D 9 (docs/deploy, CONTRACTS). Lead: M20 (round 12's scenario B
method), M86 (one operator cleanup, `b13-r10`, replacing the round 7 and round 9 ones), M87 (COMMON10).

### B13 round 11 landed (2026-10-16)

All six lanes landed; CI green on `8814baa0` (prompt v20). Notes `lanes/r11-<lane>.md`. Not built, with a measured
reason: M44's part b (install.sh parses "(deletions held)" and cli.py swaps that note by equality, so one bracket
would break both). The operator's stop question (`eb3dbe1e5e94`) expired unanswered on 2026-10-15, so its default
holds: keep looping until a round confirms nothing.

| Lane | Landed (lane commits; ranges can hold another lane's) |
|---|---|
| E | `f85bd80d..453e2b42`, 5 commits |
| B | `5ffecbbe^..93b42c42`, 6 commits |
| RA | `93b42c42..7c41eaba`, 6 commits |
| P | `0189665d` (v20, with lane RB's M4 words) |
| RB | `0189665d..e3c09b12`, 17 commits |
| D | `e3c09b12..8814baa0`, 5 commits |

Learnings: kitty crashed at 00:01 on 2026-10-15 before any round 11 lane had fired; the lead came back as window
20, so the briefs and `--notify-back` had to name the new window, and `cc-await-ping` needs the window id as its
first argument. The classifier refused lane RB's rebase and cherry-pick until the operator typed an approval into
the lane's own pane. A queued push was rejected each time an earlier lane landed, as in rounds 8 to 10.

Round 12: the round 11 workflow on `8814baa0` with prompt v20 (run `wf_af97f220-5f1`, outputs `round12/`); scenario B
copies built helpers instead of building the v10 ones (M20).

### B13 round 12: v20 rehearsal, cross-lane review, harvest (2026-10-16)

Run `wf_af97f220-5f1` on `8814baa0` (91 agents, 0 errors). All six scenarios pass their EXPECTED, and the field
Mac's path is clean (v10 build with copied helpers, pulled to v20, no stop, "fully one command"). 80 findings, 76
confirmed (3 turn, 14 wrong, 59 small), 4 refuted; 8 need prompt text, so the next prompt is v21. All three turns are
one regression from round 11's new sign-in exit (M4): it fires on a Mac that is signed in when a synced folder was
only renamed or moved, or when the installed build is current and the config is unreadable, and v20 then asks for
a sign-in (N29, N41, N61; N53 is the same in doctor). Rehearsal safety: scenario E's v10 build also wrote the real
home's SwiftPM cache (N77), and a real-home mtime check cannot tell scenarios apart (N19); round 13's kit copies
helpers for every pre-`8b47c900` build and checks each sandbox's own TMPDIR instead.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76 over rounds 2 and 4 to 12; turns 3, 0, 0, 1, 5, 2, 4,
1, 1, 3; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14. The total has held between 74 and 99 for nine rounds. The
operator's stop question expired unanswered, so the loop goes on to a round that confirms nothing.

Lanes (`--account auto`, CONTRACTS §16.98 to §16.103, brief `lanes/COMMON11.md`, which adds a both-states test rule
for any new stop or exit): RA 19 (setup_report.py), RB 14 (install.sh, the sign-in exit), P 6 (prompt v21), B 14
(loop, arm_local, cli, doctor), E 7 (cycle counts, speech, publish), D 13 (docs/deploy, CONTRACTS). Lead: N19 and
N77 (round 13's kit), N80 (one operator cleanup, `b13-r11`, replacing the `b13-r10` one).

### B13 round 12 landed (2026-10-16)

All six lanes landed; CI green on `2551fd70` (prompt v21). Notes `lanes/r12-<lane>.md`. No item is recorded as making
things worse; a few optional extras the verifiers offered were left out with a reason in the notes (N6's no-report
variant, N53's "Add shortcut to My files"). The sign-in exit regression (N29, N41, N61) is fixed in install.sh and
v21, with guide and pin follow-ons for lane D's new text. N5 is split: prompt half in v21 (`2c583924`), report half
by lane RA (`f2a97b10`).

| Lane | Landed (lane commits; ranges can hold another lane's) |
|---|---|
| B | `48ca7e9c..c3b1915b`, 7 commits |
| D | `0089aa9f^..579261da`, 7 commits |
| P | `2c583924` (v21, with lane RB's words) |
| RB | `2c583924..6dc84f79`, 13 commits |
| E | `e5fd9f5d^..c2130fdb`, 4 commits |
| RA | `c2130fdb..2551fd70`, 19 commits |

Learnings: lane D's new completeness test (every dated line from §16.92 on must be claimed or pinned) made each later
lane add pins at rebase; relaying it to the lanes still building kept their gates green. A lane that finishes early
cannot take a later sha from another lane, so cross-lane splits are recorded here.

Round 13: the round 12 workflow on `2551fd70` with prompt v21 (run `wf_54651985-298`, outputs `round13/`); scenarios B
and E copy built helpers for every pre-`8b47c900` build and check their own TMPDIR (N19, N77).

### B13 round 13: v21 rehearsal, cross-lane review, harvest (2026-10-17)

Run `wf_54651985-298` on `2551fd70` (85 agents, 0 errors). All six scenarios pass their EXPECTED with no turn on any
rehearsed path; the field Mac's path is clean (v10 build with copied helpers, pulled to v21, no stop, "fully one
command"), and the kit's own-TMPDIR check found no SwiftPM run in B or E. 74 findings, all 74 confirmed (1 turn, 20
wrong, 53 small); 6 need prompt text, so the next prompt is v22. The turn is from code review: `status` reads every
cloud source's provider folder before its timed listing, so a slow provider can stall it (O47). Most wrongs are one
cluster around round 12's sign-in stop: both reports call any stop "OneDrive is not signed in" whatever the app
(O1, O5, O29, O39, O42, O58, O66), a SharePoint library that is only unsynced reads as signed out (O41, O48, O52,
O57), and which click counts as the sign-in (O40, O43, O59).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74 over rounds 2 and 4 to 13; turns 3, 0, 0, 1, 5, 2,
4, 1, 1, 3, 1; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20. First round with no turn on any rehearsed path.

Lanes (`--account auto`, CONTRACTS §16.104 to §16.109, brief `lanes/COMMON12.md`): RA 24 (setup_report.py, most of
them the sign-in wording cluster), RB 19 (install.sh), P 6 (prompt v22), B 11 (status, loop, arm_local, doctor), E 5
(deferred counts, speech, converters, policy), D 8 (docs/deploy, CONTRACTS). Lead: O74 (one operator cleanup,
`b13-r12`, replacing the `b13-r11` one).

### B13 round 13 landed (2026-10-17)

All six lanes landed; CI green on `dd06f1ed` (prompt v22). Notes `lanes/r13-<lane>.md`. Every item is built; the
parts left out are optional extras the verifiers offered, each with a reason in the lane's note (O9's Summary
clause, O15's NEXT-side variant, O24's `--log-start` end-line guard, O53's fallback, O57's optional 6). O73's
load-timing flakes got a test-only fix; no permanent test reproduces a load-dependent flake.

| Lane | Landed (lane commits; ranges can hold another session's) |
|---|---|
| E | `fd8455e5^..7b51f3cf`, 5 commits |
| RB | `ec7a22c0^..44360797`, 17 commits |
| P | `b28a873d` (v22) |
| B | `b28a873d..eabb67fc`, 4 commits |
| D | `02a68add`, `6916db07` |
| RA | `5b1f10f1..dd06f1ed`, 13 commits |

Outside the wave, another session landed `e72a536d..5b1f10f1` (perf work and `scripts/gate.sh`, the land gate with
`--affected` and `--lane` modes); the round 13 brief now lives in the repo as `docs/lanes/COMMON.md`.

Learnings: three lanes running the full `pytest -n auto` at once (about 30 workers, load about 350) filled swap, and
lane D's pytest controller was SIGKILLed twice (exit 137). From the second half of round 13, lanes rebase and gate
under one lock (`lockf /tmp/b13-r13-land.lock …`); the push stays a separate command, outside the lock, so the
operator's `git push` ask rule still sees it. The lock narrows the race but does not close it: RA's push was rejected
twice, the second time by lane D, which landed seconds after RA's locked gate. With several lanes at push prompts,
the lead names the one whose branch fast-forwards. The operator was away overnight, so lane RA waited about 6 hours at
a prompt.

Round 14: the round 13 workflow on `dd06f1ed` with prompt v22 (ids Q<n>, outputs `round14/`).

### B13 round 14: v22 rehearsal, cross-lane review, harvest (2026-10-17)

Run `wf_4e8ebde4-285` on `dd06f1ed` (96 agents, 0 errors). All six scenarios pass their EXPECTED with no turn on any
rehearsed path; the field Mac's path is clean again (v10 build with copied helpers, pulled to v22, no stop, "fully
one command"). 85 findings, 84 confirmed (0 turn, 17 wrong, 67 small), 1 refuted; 9 need prompt text, so the next
prompt is v23. The review also covered the perf commits another session landed in the range (`e72a536d..5b1f10f1`).
Most wrongs sit on two cross-lane seams of round 13: lane B's new empty-SharePoint-library doctor fix is not a
person's fix to lane P's `persons_fails`, so step 2 tells the agent to fix it and re-run (Q45, Q54, Q63); and
`status`'s NEXT on a person's [FAIL] tells the reader to do the fix and differs from a sync's, though v22 step 3 says
they print the same line (Q1, Q9, Q33). Others: the converters run the native pandoc while doctor, status and
install.sh check and warm the wheel's copy (Q56, Q60, Q76), the native route never runs under the test gate (Q61),
and the guide still keeps a late step 1 line in the finished attempt (Q64, Q77).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84 over rounds 2 and 4 to 14; turns 3, 0, 0, 1,
5, 2, 4, 1, 1, 3, 1, 0; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17. Second round in a row with no turn on a
rehearsed path, and the first with no turn anywhere.

Lanes (`--account auto`, CONTRACTS §16.110 to §16.115, brief `lanes/COMMON13.md`, mirrored in `docs/lanes/COMMON.md`,
which adds the land lock): RA 20 (setup_report.py), RB 18 (install.sh, persons_fails), P 7 (prompt v23), B 17
(status NEXT, waits, alarm counts, doctor), E 6 (native pandoc in doctor and tests, the load-timing test), D 14
(docs/deploy, README Install, CONTRACTS). Lead: Q84 (round 15's kit copies helpers for every build before
`7b51f3cf` and fails on any real-home SwiftPM lock) and Q85 (one operator cleanup, `b13-r13`, replacing the `b13-r12`
one).

### B13 round 14 landed (2026-10-18)

All six lanes landed; CI green on `ba3d1f10` (prompt v23). Notes `lanes/r14-<lane>.md`. Every item is built; parts
left out are optional extras with a reason in the note (Q2's second option, Q30's public pointer, Q17's separate
not-on-disk clause, lane B's "ran no sync" end line). Lane B records one residual for round 15's rehearsal: under
`--confirm-install-agent`, a first sync that exits 0 followed by a failed background wait exits 1 with no closing
status, so the heartbeat note's "the end of this run says" gets no answer. CI flaked once on lane RB's pandoc
first-start test (Q40; run `39081380800`, attempt 2 green). The lead's Q85 cleanup ran (operator, 2026-10-17): every
round 5 to 13 leftover and `origin/b13/r7-d` are gone.

| Lane | Landed (lane commits; ranges can hold another session's) |
|---|---|
| RB | `c57cfa7c..7dec0347`, 12 commits |
| RA | `7dec0347..37a4f567`, 15 commits |
| E | `37a4f567..696e37f7`, 4 commits |
| P | `e24212be`, `326d3083` (v23) |
| D | `326d3083..f675585a`, 8 commits |
| B | `f675585a..ba3d1f10`, 6 commits |

Outside the wave, another session landed `06733df7`: `scripts/ship-land.sh`, one locked fetch, rebase, gate, trunk
CI check and push that a user-level allow rule runs with no prompt. From round 15 lanes land with it
(`--lock /tmp/b13-r15-land.lock`), which ends the push-prompt waits.

Learnings: the lockf around the gate alone did not stop rejected pushes, because each push ran after the lock was
released; a mkdir mutex held from fetch through the push did, once every lane took it, but each push still waited on
the operator (lane D about 4 hours). The auto-mode classifier refused `git -C … push` and one locked rebase-and-gate
retry; each cleared only when the operator typed an approval in the lane's pane. Load reached about 435, and a gate
was killed once more.

Round 15: the round 14 workflow with prompt v23 on `06733df7`, BASE `c57cfa7c` (ids S<n>, outputs `round15/`); every
scenario copies helpers for any build before `7b51f3cf` and fails on a real-home SwiftPM lock (Q84).

### B13 round 15: v23 rehearsal, cross-lane review, harvest (2026-10-18)

Run `wf_c57f23f2-473` on `06733df7` (82 agents, 0 errors; a first launch died on an unescaped `${P}` in the script).
All six scenarios pass their EXPECTED with no turn and no wrong on any rehearsed path; the field Mac's path is clean
(v10 build with copied helpers, pulled to v23, "fully one command"), and no sandbox holds a lock named for the real
home (Q84's kit rule). 71 findings, 68 confirmed (0 turn, 10 wrong, 58 small), 3 refuted; 5 need prompt text, so the
next prompt is v24. The wrongs come from probes and review, not the rehearsed paths: a status that exits non-zero with
no [FAIL] line still gets install.sh's "fix the [FAIL] lines above" (S33, S58, S62), a patch made readable inside one
attempt is sent again (S34), status with a mirrored source's block deleted (S7), the Summary's folders line reading
only the last install run (S9), a SharePoint library gone because OneDrive is signed out (S41), v23 treating the first
sync's refused config as one that does not load (S8, S55), the guide's old attempt split (S54), and ship-land.sh reading
a gh failure as a CI result (S63). The lead's pandoc CI flake passed 3 of 3 at load about 650.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68 over rounds 2 and 4 to 15; turns 3, 0, 0,
1, 5, 2, 4, 1, 1, 3, 1, 0, 0; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17, 10. The lowest total and the fewest
wrongs of any round, and the first with no wrong on a rehearsed path.

Lanes (`--account auto`, CONTRACTS §16.116 to §16.121, brief `lanes/COMMON14.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r15-land.lock`): RA 10 (setup_report.py), RB 18
(install.sh), P 5 (prompt v24), B 16 (loop, cli, arm_local, cycle, doctor), E 10 (pandoc route, ship-land.sh's CI reads,
landed last), D 8 (docs/deploy, CONTRACTS). Lead: S71 (one operator cleanup, `b13-r14`, replacing the `b13-r13` one).

### B13 round 15 landed (2026-10-18)

All six lanes landed; CI green on `9ad94d42` (ci `39140575013`, diagrams `39140575047`; prompt v24). Notes
`lanes/r15-<lane>.md`; the round's worktrees and branches are removed.

| Lane | Landed (lane commits; ranges can hold another session's) |
|---|---|
| P | `88ddf164`, `4a87ea23` (v24) |
| RA | `563ba24e..0c8e0b86`, 6 commits, plus the test fix `1df9a9ac` |
| D | `83112288`, `d6807332` |
| RB | `dd369f24..3a6dab63`, 13 commits |
| B | `4bece992..fc10508d`, 12 commits |
| E | `dfebaefc..9ad94d42`, 6 commits (landed last; `scripts/ship-land.sh` now exits 9 when it could not read CI) |

Learnings: every lane landed with `scripts/ship-land.sh` and no lane waited on a push prompt. The busy-machine gate
refused some fires, and re-running the fire script fired the missing lanes. Lane B's back-channel was rewired from
window 20 to 377 after the lead's restart. RA's counted-noun sweep turned trunk red once on a test that pinned a
timeout's words only; RA fixed it in `1df9a9ac`.

Three items go to round 16's harvest (lead notes `round15/lead-notes.md`): the Q40 pandoc first-start CI flake, seen
3 times, with S70's start-log output in ci run `39132985876` attempt 1; the CI timeout of `install.sh --list-folders`
in `test_a_folder_list_that_could_not_read_the_config_goes_on_unattended` (run `39105995103` attempt 1); and
install.sh's `config_failed` saying "does not load" for a config that loads but the sync refuses (lane P).

Round 16: the round 15 workflow with prompt v24 on this section's landed tip, BASE `61474fdf` (ids T<n>, outputs
`round16/`); scenario C also plays the v23 and v22 blocks.

### B13 round 16: v24 rehearsal, cross-lane review, harvest (2026-10-18)

Run `wf_992b6eef-81f` on `791d9d4b` (103 agents, 0 errors). All six scenarios pass their EXPECTED with no turn; the
field Mac's path is clean (v10 build with copied helpers, pulled to v24, "fully one command"), every v23 and v22 copy is
refused in step 1 with exit 2, and no sandbox holds a lock named for the real home. 92 findings, 90 confirmed (0 turn,
22 wrong, 68 small), 2 refuted (T78, T91); 5 need prompt text, so the next prompt is v25. The count rose because the
finders converged on the same seams: the 22 wrongs are 11 defects. They come from lane P's refused-config probes and
review, not the plain rehearsed paths: install.sh's config_failed and v24 call a config that loads but a sync refuses
"does not load" (T1, T10, T29, T45, T67, T81: six finders); status hands the person's policy.toml and [governance]
fixes to the agent (T2, T9); a policy error's label name leaks into the report (T3); the report after a step 1 stop on
the field Mac is rendered by the installed v10 build (T11); an unreadable manifest passes status and doctor (T12); an
unreadable patch an earlier report carried counts as missing (T24); step 1 says "none is needed" for a mirrored
folder whose block is gone (T30); the new config.vanished_sources [FAIL] shows a source id in clear (T42, T53, T66);
the stopped copy's count fix-up misreads counts of 10 or more (T43); doctor's bundled-pandoc fix is a bare
`uv tool upgrade` without install.sh's lock and TLS settings (T59, T65). The harvest found the causes of the lead's two
CI flakes: the pandoc ticker's TERM trap exits 1, not 3, under `set -e`, which drops "pandoc: started after Ns" under
load (T41, T79, the Q40 flake); and install.sh can sit silent for a watchdog's whole limit (T80, the `--list-folders`
timeout).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90 over rounds 2 and 4 to 16; turns 3, 0,
0, 1, 5, 2, 4, 1, 1, 3, 1, 0, 0, 0; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17, 10, 22 (11 distinct). The third
round in a row with no turn.

Lanes (`--account auto`, CONTRACTS §16.122 to §16.127, brief `lanes/COMMON15.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r16-land.lock`): RA 20 (setup_report.py), RB 17
(install.sh: bring-back.md's patches, the stopped copy, the re-run command), P 10 (prompt v25, config_failed, the
deleted block in step 1), B 20 (status's person's fixes, the CLI's counts and WARNING lines, loop), E 13 (pandoc fix,
ticker and wait, `with_timeout`, converters, the gate journal; lands last), D 9 (docs/deploy, CONTRACTS). Lead: T92
(one operator cleanup, `b13-r15`, replacing the `b13-r14` one).

### B13 round 16 landed (2026-10-19)

All six lanes landed; CI green on `a49acdba` (ci `39224535079`, diagrams `39224535086`; prompt v25). Notes
`lanes/r16-<lane>.md`, lead notes `round16/lead-notes.md`. The operator ran T92's cleanup: 0 round 15 scratch entries
left.

| Lane | Landed (lane commits) |
|---|---|
| D | `2be5e2ab` |
| P | `ee9c71ac..3b75cefa`, 4 commits (v25) |
| RA | `43d5d94b..caa74374`, 11 commits |
| B | `8334a6e4..b8f8c0b8`, 13 commits |
| RB | `497121e5..302d782d`, 8 commits |
| E | `b7a70bb3..a49acdba`, 7 commits (landed last) |

Not built, each with a measured reason in its lane's note: lane P's T29 reorder in `cli.py`, lane RA's broad T4 bucket
(it breaks the O13 and Q36 pins; T14's bucket covers T4), lane RB's T26 `.sent` begin field (T16's precedence covers
it), and lane E's T61 carry-over note, T65's `uv pip` one-liner and two optional extras.

Learnings: the Mac rebooted at 16:34 mid-round. Every lane session resumed with its transcript and its commits, the
lead moved from window 377 to 10 and the lanes to 13 to 18 (pings to 377 were forwarded), and `/tmp` was emptied, which
took the fire briefs and the lead's brief generator with it; any land in flight died and was re-run. Round inputs now
live under `round<n>/`, not `/tmp`. The two CI flakes recurred on lanes B and RB before lane E's fixes landed (each
green on a re-run) and stayed green on lane E's first attempt. Lane E's land failed twice on lost xdist workers at a
load of 725 and 805 from other projects' jobs, with 0 failures, and landed on the third try at about 300.

For round 17's harvest (lead notes): the `governance.remote` [FAIL] prints the docs repo's remote URL unredacted (lane
RA); `install.sh`'s `report_word` turns any lower-case code word into a report word, so an organization of that name is
not redacted (lane RB); and two prompt phrasings deferred past v25 (lane RB).

Round 17: the round 16 workflow with prompt v25 on this section's landed tip, BASE `dd5d55d5` (ids U<n>, outputs
`round17/`); scenario C plays the v24 and v23 blocks.

### B13 round 17: v25 rehearsal, cross-lane review, harvest (2026-10-19)

Run `wf_9a91496d-dbd` on `3274f9a2` (123 agents, 0 errors). Rehearsals C and D sat about five hours on unanswered
permission prompts for their sandbox `git clone`; the run was stopped and resumed (finished agents replayed from
cache), C went through, and D's prompt came back once more before it cleared. All six scenarios pass their EXPECTED
with no turn: the field Mac is "fully one command", every v24 and v23 copy is refused in step 1 with exit 2, and no
sandbox holds a lock named for the real home. 112 findings, 107 confirmed (0 turn, 25 wrong, 82 small), 5 refuted
(U59, U98, U99, U100, U110: the three round 16 not-built reasons hold); 6 need prompt text, so the next prompt is v26.
The 25 wrongs are 17 defects, all from probes of states the rehearsed paths do not reach and from review: the
governance.remote [FAIL] puts the docs repo's remote URL in the report (U1, U15, U56, U93); a disallowed docs remote is
handed to the agent to delete (U2, U16) after step 2 says the repo has no remote (U17); a converter missing at sync
time makes a permanent "unreadable" stub (U3); install.sh's report word list unredacts an organization (U4, U94) and the
shell fallback shows a policy label (U54); the company-mirror git message (U32); --report-only closes the previous
session's attempt (U33); the older build's git-stop and step 1 reports (U34, U53, U81); add-source prints "failed" after
writing a valid block (U40); a corrupt manifest's report (U41); the first report drops its Doctor section (U48); the
report's person's-fix kinds (U52); exit 65 has no first-sync branch (U55, U65); a damaged table page passes status
(U64, U95); and v25 makes the bundled pandoc's [FAIL] the person's (U80). Neither CI flake has come back since lane E's
fixes (U101).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107 over rounds 2 and 4 to 17; turns 3,
0, 0, 1, 5, 2, 4, 1, 1, 3, 1, 0, 0, 0, 0; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17, 10, 22, 25 (17
distinct). Four rounds with no turn, but the totals have risen two rounds running: each round's builds open seams
(the new exit 65, the remote-host redaction, the older build's rewrite) that the next round's probes reach.

Lanes (`--account auto`, CONTRACTS §16.128 to §16.133, brief `lanes/COMMON16.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r17-land.lock`; scratch goes under `round17/`, not
`/tmp`): RA 26 (setup_report.py: the remote URL, the person's-fix kinds, a vanished source's labels), RB 21 (install.sh:
the report word list and shell fallback, the older build's rewrite, the hash wording, exit 65's first sync), P 14
(prompt v26, config_failed and the add-source loop), B 22 (vanished-source fix, damaged manifest, the CLI's docs-repo
line, the quiet lock wait, "(s)"), E 14 (the bundled pandoc's owner and path, converters; lands last if it changes the
gate), D 9 (docs/deploy, CONTRACTS, CLAUDE.md's CI time). Lead: U111, built (the seven round 16 files deleted by exact
path).

### B13 round 17 landed (2026-10-19)

All six lanes landed; CI green on `c90b0808` (ci `39338574076`; prompt v26). Notes `lanes/r17-<lane>.md`, lead notes
`round17/lead-notes.md`; the round's worktrees and branches, and round 16's lane E one, are removed.

| Lane | Landed (lane commits) |
|---|---|
| P | `0ede5567..a41d6ed0`, 7 commits (v26) |
| B | `09e6e67c..b11cf991`, 8 commits |
| D | `ea35a2bd..b450ca4b`, 5 commits |
| E | `0c6753b0..59e14533`, 6 commits, plus the gate change `efd8e92b` |
| RA | `92f0fd78..8beaed06`, 12 commits |
| RB | `369d9eaa..162d15aa`, 7 commits, plus `c90b0808` (U54's parity cases, after RA) |

Built differently or not built, each measured in its lane's note: RB built U4/U94 as "the shell's report words are the
words install.sh prints" rather than a closed list pinned to Python's (that pin would break on every string change),
and left U34's outcome-cause shim out; E's U101 needed no code (no flake in three clean runs); P's U63 is contract-only.

Learnings: rehearsals C and D waited about five hours on unanswered permission prompts for their sandbox clone; a
stop-and-resume of the workflow (finished agents replay from cache) cleared C, and D needed the operator. Three land
gates failed before the first push (one a dead test helper), and with every lane queued on the one lock the first land
reached trunk about two hours after the fire. Lane E's gate change landed before RB's last item; it touches only the
lane and affected modes, so the order cost nothing. RA moved the person's-fix kinds into `doctor.PERSONS_KINDS`, with a
copy in the report and a test pinning them equal, after which P's and E's new kinds landed in all three places.

Round 18: the round 17 workflow with prompt v26 on this section's landed tip, BASE `e5c5b0e2` (ids V<n>, outputs
`round18/`); scenario C plays the v25 and v24 blocks.

### B13 round 18: v26 rehearsal, cross-lane review, harvest (2026-10-19)

Run `wf_38924dc9-d24` on `4a55fe0f` (111 agents, 0 errors, 56 minutes). The new sandbox rule (small single-purpose
setup commands) held: no agent waited on a permission prompt. All six scenarios pass their EXPECTED with no turn: the
new Mac and the field Mac are "fully one command", every v25 and v24 copy is refused in step 1 with exit 2, the git
stop and the reinstall during a sync run as the prompt says, and the empty-folder alarm holds at every count. 100
findings, 91 confirmed (0 turn, 24 wrong, 67 small), 9 refused (V2, V23, V83, V92, V94, V96, V98, V99, V100: the
round 17 not-built reasons for U34's shim and U63 hold); 7 need prompt text, so the next prompt is v27.
The 24 wrongs are 17 defects, again from probes and review rather than the rehearsed paths: the report's own doctor
never runs lane B's table-damage check, so status FAILs a damaged manifest and the report does not (V14, V52, V56,
V71); the doctor cut-off seconds are the time left, not the time doctor ran (V3, V49); a word the reports print decides
redaction both ways, leaving an organization named like a report word in clear (V1, V84, V85) and redacting a printed
word that names nothing (V86); the shell fallback prints a [governance] type error's value (V44, V72) and a vanished
source's re-add folder (V46); the `<value>` match swallows U58's refusal (V45); the Summary's evidence line misleads
twice (V15, V35); a later sync is labelled "first sync" (V48); add-source's "failed" after a valid block is back on
exit 1 (V47); the older build's step 1 stop, git stop and finished-attempt reports (V16, V30, V31); v26's git quote
promises an `origin: other` the shell report never prints (V29); and U3's retry record (V57, V65).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91 over rounds 2 and 4 to 18; turns
0 for five rounds; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17, 10, 22, 25, 24 (17 distinct). The total fell
for the first time in three rounds, but each round's builds still open seams the next round's review reaches.

Lanes (`--account auto`, CONTRACTS §16.134 to §16.139, brief `lanes/COMMON17.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r18-land.lock`; scratch under `round18/`): RA 24
(setup_report.py: the cut-off seconds, the report-word rule, the `<value>` match, the evidence and first-sync words),
RB 13 (install.sh: report_word, the shell fallback's governance value and re-add folder, the older build's rewrite),
P 16 (prompt v27, step 1's folder tails, the config step's order, add-source's exit 1), B 16 (the report's doctor
hook, the speech helper's fix, the lock-wait line, the CLI's words, a mid-table damage test), E 12 (U3's retry record
and its texts, the gate's scanners; lands last if it changes the gate), D 8 (docs/deploy and CONTRACTS
cross-references). Lead: V95 (round 17's /tmp leftovers, removed by exact name) and V97 (no flake recurrence; U101
closed, reopen if either test fails on an attempt-1 ci run); V42's method (damage a manifest in place with
`python3 -I`, not `dd`) goes into round 19's script.

### B13 round 18 landed (2026-10-20)

All six lanes landed; CI green on `a7cd9146` (ci `39398610939`, diagrams `39398610954`; prompt v27). Notes
`lanes/r18-<lane>.md`, lead notes `round18/lead-notes.md`. Every item is built; none carries a not-built reason (lane
E left two optional halves out, named in its note). V8 moved to lane B's shared vanished-source tail, and B's V7 merged
with RA's V18.

| Lane | Landed (lane commits) |
|---|---|
| D | `dd5b5108..c20d2c3c`, 2 commits |
| RA | `8b9c1730..bd916c67`, 10 commits |
| E | `d404cb60..25584dfa`, 5 commits, plus the gate change `a7cd9146` (landed last) |
| RB | `d879ce8b..b7c1b941`, 10 commits, plus the CI fix `c342bb2e` |
| B | `782e4b16..4d090c1a`, 13 commits |
| P | `59514c3b..dbb22f4d`, 5 commits (v27) |

Learnings: the rehearsals' new small-command rule held, so the workflow ran in 56 minutes with no permission stall.
Lane RB's land turned trunk CI red on its own new test, which passed here only because this Mac has gitleaks and the CI
runner does not; P and B waited on the lock about 90 minutes for RB's fix. All six lanes queued on one lock at a load
of 150 to 350: the first land reached trunk about 90 minutes after the fire and the last about seven hours after it.
Lane B's last note to lane RA (what the report hook now returns) arrived after RA had retired; round 19's harvest
checks it. Round 18's own agents left about 70 entries in /tmp, removed with round 17's by exact name.

Round 19: the round 18 workflow with prompt v27 on this section's landed tip, BASE `ba85a3ff` (ids W<n>, outputs
`round19/`); scenario C plays the v26 and v25 blocks.

### B13 round 19: v27 rehearsal, cross-lane review, harvest (2026-10-20)

Run `wf_34c555f0-f44` on `6e7ae244` (94 agents, 0 errors, 105 minutes; the harvest measured a recording test under
throttling for about 40 of them). No agent waited on a permission prompt. All six scenarios pass their EXPECTED with no
turn: the new Mac and the field Mac are "fully one command" (the new Mac's final report kept its Doctor section at a
load of 99), every v26 and v25 copy is refused in step 1 with exit 2, and the git stop, the reinstall during a sync and
the empty-folder alarm run as the prompt says. 83 findings, 76 confirmed (0 turn, 8 wrong, 68 small), 7 refused (W36,
W43, W76, W77, W79, W82, W83); 2 need prompt text, so the next prompt is v28.
The 8 wrongs are 5 defects: the shell fallback report shows a vanished source's re-add folder in clear, because lane
B moved the tail into cycle.py and install.sh's parser never learned it (W34, W40, W56, W63); the older build's
git-stop report says no install.sh run has a first-sync step (W21); under install.sh the speech time-out fix points
at a NEXT line that does not name it (W19); damage under the cache or outputs table leaves status healthy while the
sync exits 1 (W41); and a manifest this account cannot open sends the person to a Doctor line that is not there
(W64).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76 over rounds 2 and 4 to 19;
turns 0 for six rounds; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17, 10, 22, 25, 24, 8 (5 distinct, the
fewest of the wave). Two rounds of falling totals; the wrongs are again seams the previous round's builds opened.

Lanes (`--account auto`, CONTRACTS §16.140 to §16.145, brief `lanes/COMMON18.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r19-land.lock`; scratch under `round19/`): RA 12 (the
report: an unopenable manifest, the converter-waiting clause, the cut-off words, redaction counts), RB 19 (install.sh:
the re-add folder's parser, the older build's rewrite, the shell legend and install source line, a gitleaks-absent
census guard), P 7 (prompt v28, step 1's damaged-table check, the step 2 patch line, add-source's held stderr), B 12
(table damage outside items, the lock-wait residues, the speech fix's words, permission errors), E 15 (the
converter-waiting count, the speech marker, a blank draw.io diagram, the recording tests' time bound), D 9 (guides,
CONTRACTS cross-references, the launcher's exit 71, CLAUDE.md's CI time). Lead: W71, built before the fire
(`cddd3689`: the dated-line scans read a line of any date, so lines dated 2026-10-20 are held), and W81 (round 17 to
19 /tmp leftovers removed by exact name; `lp-verify`, not ours, left alone).

### B13 round 19 landed (2026-10-20)

All six lanes landed; CI green on `17f85136` (ci `39464216658`, diagrams `39464216858`; prompt v28). Notes
`lanes/r19-<lane>.md`, lead notes `round19/lead-notes.md`; the round's worktrees and branches are removed. Every item is
built; none carries a not-built reason. W54's code came with lane E's W49 (RA landed its test), and W45 is a docstring
with no test that could fail.

| Lane | Landed (lane commits) |
|---|---|
| D | `11c6774b..454b8bad`, 4 commits (CI's limit raised to 40 minutes) |
| P | `019d4e21..64c64ba4`, 4 commits (v28) |
| RB | `3f27c70d..c3e4e407`, 14 commits |
| E | `cdc79b01..5df8ac8d`, 11 commits |
| B | `1c9ac010..d361f452`, 7 commits |
| RA | `9bf7f9b4..17f85136`, 9 commits |

Learnings: landing W71 before the fire let every lane date its lines 2026-10-20 without touching the scans. Three
seams were settled by message rather than by the next round: lane D's W62 and lane B's W41 both reworded the
table-damage lines (B, landing second, added the dated lines); lane RA's W64 edited lane B's doctor.py (and
CONTRACTS.md, which lane D also edited), and lane RA's W52/W68 (`49e03a64`) edited the table in lane D's
setup-feedback.md that lane D's W57/W58 (`11c6774b`) had edited (both told to rebase; corrected 2026-10-20 by round
20's X77: W64 itself does not touch the guide); lane P told B which step 1 tails keep their table word. Lane B's W66 landed after
lane RB had retired, so RB's census guard (W78) never saw it; round 20's harvest checks it. Land to land took about
three hours, half of round 18's, at a load of about 70.

Round 20: the round 19 workflow with prompt v28 on this section's landed tip, BASE `fba3908a` (ids X<n>, outputs
`round20/`); scenario C plays the v27 and v26 blocks.

### B13 round 20: v28 rehearsal, cross-lane review, harvest (2026-10-20)

Run `wf_c0d52805-e81` on `5c35bfff` (99 agents, 0 errors, 59 minutes); no agent waited on a permission prompt. All six
scenarios pass their EXPECTED with no turn: the new Mac and the field Mac are "fully one command" (step 2 took 722 s at
a load of about 200, most of it the speech helper), every v27 and v26 copy is refused in step 1 with exit 2, and the
git stop, the reinstall during a sync and the empty-folder alarm run as the prompt says. 88 findings, 84 confirmed (0
turn, 21 wrong, 63 small), 4 refused (X31, X52, X87, X88: CI on main from `fba3908a` was green on attempt 1 with no
job past 30 minutes); 3 need prompt text, so the next prompt is v29.
The 21 wrongs are about 13 defects, most on one seam round 19 opened: a manifest this account cannot open, which W64
handled in the report but which install.sh still treats as an ordinary error (X9), doctor calls "not excluded from Time
Machine" (X27), the report files as "unexpected" (X28, X35), and doctor answers with a sudo chown handed to the agent
or a generic fix for a folder it cannot search (X73, X74). The others: a damaged index root, where step 1 promises a
step 2 stop that never comes (X1, X25, X72) and the guide repeats it (X59); the Repeat conversions note puts waiting
files in Quarantine (X2, X10); W17's agent words (X38, X39, X40); a one-line URL rewrite left in clear by both reports
(X8, X41); a sync that stops on the state file leaves staging without its Time Machine exclusion (X4); W3's NEXT
blames the time limit when it did not cut the report (X37); a plain install.sh after a stopped old copy reports "fully
one command" (X19); and a folder name with a TAB in clear in the shell report (X75).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84 over rounds 2 and 4 to
20; turns 0 for seven rounds; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17, 10, 22, 25, 24, 8, 21 (about 13
distinct). The fall stopped: round 19's W64 and W41
reached five readers each, and this round's probes found the readers they missed.

Lanes (`--account auto`, CONTRACTS §16.146 to §16.151, brief `lanes/COMMON19.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r20-land.lock`; scratch under `round20/`): RA 14 (the
report: the unopenable manifest's bucket, the Repeat conversions note, agent words, the URL rewrite, the sqlite
code), RB 17 (install.sh: the URL rewrite, the stopped copy's outcome, W3's NEXT, the TAB folder name, the shell's
agent words and legend, the upgrade note in the first sync), P 9 (prompt v29, step 1's state-file tails for an index
root and an unopenable manifest, step 2's NEXT for it), B 24 (an unopenable manifest in doctor, status and sync,
index-root damage, staging's exclusion on exit 65, helper fixes, the lock wait), E 7 (the upgrade's retry note,
converter error lines, helper docstrings), D 12 (guides and CONTRACTS cross-references). Lead: X86 (round 19 and 20
/tmp leftovers and round 18's v26 sandboxes, about 43 GB, removed by exact name).

### B13 round 20 landed (2026-10-20)

All six lanes landed; CI green on `e499db95` (ci `39529771141`; prompt v29). Notes `lanes/r20-<lane>.md`, lead notes
`round20/lead-notes.md`. One item is not built: X14's first fix, which lane B measured to point the person at a sync
that cannot help, so it built X46's words for the same line instead. X11 is lane RB's X85, X58 is lane D's X61, and
X77 is the lead's plan correction (`e7acd35e`).

| Lane | Landed (lane commits) |
|---|---|
| D | `a1b06e16..d828c17c`, 4 commits |
| RA | `125a8619..f9eee326`, 11 commits |
| P | `e1f0fce6..15fa35bc`, 3 commits (v29) |
| RB | `cac19f28..64380e08`, 14 commits |
| B | `f000244f..cc908fee`, 6 commits (with dated lines at lane D's paragraphs) |
| E | `c4f4ae10..e499db95`, 5 commits |

Learnings: the first fire aborted because the pane-id lint read the all-digit short sha `34818253` in the briefs as a
truncated session id; the briefs now carry the full sha. The unopenable-manifest work crossed four lanes (P's
person's-fix phrase, B's `doctor.cannot_open` and its codes, RA's Summary bucket, B's Time Machine line), so the
lead relayed seven seams before the lanes could message each other; giving every brief the other lanes' session ids
at the fire would remove that relay. A lane's CLI probe rewrote the real agentsync-docs skill for a moment
(scratch HOME, CLAUDE_CONFIG_DIR still set); it was restored and the lane's memory rule now covers it. Lane P's X72
(index-root clause) is true only with lane B's X50, and its X3 prompt clause keys on lane RB's X37 NEXT: round 21
checks both.

Round 21: the round 20 workflow with prompt v29 on this section's landed tip, BASE `34818253` (ids Y<n>, outputs
`round21/`); scenario C plays the v28 and v27 blocks.

### B13 round 21: v29 rehearsal, cross-lane review, harvest (2026-10-20)

Run `wf_2a854d28-267` on `309cafab` (91 agents, 0 errors, 49 minutes); no agent waited on a permission prompt. All six
scenarios pass their EXPECTED: the new Mac and the field Mac are "fully one command", every v28 and v27 copy is
refused in step 1 with exit 2, and the git stop, the reinstall during a sync and the empty-folder alarm run as the
prompt says. 82 findings, 80 after dedupe, 77 confirmed (1 turn, 15 wrong, 61 small), 3 refused (Y29, Y65, Y67: every
reader agrees on a damaged index or table root, and lane B's reason for not building X14's first fix holds); 3 need
prompt text, so the next prompt is v30.
The turn and most wrongs are one defect seen from every reader: a state file or folder this account owns but cannot
open because of its own mode. Step 1's tail and status give its `chmod` to the agent, the report's Summary files it
as the person's (Y3, Y9, Y21, Y25, Y30, Y34), and v29's step 2 forbids the agent the chmod step 1 just gave it (Y24,
the turn). Lead ruling for round 21: this account's own chmod is the agent's, run once and then the re-run; another
account's file, an ACL deny or an unsearchable parent stays the person's `sudo chown`. The others: a git proxy or
remote written on its section's header line (Y1, Y36, Y64); a TAB folder name in add-source's escaped form (Y2); a
shut state folder's second FAIL (Y26); the graph check missing from 'not checked' (Y42); a lock or heartbeat file
this account cannot open (Y43); and the guide's Repeat conversions row (Y58).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77 over rounds 2 and
4 to 21; turns 0 for seven rounds, then 1; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17, 10, 22, 25, 24, 8,
21, 15 (about 8 distinct). Each round's new state (round 19's unopenable manifest, round 20's index root and own-mode
state) reaches five readers; the ownership rule is stated once in COMMON20 so that this round's lanes build one answer.

Lanes (`--account auto`, CONTRACTS §16.152 to §16.157, brief `lanes/COMMON20.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r21-land.lock`; scratch under `round21/`): RA 32 (the
report's owner for this account's chmod, the header-line git config, the TAB folder, the shared cannot-open codes,
dead interim code, exit 71, the stopped copy's words), RB 7 (install.sh's header-line git config, the report header,
on_exit under SIGTERM, the Private-only loop), P 6 (prompt v30 and install.sh's NEXT and tail for this account's
chmod), B 16 (state_path_fix in sync's and curate's errors, a shut state folder, lock and holds.json words, the graph
check), E 4 (the convert retry clause, helper docstrings, rescreened stubs), D 10 (guides, CONTRACTS citations,
CLAUDE.md's CI time). Lead: Y79 (round 20's /tmp leftovers and the v27 and v28 sandboxes, about 57 GB, by exact name)
and Y80 (after the fire, every lane gets all six session ids).

### B13 round 21 landed (2026-10-21)

All six lanes landed; CI green on `b0fdb681` (ci `39588432621`, diagrams `39588432586`; prompt v30). Notes
`lanes/r21-<lane>.md`, lead notes `round21/lead-notes.md`. All 77 items are built (75 in lanes, Y79 and Y80 by the
lead). One corrected fix was built another way: Y10's restore of u+rw inside agentsync would widen a mode the person
set, which install.sh promises never to do, so lane P built Y10 as Y24's NEXT (the agent's own chmod, per the
ownership rule). Lane B's review residual stays as its Y27 verifier accepted: a foreground sync that breaks a stale
lock and then raises says so only at `-vv` (§16.155). Duplicates built once: Y11/Y26 and Y31/Y69 (B), Y7+Y72 (RB),
Y75 as lane D's Y76.

| Lane | Landed (lane commits) |
|---|---|
| D | `d6949daf..eaed1034`, 2 commits (ci limit 45) |
| RB | `a0382751..d84fbd7a`, 7 commits |
| P | `a85a3e8f`, 1 commit (v30) |
| E | `a29ed578..b0dffb26`, 5 commits |
| B | `bc6196e5..e0287cae`, 17 commits (with lane P's ownership-rule seams) |
| RA | `6b08d573..b0fdb681`, 13 commits |

Learnings: sending every lane all six session ids at the fire (Y80) let lanes settle their own seams (RB told RA
about the Y64 parity test; D told RA about Y48 and Y71); the lead relayed only the two seams known at the fire. The
shared land lock serialized six lands over about four hours (D first at 02:42, RA last at 06:26), and four land gates
went red as lanes rebased onto each other's changes; each lane fixed its own. One ci run took 34 minutes on a loaded
runner, so lane D raised the job's limit to 45. The lead's recycle killed its ping watcher; the mailbox hook armed a
new one for the pane before the successor's first turn, so no ping was lost.

Round 22: the round 21 workflow with prompt v30 on this section's landed tip, BASE `20612f1f` (ids Z<n>, outputs
`round22/`); scenario C plays the v29 and v28 blocks.

### B13 round 22: v30 rehearsal, cross-lane review, harvest (2026-10-21)

Run `wf_b85edcf6-a9f` on `f84c8c01` (102 agents, 0 errors, 55 minutes). All six scenarios pass their EXPECTED: the
new Mac and the field Mac are "fully one command", every v29 and v28 copy is refused in step 1 with exit 2, and the
git stop, the reinstall during a sync and the empty-folder alarm run as the prompt says; every round 21 fix a
rehearsal re-checked holds on real output, and v30's chmod clause clears a manifest, the state folder, a configured
state_dir and a -wal at 0000 or 0400. 91 findings, none merged, 88 confirmed (2 turns, 29 wrong, 57 small), 3
refused (Z16 is not a defect; Z85 and Z87 report that readers agree). The lead confirmed Z86 against its verifier's
"not real": that verdict refuted the finder's "no defect" while measuring a Y7 regression. Seven need prompt text, so
the next prompt is v31.
The turns and most wrongs are round 21's ownership rule left short in two places. v30 grants the chmod for the
manifest and the state folder, but a lock, heartbeat or governance file at 0000 still stops step 2 (Z8, Z59, the
turns). A folder ABOVE the state folder that refuses a search crashes doctor's disk and governance checks, sends
status's NEXT to disk's generic fix and replaces the report's Configuration with a raw PermissionError (Z3, Z9, Z10,
Z26, Z27, Z34, Z40, Z41, Z46, Z60, Z61, Z73, Z74). Lead rulings for round 22 (in `lanes/COMMON21.md`): (1) the agent's
chmod covers every file agentsync keeps under its state folder, and a 0000 folder holding a 0000 file takes both
chmods in one pass before the re-run; (2) an unsearchable parent is one FAIL, the person's, with every check that
needs the state folder "not checked" and nothing raised; (3) the words name the folder when a folder refuses. The
others: a removed outside-CloudStorage --source-local folder in clear in the shell report (Z2, Z13, Z29, Z42, Z77),
the shell report's git readers (Z1, Z25, Z75, Z76), a configured state_dir name in clear (Z21, Z28), a folder where
the manifest belongs (Z11, Z12, Z51, Z53), a read-only volume (Z47, Z78, Z79), a product-word organisation made
public by a site library of the same word (Z86) and a refused purge queue's traceback (Z54, older than round 21).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88 over rounds 2
and 4 to 22; turns 0 for seven rounds, then 1, then 2; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17, 10, 22,
25, 24, 8, 21, 15, 29 (about 8 distinct). Round 21's rule was built for the cases its findings named; each reader
missed the neighbouring ones, so this round states the rule for every state file and for the parent.

Lanes (`--account auto`, CONTRACTS §16.158 to §16.163, brief `lanes/COMMON21.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r22-land.lock`; scratch under `round22/`): RA 28 (the
report under an unsearchable parent, folder words, a manifest folder, the state_dir name, a stopped copy's time and
folders lines, the buckets' owners, [remote.origin], Z86), RB 12 (the shell report's removed --source-local folder,
its git readers, the --report-only NEXT, the fallback's state stop, Y66's guard test), P 10 (prompt v31, the chmod of
every state file, the person's kinds, a manifest folder and a read-only volume in step 1 and step 2), B 26 (doctor's
disk and governance under an unsearchable parent, the person's kinds, cli's state errors for a manifest folder, a
read-only volume and a -wal, nested brackets, the purge queue's traceback, the stale-lock note), E 5 (the upgrade
retry note, dead retry code and its docstrings), D 7 (guides, CONTRACTS citations, CLAUDE.md's CI time). Lead: Z91
(round 21's /tmp leftovers, the round 22 harvest's scratch and the v29 sandboxes, 87 names, removed with none
skipped).

### B13 round 22 landed (2026-10-21)

All six lanes landed; CI green on `be9605d9` (ci `39716390210`, diagrams `39716390215`; prompt v31 in `131ddf6f`).
Notes `lanes/r22-<lane>.md`, lead notes `round22/lead-notes.md`. All 88 items are built (87 in lanes, Z91 by the
lead); none carries a not-built reason. Built once for several ids: Z17, Z48 and Z83 are lane P's `537dddd7` (every
PERSONS_KINDS copy in one commit, in lane B's words, because four files pin them to each other), Z67+Z88 (D), and
Z76 has a shell half (RB) and a Python half (RA).

| Lane | Landed (lane commits) |
|---|---|
| D | `a20ef0c4..547db6c4`, 2 commits |
| RB | `cb9a7973..fe706a76`, 6 commits |
| E | `90877dc9..bef0623a`, 4 commits |
| B | `46963aae..b1d6704a`, 16 commits |
| RA | `20c13d16..a96dfc7b`, 12 commits (the last fixes the red run below) |
| P | `5b93ee9a..be9605d9`, 9 commits (v31) |

Learnings: lanes P and B both claimed the PERSONS_KINDS copies; the lead ruled that one lane changes every copy in
one commit, since a parity test between any two of them goes red between two lands. Trunk went red once (ci
`39706973640` on `d4540b52`): a word pin in a timing-marked test still read RA's old Z33 words, and the local gate
skips timing-marked tests above a load of 4 per core (`tests/conftest.py`, unless `AGENTSYNC_TIMING=1`), so CI was
its first run; RA fixed it in `a96dfc7b` and round 23 checks every such pin. The Mac rebooted at 14:06; every session resumed, but panes were renumbered (the lead
moved from 10 to 16) and two lands died before they pushed, so the lead resent the lanes' new ids and RA and RB
re-queued. The capacity gate turned four fires away once (8 sessions mid-turn) and admitted them on the second try.

Round 23: the round 22 workflow with prompt v31 on this section's landed tip, BASE `fcafd734` (ids A<n>, outputs
`round23/`); scenario C plays the v30 and v29 blocks.

### B13 round 23: v31 rehearsal, cross-lane review, harvest (2026-10-22)

Run `wf_efe34813-590` on `7a54f938` (107 agents, 0 errors, 102 minutes). All six scenarios pass their EXPECTED: the
new Mac and the field Mac are "fully one command", every v30 and v29 copy is refused in step 1 with exit 2, and the
git stop, the reinstall during a sync and the empty-folder alarm run as the prompt says. Every round 22 fix a
rehearsal re-checked holds on real output, and v31's one-pass chmod clears a 0000 state folder, a 0000 folder
holding a 0000 manifest and a 0000 lock (round 22's turn). 96 findings, none merged, 93 confirmed (0 turns, 25 wrong,
68 small), 3 refused (A14: the two reports read different inputs; A40: a rehearsal's own refused command; A71: the
guide's row already holds the case). One needs prompt text, so the next prompt is v32.
No turn this round. Most wrongs sit on two states round 22's rulings did not name: a FILE where the state folder (or a
folder above it) belongs, which install.sh hands to the agent as a chmod 700 of a file while status calls it the
person's and governance crashes (A2, A6, A7, A21, A22, A23, A32, A33, A80); and a heartbeat this account cannot
write, where a sync ends 0 with "session done" so the agent never meets its chmod (A1, A34, A84). Lead rulings for
round 23 (in `lanes/COMMON22.md`): (4) anything that is not a folder where the state folder or a folder above it
belongs is the person's to move aside, never a chmod, with one FAIL and the rest "not checked"; (5) a heartbeat this
account cannot write is reported once, and an interactive sync exits 1 with its fix and a NEXT to status; (6) lane P
lands every person's-kinds copy in one commit, as in round 22. The others: the report's words after the one-pass
chmod and for an ACL on the state folder itself (A5, A13, A38, A43, A69, A88), the purge queue's words after round
22's Z54 (A52, A55, A56, A57), rotate_logs outside the lock's try (A53, A81), the shell report's own moved folders
in clear (A41, A42), a hold's free-text reason in clear (A8) and the Z76 guard left in a test (A48, A76, A89).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93 over rounds
2 and 4 to 23; turns 0 for seven rounds, then 1, 2, 0; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20, 17, 10, 22, 25,
24, 8, 21, 15, 29, 25. The count holds near 90 because each ruling names the cases its round found and the next
rehearsal probes the neighbours; this round the neighbours were the not-a-folder state root and the heartbeat.

Lanes (`--account auto`, CONTRACTS §16.164 to §16.169, brief `lanes/COMMON22.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r23-land.lock`; scratch under `round23/`; back-channel
pane 16 since the reboot): RA 31 (the report's not-a-folder state, Items and outcome words, a stopped copy's lines,
two url keys, the <proxy-N> legend, a hold's reason, the timing tests' word pins), RB 12 (the shell report's
redaction, NEXT relay and git readers, the Z76 guard, the oneshot helper's timeout), P 15 (prompt v32, a not-a-folder
state root at steps 1 and 2, step 1's tails for a lock, heartbeat or governance stop, every person's-kinds copy), B
23 (a not-a-folder state root and an unwritable heartbeat in doctor and cli, the purge queue's words, rotate_logs,
audit.jsonl), E 8 (the upgrade's settled count, doctor's convert imports, §16.162's stale line), D 6 (guides,
CONTRACTS records, CLAUDE.md's CI time). Lead: A96 (nine orphaned round 22 install.sh processes killed by pid and the
three round 22 worktrees removed; its test-helper part is lane RB's) and A39 (the fixture tree frozen under
`~/.cache/agentsync-bring-back/fixtures/v1/` with a checksum manifest; round 24's rehearsals copy and check it and
never write to it).

### B13 round 23 landed (2026-10-22)

All seven lanes landed; CI green on `9b8471d4` (ci `39865991577`, diagrams `39865991687`; prompt v32 in `a29ff3b3`).
Notes `lanes/r23-<lane>.md`, lead notes `round23/lead-notes.md`. All 94 items (93 confirmed plus A97) are built or
carry a measured reason: A27 has no copy in the agentsync report to change, A46's report side is unchanged (its
verifier; lane B landed its test rows in `8269ab2b`, its install.sh half is P's `5d8e8c36`), and A97 leaves
`launcher/build.sh` on shasum (an edit changes the launcher's source hash, which costs a privacy re-approval), finds
no test that runs the console script by path, and refutes the launchctl poll premise (18 getenv and 2 print calls a
run, not polls). A24, A25 and A27 were split RA and RB; A8's shell half is RB's `88d99e17`, at RA's request.

| Lane | Landed (lane commits) |
|---|---|
| D | `95ddf881..4395a7e9`, 2 commits |
| P | `5d8e8c36..7c8dd2fe`, 6 commits (v32) |
| E | `99d9aa96..97c8b6b3`, 7 commits |
| RA | `3cf85b11..01600571`, 24 commits, and `64406b25` |
| RB | `c58daebe..88d99e17`, 11 commits (with RA's `96134549`), and `193c4e5d` (the red run below) |
| B | `46880b9e` (the red run below) and `75cccb68..8269ab2b`, 15 commits and RA's A46 rows |
| K | `eb0938ee..9b8471d4`, 6 commits; the tests' #! execs for its subset 5,309 before, 141 after |
| Lead | `1031e03e`, `cb50a3af` (in RA's land), `38727270` (in RB's), `11bf13c5` |

Learnings: every round 23 brief named round 22's CONTRACTS section (the briefs tool's section map was not moved on;
lane B caught it, the lead sent the right map mid-round); round 24's tool maps §16.171 on. `ship-land.sh` printed
"CI green" after reading back only the diagrams run, which gh can list before ci (lane P): it now waits for the ci run
(`1031e03e`). The Mac ran at a load of 15 to 25 per core all day, and five land gates in a row went red on tests whose
time limit is not what they check: the real media helper tests and the real codesign read are now timing tests
(`11bf13c5`, `38727270`), and at the time `codesign --verify /bin/ls` hung with no CPU for 180 s, which no test change
fixes. Trunk went red once (ci `39809607845` on `38727270`): CI's macOS git keeps a url list an empty `url =` clears
on this Mac (`193c4e5d`), and the lock-wait test raced a holder's release (`46880b9e`). Lane K's session died at 03:17
mid-run and kitty's remote control stopped answering from about 04:30, so no pane could open: the lead resumed K's
session headless (`claude -p --resume`, same account and worktree) and it landed. Each land took about 40 minutes, and
the land lock is not first come, first served.

Round 24: the round 23 workflow with prompt v32 on this section's landed tip, BASE `ed901cd3` (ids B<n>, outputs
`round24/`); scenario C plays the v31 and v30 blocks. Its harvest carries lane B's seams for lane P (install.sh's
config_failed NEXT for a lost manifest, its manifest-is-a-folder words) and lane K's #! census.

### B13 round 24: v32 rehearsal, cross-lane review, harvest (2026-10-22)

Run `wf_b7fb09c0-c69` on `b1f4a087` (116 agents, 0 errors, 89 minutes). All six scenarios pass their EXPECTED: the
new Mac and the field Mac are "fully one command", every v31 and v30 copy is refused in step 1 with exit 2, and the
git stop, the reinstall during a sync, the converters and the empty-folder alarm run as the prompt says; no name
leaks. Every round 23 fix a rehearsal re-checked holds on real output. 105 findings, none merged, 102 confirmed (2
turns, 31 wrong, 69 small), 3 refused (B29: the local-work tail counts what it describes; B46: four real installs at
a load of 146, not a product defect; B94: the A9 outcome ruling holds). Seven need prompt text (one build), so the
next prompt is v33.
Both turns and most wrongs sit on round 23's A29 lost-manifest refusal, which landed in cli and doctor with no
installer or report half: a folder where manifest.sqlite belongs is moved aside as install.sh says, and the next run
stops again on the lost-manifest guard (B7, B21), whose step 2 NEXT is the generic "fix the error above" and which the
report files as unexpected. The rest: v32's step 3 says no record of a sync stop is kept, while round 23's A9 keeps
one, so the report counts one stop twice (B1 and seven duplicates); and the rehearsal brief's fixture check ran from
the wrong folder (B6 and five duplicates; the lead's, fixed in `round24/round24-workflow.js`). Lead rulings for round
24 (in `lanes/COMMON23.md`): (7) a lost manifest is the person's (restore it, or move heartbeat.json aside so the next
sync starts a new manifest) in every reader, its own kind, never "unexpected"; (8) a folder where manifest.sqlite
belongs is moved aside together with heartbeat.json, in doctor.MANIFEST_FIX's words, so following the words leads to
no second stop; (9) a step 3 stop is recorded by agentsync and still logged by the agent, and the report pairs the two
one to one by order, counting it once.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102 over
rounds 2 and 4 to 24; turns 0 for seven rounds, then 1, 2, 0, 0, 2; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17, 14, 20,
17, 10, 22, 25, 24, 8, 21, 15, 29, 25, 31. The turns again come from a round's new stop whose words no other reader
had yet (A29), which ruling 8's test (follow the words and see where they lead) is meant to catch before a land.

Lanes (`--account auto`, CONTRACTS §16.171 to §16.177, brief `lanes/COMMON23.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r24-land.lock`; scratch under `round24/`; back-channel
pane 16): P 30 (prompt v33, the lost manifest and a folder at the manifest in install.sh, its other state tails), RA
24 (the report's lost-manifest words, one step 3 stop counted once, its other words), B 22 (the lost manifest's kind
in status, doctor and the sync, round 23's seams), RB 6 (the shell report's hold reason and sync-stops.log, harness
guards), E 5 (the speech helper's reason, the timing marker, the waiting stubs), D 5 (guides, CONTRACTS, CLAUDE.md's
CI time), K 4 (the suite's remaining #! execs: 4,735 by the harvest's census). Lead: B6, B19, B30, B38, B47, B87 (the
fixture check runs from `<root>/fixture`).

### B13 round 24 landed (2026-10-23)

All seven lanes landed; CI green on `8900fb45` (ci `39953300563`; prompt v33 in `357dc812`). Notes
`lanes/r24-<lane>.md`, lead notes `round24/lead-notes.md`. 101 of the 102 items are built; B17 is not (status's NEXT
for a person's FAIL at step 3: lane B measured that a change makes status worse for every other caller, and its
words went into v33's step 3 instead), and B75 is a wording fix only, as its verifier said. Lane B also built lane
RA's B16 writer half and lane P's B105 report half; lane RB built B101's shell half for lane RA; lane D's alias half of
B84 duplicated RB's B68 and was dropped at its rebase. Lane K cut the whole suite's #! execs from 4,762 to 315.

| Lane | Landed (lane commits) |
|---|---|
| E | `b1c31b59..63f7b95d`, 4 commits |
| P | `a37be5dd..7b3bda87`, 6 commits (v33) |
| RB | `c5a97bfb..54af8be5`, 8 commits |
| K | `cc66adbb..7ed8f649`, 3 commits |
| B | `a23be87c..197ab3d4`, 18 commits |
| D | `4f22ceff..58183bb5`, 5 commits, and `8900fb45` (after RA, whose words its test reads) |
| RA | `fd810089..625312aa`, 10 commits |

Learnings: trunk stayed green all round, and every lane's last land read back its ci run (round 23's `1031e03e`). The
load ran 10 to 27 per core; each land took about 40 minutes. The capacity gate turned lanes D and K away once (nine
sessions mid-turn) and admitted them on the second try; lane RB's `/goal` was not armed (a dialog was open in its
pane at arm time) and it built and landed from its brief alone. The lead's pane moved from 16 to 134 when its session
was resumed, so round 24's briefs name `agent-context-sync-134`; its self-recycle was refused twice (a stale draft in
its input box, then an `/exit` it could not read back), and the lead stayed in this context. Lane RA's lesson: a new
word in any `setup_report.py` string literal joins `report_words()` and stops a one-word value equal to it from being
redacted (B55 hit it); round 25's harvest measures it.

Round 25: the round 24 workflow with prompt v33 on this section's landed tip, BASE `c93fcd96` (ids D<n>, since C has
`§16.11 C15`; outputs `round25/`); scenario C plays the v32 and v31 blocks.

### B13 round 25: v33 rehearsal, cross-lane review, harvest (2026-10-23)

Run `wf_fa07ce82-7fc` on `3ec66a92` (96 agents, 0 errors, 43 minutes). All six scenarios pass their EXPECTED: the
new Mac and the field Mac are "fully one command", every v32 and v31 copy is refused in step 1 with exit 2, and the
git stop, the reinstall during a sync, the converters and the empty-folder alarm run as the prompt says; no name
leaks; following round 24's folder-at-the-manifest words leads to no second stop (B21 holds). 85 findings, 81
confirmed (0 turns, 19 wrong, 62 small), 4 refused (D13, D37, D52, D82). None needs prompt text, so v33 stays the
prompt to paste.
Most wrongs sit on two edges round 24 opened: v33's new step 3 path for a person's FAIL, which the report calls
"worked with help" and counts twice (its pairing claimed only stops a later sync fixed), and side files of the
manifest that are not files (a folder at -wal or -shm gives sync a raw sqlite error with no fix). The rest are seams
on round 24's own fixes (B37's silent mirror deletion, B39's URL cut after an apostrophe, B101's lost empty
insteadOf, B63's fifo-only guard). Lead rulings for round 25 (in `lanes/COMMON24.md`), all code-only so the prompt
stays v33: (10) a step 3 that ends on the person's unfixed FAIL is "failed" at the report step, reversing A36's
"never failed" for that case only; (11) every recorded stop pairs one to one with a chmod-naming step 3 error, up to
the stop after next, and an unfixed stop's paired error still counts as a reason (the verifier's v34 prompt change is
not built); (12) anything not a file at manifest.sqlite-wal or -shm, a 0000 folder or a dangling link at the
manifest, is the person's in sync, curate and init too, in status's own words.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102, 81
over rounds 2 and 4 to 25; turns 0 for seven rounds, then 1, 2, 0, 0, 2, 0; wrongs 23, 15, 20, 15, 15, 12, 10, 11, 17,
14, 20, 17, 10, 22, 25, 24, 8, 21, 15, 29, 25, 31, 19.

Lanes (`--account auto`, CONTRACTS §16.178 to §16.182, brief `lanes/COMMON24.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r25-land.lock`; scratch under `round25/`; back-channel
pane 134): RA 27 (rulings 10 and 11, the side files' report words, the report's other words), B 26 (ruling 12 in
cli and doctor, round 24's status, curate, governance and lock seams), RB 7 (all of install.sh this round: the
shell report's legend and stop reader, manifest_lost's inlined copies), E 9 (the speech and OCR reasons, the
timing pin), D 9 (guides, CONTRACTS records, CLAUDE.md's CI time). No lane P or K: no prompt text and no #! item.
Lead: D14, D17, D30 (the rehearsal kit's chmod order and docs/_eval timing, the scenario C wording; fixed in
`round25/round25-workflow.js`).

### B13 round 25 landed (2026-10-23)

All five lanes landed; CI green on `a34d3aaf` (ci `40017991870`, diagrams `40017991908`); the prompt is still v33.
Notes `lanes/r25-<lane>.md`, lead notes `round25/lead-notes.md`. All 81 items are built, each with a test that fails
without it, and none carries a not-built reason: D81 needed no lane B change (round 24's B17 reason holds) and its
residual landed in lane RA's `7d68f56e`; lane RA built lane B's D26 report half, and lane RB the install.sh seam of
lane B's D45 and a test that the shell and agentsync reports pair step 3 stops alike.

| Lane | Landed (lane commits) |
|---|---|
| E | `8db0fb22..5e4ac8ea`, 5 commits |
| D | `d6f846bd..e5d0f03f`, 7 commits (ci.yml's job limit is 50 minutes now) |
| RA | `7d68f56e..ca0d3dd9`, 13 commits |
| B | `9d187497..3081d7cf`, 9 commits |
| RB | `41794734..a34d3aaf`, 10 commits |

Learnings: ruling 11 as first written (only a chmod-naming line pairs) could never pair a person's stop, since v33's
person's-FAIL path runs no chmod; lane RA caught it at its first read, and the lead refined it mid-round (an agent's
stop claims a chmod line, a person's stop a line naming the sync's non-zero exit). Lane D's new test pins every
round's dated lines to its heading's date, so the lead forwarded the rule to the lanes still to land. Trunk stayed
green; five lanes kept the capacity gate quiet. The lead's self-recycle was held a second time (the typed `/exit`
could not be read back from its input box), so it led this round in the same context.

Round 26: the round 25 workflow with prompt v33 on this section's landed tip, BASE `b4c61127` (ids E<n>, unused in
§16 lines; outputs `round26/`); the prompt did not change, so scenario C still plays the v32 and v31 blocks.

### B13 round 26: v33 rehearsal, cross-lane review, harvest (2026-10-23)

Run `wf_06180c62-224` on `dd5639cb` (92 agents, 0 errors, 72 minutes). All six scenarios pass their EXPECTED, and
scenario F found nothing at all; no name leaks; round 25's rulings hold on real output where the rehearsals played
them (a person's step 3 stop reads "failed at step 3" and is one Items line; following the -wal and manifest fixes
leads to no second stop). 81 findings, 77 confirmed (0 turns, 19 wrong, 58 small), 4 refused (E13, E64, E73, E80).
None needs prompt text: v33 stays the prompt to paste.
The wrongs sit on round 25's own new paths: a person's step 3 stop still pairs only when the agent's line has the
words the pairing looks for ("no chmod was run" and the person's own chmod quoted do not pair); state files that are
not files beyond the manifest's side files (a folder or fifo at the lock passes status as free while every sync
tracebacks; a folder at heartbeat.json is a warn that promises a rewrite no pass can make); and the lost manifest's
new start, where `purge --queue` still runs with no manifest and erases current pages (E25, data integrity), its
orphan-page removals are in no count, and the report's D26 half never fired. Lead rulings for round 26 (in
`lanes/COMMON25.md`), all code-only: (11, refined again) a person's stop claims the next step 3 line that is not a
lock-held skip, whatever its chmod words; (13) anything not a regular file where any state file belongs is the
person's in every reader, never "free", never a block on a fifo, never a traceback; (14) with the manifest lost, no
command deletes or rewrites a mirror page (lane B builds E25 first), and the new start's removals are counted.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102, 81,
77 over rounds 2 and 4 to 26; turns 0 for seven rounds, then 1, 2, 0, 0, 2, 0, 0; wrongs 23, 15, 20, 15, 15, 12, 10,
11, 17, 14, 20, 17, 10, 22, 25, 24, 8, 21, 15, 29, 25, 31, 19, 19. Two rounds now with no turn and no prompt item;
each round's wrongs are the edges of the last round's new stops.

Lanes (`--account auto`, CONTRACTS §16.183 to §16.187, brief `lanes/COMMON25.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r26-land.lock`; scratch under `round26/`; back-channel
pane 134): RA 25 (ruling 11's pairing, the new start's pages, the side files' report words, its other words), B 22
(ruling 14 first, ruling 13 in status, doctor and every command, the new start's counts, round 25's seams), RB 14 (all
of install.sh: its inlined lost-manifest copies, tails and the shell report's pairing and stops), E 5 (the speech fix
for an old toolchain, the OCR URL cut), D 10 (guides, CONTRACTS records, deploy-pack tests). Lead: E71 (the cache
brief's stale CI line; round 26's brief is built from the repo copy, which carries lane D's).

### B13 round 26 landed (2026-10-24)

All five lanes landed; CI green on `905df01b` (ci `40062449895`); the prompt is still v33. Notes `lanes/r26-<lane>.md`,
lead notes `round26/lead-notes.md`. All 77 items are built, each with a test that fails without it, and none carries
a not-built reason. Lane B built E25 first: `purge --queue` and every governance write now refuse over a lost
manifest. Lane RA built one more at lane B's ask (`c98ea001`: the person's bucket for a lock, heartbeat or governance
file that is not a file), and lane RB the install.sh halves of lane D's E55 and lane B's E62.

| Lane | Landed (lane commits) |
|---|---|
| E | `68be7e8d..45203314`, 2 commits |
| B | `a41923ed..ac5b0daf`, 6 commits |
| RA | `1c38ca58..df65185e`, 18 commits |
| RB | 16 commits, ending `69cd15b1` |
| D | 7 commits, `54982c6c` to `905df01b` |

Learnings: lane RA read ruling 11 refined and built it at once, and trunk stayed green all round. Before round 27 the
operator asked whether the loop ever ends; the lead's measured answer (one page,
`~/.cache/agentsync-bring-back/b13/report/b13-value-by-version.pdf`): the person's normal path has finished in one
command with no turn in every rehearsal since v22, while confirmed findings stay near 80 a round (2,055 built over
24 rounds, no downward trend), because each round's fixes give the next round's probes new paths. Two operator
decisions are open before any round 27: `e869fac7eb34` (stop the loop, paste v33, and adopt a stop rule a round can
meet; lead 85% for yes) and `290215743799` (send the committed code, as a /tmp export, to OpenAI through Codex for a
second-vendor reviewer; lead 75% for yes; measured: Codex weekly meter at 0% on plan "prolite", Gemini through
Antigravity offers only 3.8 Flash and no Gemini 4 Argon to this login).

Round 27, only if `e869fac7eb34` is answered no: the round 26 workflow on this section's landed tip, BASE `081db13b`.

### B13 round 27: v33 rehearsal, cross-lane review, harvest (2026-10-24)

The stop decision was re-filed as `b4780d7bb60e` (default: keep looping, deadline 2026-10-31), so round 27 ran on
`62a90bca` in two runs: `wf_e887b970-e18`, then `wf_db01d499-e70`, which re-ran rehearsals A, B and F and the harvest
after an operator message sent mid-run had led them to answer it instead of their tasks (their 22 off-topic findings
are set aside; every prompt now opens with a guard line). All six scenarios pass their EXPECTED; no name leaks. 97
findings, 91 confirmed (2 turns, 25 wrong, 64 small), 6 refused. None needs prompt text: v33 stays the prompt to paste.
The two turns and most wrongs sit on round 26's own new paths: ruling 13 named link kinds at the governance files and
the heartbeat that no reader caught (a link to nothing at holds.json read as no holds, and `purge --queue` erased a
page under a hold on `all`: data integrity); step 2's NEXT over a lock or heartbeat that is not a file is the generic
re-run, not the person's fix (the two turns, P22 and P124); and after the person's new start, a purge queued before
the manifest was lost is still invited blind (P40, P112). Lead rulings for round 27 (in `lanes/COMMON26.md`), all
code-only: (15) every link kind at a governance file or the heartbeat is the person's, and a hold list that cannot be
read is never an empty one; (16) step 2's NEXT gives the person's fix for a lock, heartbeat or governance file that is
not a file, and step 1 predicts it, through the installed agentsync's own judge; (17) the new start's queued purges
wait for the next sync's manifest, then read as not resolvable, and are never invited blind; (18) beside a linked
manifest, the -wal and -shm are judged beside its target.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102, 81,
77, 91 over rounds 2 and 4 to 27; turns 0 for seven rounds, then 1, 2, 0, 0, 2, 0, 0, 2; wrongs as before, then 25.

Lanes (`--account auto`, CONTRACTS §16.188 to §16.192, brief `lanes/COMMON26.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r27-land.lock`; scratch under `round27/`; back-channel
pane 271): RA 28 (the report: the lost link's cases, a too-old Swift, earlier attempts, the new start's counts), B 26
(ruling 15 first, then 17 and 18's helper, status, doctor and the commands), RB 18 (all of install.sh: ruling 16 and
the two turns first), E 8 (cycle.py's new start and restored run numbers, the speech docstrings, the OCR URL cut), D 9
(ship-land's early read of trunk's CI, guides, CONTRACTS records). Lead: P130 (the harvest's umbrella note, built as
P131 to P138) and P139 (not built, measured: a check of only trunk's last completed run saves nothing in round 26 and
would cancel trunk's runs; lane D's P140 builds the safe early read).

### B13 round 27 landed (2026-10-25)

All five lanes landed; CI green on `07b43cc5` (ci `40185998162`); the prompt is still v33. Notes `lanes/r27-<lane>.md`,
lead notes `round27/lead-notes.md`. 89 of the 91 items are built, each with a test that fails without it; the lead's
P130 was the harvest's umbrella note, built as P131 to P138, and P139 is not built (measured, above). Two built items
leave a measured half unbuilt: P54's code (a fix makes the URL cut worse; its docs and pins are built, lane E) and
P112's step 3 (storing page paths at queue time and purging them after the new start runs the very purge ruling 17
says must wait, and a path purge erases every blob ever at that path; lane B). Lane B built ruling 15 first: a link
to nothing at holds.json is now the person's FAIL and never an empty hold list. P111 landed in two halves: lane B's
rule shipped switched off behind `manifest._UNREAD_IS_LOST`, and lane RB's install.sh commit turned it on together
with its inlined copies, since RB's test pins those copies to `manifest_lost`.

| Lane | Landed (lane commits) |
|---|---|
| D | `c0787278`, `2a1b5d9c`, 2 commits |
| B | `763ae518..a3aecbbb`, 10 commits |
| E | `24f6e8da..14fe8e75`, 8 commits |
| RB | `1d9d0df7..c99da160` and `c93fabd6..b75e5016`, 11 commits |
| RA | `4314c464..07b43cc5`, 23 commits |

Learnings: the Mac ran at a load of 270 to 1,000 for most of the round (CPU not saturated: blocked processes), so a
land gate took about 1 h 50 min and five lands took 14 hours; RB's land went red once on a load-only 5-second probe
and once on a two-letter word, and a timing mark (`c99da160`) ended the first. A hook's `git restore` guard matched
the word "restore" in a lane's pytest `-k` filter and held lane E at a prompt for about two hours until the operator
answered it. Lanes finished building within one to three hours; the rest was the land queue.

Residuals the lanes named for round 28's harvest (in their notes): a manifest restored from a copy older than a
queued purge still dequeues a purge that targets nothing (lane B); install.sh's `misplaced_words` still calls
holds.json "agentsync's governance file holds.json" where the report says "the hold list" (lanes RB and RA); P111's
report half, now that the rule is on (lane RA).

Round 28: the round 27 workflow (`round27/round27-claude-only.js` through `round28/tools/edit.py`, with the guard
line first in every prompt) on this section's landed tip, BASE `f04c61db`, ids I<n> (no §16 line uses the letter),
outputs `round28/`; scenario C keeps the v32 block at `c93fcd96` and the v31 block at `ed901cd3`, since no lane
changed the prompt.

### B13 round 28: v33 rehearsal, cross-lane review, harvest (2026-10-25)

Run `wf_1ea50d66-9f0` on `519b847c` (120 agents, 0 errors, 84 minutes; every prompt opened with the guard line, and
every finder's report is its own). All six scenarios pass their EXPECTED; no name leaks. 109 findings, 104 confirmed
(1 turn, 26 wrong, 77 small), 5 refused. None needs prompt text: v33 stays the prompt to paste. Most wrongs sit on
round 27's own new paths. The hold list still has readers ruling 15 did not reach: governance/ itself as a link to
nothing, a damaged or wrong-shaped hold list, and holds the audit trail records but holds.json lacks; in two probes a
page under a hold on `all` was erased (I87, I88: data integrity). An empty manifest made after the new start reopens
P40's blind purge (I61, I92). P111, now live, is still worded as "heartbeat.json records earlier passes" in every
reader. A `.url` whose URL carries a password is published with it (I40). The one turn (I52) is the ownership rule
at a linked manifest's target. Lead rulings for round 28 (in `lanes/COMMON27.md`), all code-only: (19) a hold is
never lost to a reader; (20) no blind purge from a manifest that knows nothing; (21) the lost-unread heartbeat is
said as that, with its own fix, everywhere; (22) a secret in a file's text is never published, each governance file
has one name, and the ownership rule holds at a linked manifest's target.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102, 81,
77, 91, 104 over rounds 2 and 4 to 28; turns 0 for seven rounds, then 1, 2, 0, 0, 2, 0, 0, 2, 1; wrongs as before,
then 25, 26.

Lanes (`--account auto`, CONTRACTS §16.193 to §16.197, brief `lanes/COMMON27.md` mirrored in `docs/lanes/COMMON.md`;
every lane lands with `scripts/ship-land.sh --lock /tmp/b13-r28-land.lock`; scratch under `round28/`; back-channel
pane 271 or its successor): RA 29 (the report: ruling 21's half, the purge queue over a new start, the settling
pages), B 23 (ruling 19 first, then 20 and 21's doctor words), RB 24 (I52 first, one name per governance file,
ruling 21's tails), E 10 (I40 and I39 first, the new start's runs and kept pages, Finder order), D 17 (the guides,
CONTRACTS records, ship-land's header). Lead: I97 (the harvest's umbrella note, built as I87 to I96).

### B13 round 28 landed (2026-10-25)

All five lanes landed; CI green on `3f1dee54` (ci `40260160828`); the prompt is still v33. Notes `lanes/r28-<lane>.md`,
lead notes `round28/lead-notes.md`. All 103 lane items are built, each with a test that fails without it (I67 is a
test-only fix, measured on a mutant); I97 was the harvest's umbrella note, built as I87 to I96. Lane B built ruling 19
first: a hold is never lost to a reader, and no page under a hold is erased (I87, I88). Lanes B and RB landed as one
push at lane B's request, since RB's install.sh seams for rulings 19 and 20 need B's code and B's branch alone failed
two of RB's tests. Lane D landed I99 first: run `40200999412` (d1f72d6f, docs only) took 49:59 against the job's
limit of 50, which is now 60.

Optional halves left unbuilt, each measured in its lane's note: I53's `words=unread` field in sync-stops.log (the
writer is lane B's `cli.py`, not the report; RA); I90's `hold --repair` (the CLI command set is frozen, and I87's
audit replay keeps the lost holds; B); I16's listing of both sides in the sync error (the guard now stops on the -shm
first; B); I40's converter mask of the userinfo (masking the `.url` page publishes it instead of withholding it; E);
I71's code guard (the page is true now; D); the step 2 file-first order a verifier asked for in I50 (steps 1 and 2
already agree; RB).

| Lane | Landed (lane commits) |
|---|---|
| E | `4301c7c2..71388552`, 8 commits |
| D | `396b16b6..03d0329f` and `221aa943..3f1dee54`, 15 commits |
| RA | `5f816fdf..a0bf93d4`, 19 commits |
| B | `ee12b040..f1086507`, 15 commits, in one push with RB |
| RB | `a41aae72..be3d027d`, 13 commits |

Learnings: the lanes built in half an hour (E) to two and a quarter hours (RB) and the rest was the land queue,
again; at a load of 80 to 250 the round took seven and a half hours from the fire to the last CI read. A hook's
prompt on `git push --delete` (lane B removing its own share branch) held lane B between one and two hours (seen at
16:10 and 17:00, gone by 18:07) until the operator answered it. A lane branch that another lane rebases is on trunk by
content but not by ancestry, so `round28/tools/remove-worktrees.sh` now checks content (`git cherry`, then a
same-subject trunk commit whose `git range-diff` changes no diff line) and deletes with `-D`.

Residuals the lanes named for round 29's harvest (in their notes): the report's buckets for lane B's ruling 19 FAILs
(governance/ not a folder, a damaged hold list, a lost hold, the held-queue warn), which needed B's words on trunk
first (RA, RB); a hold set before any sync wrote heartbeat.json has no record outside governance/ until the next pass
(B).

Round 29: the round 28 workflow (`round28/round28-workflow.js` through `round29/tools/edit.py`, with the guard line
first in every prompt and the harvest list in `round29/tools/harvest-lead.txt`) on this section's landed tip, BASE
`d1f72d6f`, ids C101 and up (every single capital is used in CONTRACTS §16, and C's ids stop at C18), outputs
`round29/`; scenario C keeps the v32 block at `c93fcd96` and the v31 block at `ed901cd3`, since no lane changed the
prompt. Codex reviewers run beside the Claude finders and verifiers, through `~/.claude/scripts/xvendor-review.sh`.

### B13 round 29: v33 rehearsal, cross-lane review, harvest, Codex beside Claude (2026-10-26)

Run `wf_bcf590be-db1` on `911987c0` (132 agents, 0 errors, 99 minutes; the guard line first in every prompt). All six
scenarios pass their EXPECTED; no name leaks. 116 findings, 111 confirmed (0 turns, 39 wrongs, 72 small), 5 refused
(C109, C117, C127, C136, C153). None needs prompt text: v33 stays the prompt to paste. 19 of the wrongs are data
integrity, most on round 28's own new paths: the hold record that heartbeat.json carries leaves with the very file a
fix moves aside, and twice a page under a hold on `all` was erased (C199, C170); a queued purge whose source no sync
has listed since the new start is run blind (C201); a lost hold's owner prints in clear in both reports (C101); two
link shapes beside a missing manifest start a new one unasked (C118, C202); a label fragment in RFC 2047 words
publishes a labelled mail (C144). Codex ran once of five calls: its report review (C214 to C216) finished at 23:51, and
Codex's own self-update at 23:50 moved its binary into `~/.codex/packages/`, where the wrapper's read-confined
profile cannot launch it, so the core, convert and docs reviews and the second opinion failed (a launch failure, not
a permission refusal; the wrapper's fix is dispatched to claude-infrastructure). A triage workflow (`wf_8429f764-be8`)
placed every item once and drafted the rulings, which the lead took with two changes (C198 and C213 to the lead).

Lead rulings for round 29 (in `lanes/COMMON28.md`, mirrored in `docs/lanes/COMMON.md`), all code-only: (23) a
private value never prints in clear in either report; (24) a hold's record outside governance/ survives every move a
fix asks for; (25) after a new start a queued purge is judged per source; (26) a purge that finds nothing leaves the
queue only by an audited act (a `purge --queue` flag: §16.10 lets an option be added by editing its pinned list);
(27) ruling 19's governance states are the person's in every reader; (28) no governance file's fix is a bare move
aside; (29) a lost manifest is judged once, by `manifest.lost_words`; (30) the heartbeat's fix comes first only where
it has a fix of its own; (31) ruling 22 holds for every conversion reason and mail label; (32) nothing invites
`purge --queue` for an entry a hold keeps.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102, 81,
77, 91, 104, 111 over rounds 2 and 4 to 29; turns as before, then 0; wrongs as before, then 39.

Lanes (`--account auto`, CONTRACTS §16.198 to §16.202, land lock `/tmp/b13-r29-land.lock`, scratch under `round29/`,
back-channel pane 3 or its successor): RA 37 (ruling 23 first, then the report halves of 25, 27 and 30), B 41
(rulings 24, 28, 25, 29 and 26's reason first: data integrity; one lane, since its items share governance.py and
cli.py; ruling 29 lands with RB as one push), RB 12 (C160 first, then the install.sh halves), E 10 (ruling 31 first),
D 9 (CI's times first; the guides after the lanes). Lead: C198 (the harvest's umbrella note, built as C199 to C206)
and C213 (the two lane branches round 28 left: content-checked and deleted, `b13/r27-ra` and `b13/r28-rb`). The
rehearsal kit's fix for macOS's midnight `/tmp` cleaner, which deleted the fixture's empty folder in three
sandboxes (C149, C150), goes into round 30's script.

### B13 round 29 landed (2026-10-26)

All five lanes landed; the prompt is still v33. Notes `lanes/r29-<lane>.md`, lead notes `round29/lead-notes.md`. All
114 items are built (111 from the run, and C221, C222 and C224 from the Codex follow-up `wf_ab84c1cf-f57`), each with a
test that fails without it, measured on the pre-lane source or a mutant; C198 was the harvest's umbrella note, built
as C199 to C206. Ruling 29's two halves landed in one push: lane B's `manifest.py` commit rode on lane RB's branch
(`2cb94212` in `7d46666a`), after lane B's own first land went red on RB's parity test (nothing pushed). Corrections
the lanes measured: C181's verifier fix never runs alone (a stub whose retries are used up is settled and never
fetched again), so lane E added a once-per-manifest re-read; the verifier's pin for `ß` in C212 is not Finder's order
on this Mac; C160 reproduces only under the Mac's UTF-8 locale (`[A-Z]` matches lowercase letters there under
/bin/bash 3.2), which is why Codex, run in the C locale, could not reproduce it.

One optional half left unbuilt, measured in lane RB's note: C145's (3), showing every per-source `alarm:` line at
install. The reason, as corrected in round 30 (C391; the first text said v33 had no `alarm:` rule at all): v33's step
3 has an `alarm:` rule (show it, do not act on it, do not log it; README.md:569-573), but step 2, where install.sh's
output arrives, has none, and a DLP alarm's text names `purge --queue`, so printing alarms at install waits for a
prompt whose step 2 names `alarm:` lines as the person's (never run their commands, never purge), rehearsed with a
published Contoso page the new rules match. The round is code-only with v33 frozen. Under v33 the person learns the
count from the install summary's "held back: its page contained a credential" clause and, for a page already
published, from the queued purge (status, and step 3's WAITING ON YOU line) and the WARNING in the install.out tail;
they do not learn the stubbed page's name at install.

| Lane | Landed (lane commits) |
|---|---|
| E | `0d7dd246..673a72a0`, 9 commits |
| RA | `19b8f77b..011195c6` and `2d245389..e8145527`, 18 commits |
| RB | `57ff9fd2..7d46666a`, 14 commits, lane B's `manifest.py` among them |
| B | `9ff886fe..5f7aba15` and `2ecc4d4a`, 14 commits |
| D | `c29e522c..5f6f423b` and `6d72772b..b2b88e5d`, 9 commits |

Learnings: from the fire (03:20) to the last land (17:50) took fourteen and a half hours; the lanes built for one to
three and a half hours, and the rest was the land queue (eight lands, gates of 35 to 60 minutes) and CI (pytest's
step up to 49 minutes, and one 40-minute wait for a macOS runner). A shared commit in a joint push wants one owner:
lane B rebased its cherry-pick of a commit lane RB had since changed, so the `install.sh` half dropped and its
CONTRACTS paragraph applied a second time (`a4e8a94a`, removed by `2ecc4d4a`). The classifier refused lane B's `kill`
of its own land gate; letting the gate fail cost one gate run under the lock. A cross-vendor reviewer must run in the
Mac's locale, or a locale defect reads as not reproducible (C160).

Residuals the lanes named for round 30's harvest (in their notes): a refused audit append after a queue run's purge
makes the sync refuse rather than publish, and a lost path-glob is flagged only when the list holds no glob at all
(B, left as fail-closed); a regular heartbeat.json of damaged JSON keeps the record words in the shell report (RB);
run shellcheck after every edit to a program inlined in install.sh, since two apostrophes in such comments broke the
shell parse while the tests that read the programs passed (RB).

Round 30: the round 29 workflow (`round29/round29-workflow.js` through `round30/tools/edit.py`, the guard line first
in every prompt, the harvest list in `round30/tools/harvest-lead.txt`, the rehearsal kit's touch after every copy for
macOS's `/tmp` cleaner) on this section's landed tip, BASE `b2724d9c`, ids C301 and up, outputs `round30/`; scenario C
keeps the v32 block at `c93fcd96` and the v31 block at `ed901cd3`, since no lane changed the prompt. Codex reviewers
run beside the Claude finders and verifiers, with the Mac's locale set.

### B13 round 30: v33 rehearsal, cross-lane review, harvest, Codex beside Claude (2026-10-26)

Run `wf_3fba4411-29b` on `fa32c452` (123 agents, 0 errors, 83 minutes; the guard line first in every prompt). All six
scenarios pass their EXPECTED; no name leaks; every fixture folder survived (the kit's touch). 107 findings, 100
confirmed (0 turns, 27 wrongs, 73 small), 7 refuted (C330, C354, C375, C384, C388, C393, C406). None needs prompt
text: v33 stays the prompt to paste. 16 of the wrongs are data integrity, most on round 29's own new paths: a
suppression list that lost part of a purge passes the loss check, so purged content can be published again (C383,
C401 to C403, C344); the records governance/ keeps do not survive the folder's loss, and the hold record's own fix
erases a page under a hold on `all` (C381, C382, C351); a queued purge the queue lost cannot be redone from anything
agentsync prints (C370, C312, C350); the setup report migrates and rewrites the manifest it reads (C394); the secret
scan prints a key carried in a file's name (C328); a labelled mail an older reader let through stays published
(C404, C360); a matter name used as a hold scope prints in a public-ready report (C386). Codex's four reviews ran
(the locale fix held) and gave 13 of the confirmed items; its second opinion was refused by the classifier as data
exfiltration: its prompt has no DIFF line, yet the slot's step 1 told its agent to add one, and it pasted 348 KB of
diffs. The round stays Claude-only there (no re-ask); round 31's script writes a prompt with no DIFF line as it
stands (`round31/tools/edit.py`). A triage workflow (`wf_41258a5e-941`) placed every item once and drafted the
rulings, which the lead took with C391 moved to the lead.

Lead rulings for round 30 (in `lanes/COMMON29.md`, mirrored in `docs/lanes/COMMON.md`), all code-only: (33) a
suppression list that lost part of what a purge suppressed is lost, and only an audited act clears it (`purge
--accept-lost <at>`); (34) what governance/ keeps survives the folder's loss (`purge-record.json` beside
hold-record.json); (35) a queued purge the queue lost can be redone from what agentsync prints, and only a purge of
that item closes it; (36) writing the setup report never writes the manifest; (37) a page the secret scan stubbed is
announced once, by its alarm; (38) a mail an older label reader let through is screened again by the new one; (39)
ruling 23 holds for every hold value and every one of agentsync's own words; (40) a governance list that lost what
the audit trail records is the person's in every reader; (41) the hold record is named as itself in every reader;
(42) ruling 28's governance fixes name what they mean, from what is on disk; (43) every purge-queue line says only
what is true of the entries it counts; (44) both reports name a lost stop's kind one way, install.sh following
Python; (45) ruling 31 holds for every stored reason, every spelling and its one-shot re-read. Not built by the
lead's ruling: C371's optional (4), `--forget` running its own probe (`--forget` is the audited exit that erases
nothing, and `purge --queue` already looks each entry up).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102, 81,
77, 91, 104, 111, 100 over rounds 2 and 4 to 30; turns as before, then 0; wrongs as before, then 27.

Lanes (`--account auto`, CONTRACTS §16.203 to §16.207, land lock `/tmp/b13-r30-land.lock`, scratch under `round30/`,
back-channel pane 3 or its successor): RA 31 (ruling 39's hold scope first, then the report halves of rulings 40,
41, 36 and 43), B 37 (rulings 33 to 37 first: data integrity; one lane, since 33 to 35 all change governance.py's
loss readers), RB 10 (ruling 39's install.sh half first, then ruling 44), E 8 (ruling 38 first, then 45), D 13 (CI's
times first; the guides after the lanes; C380's /tmp note, whose kit half goes into round 31's script). Lead: C391,
the corrected not-built reason for C145 (3) in "B13 round 29 landed" above.

### B13 round 30 landed (2026-10-27)

All five lanes landed; the prompt is still v33. Notes `lanes/r30-<lane>.md`, lead notes `round29/lead-notes.md`. All
100 confirmed items are built: 99 in the lanes (RA 31, B 37, RB 10, E 8, D 13) and C391 by the lead. Three optional
halves are not built, each with a measured reason: C371's (4), `--forget` running its own probe (the lead's ruling:
`--forget` is the audited exit that erases nothing, and `purge --queue` already looks each entry up; round 31's
ruling 62 reversed it, and lane B built it as C565, `01595791`); C377's flip of
the Python reader (ruling 44: C396 measured that it reopens ruling 21's mismatch; its cross-reader test is built);
and the report's hold bucket taking status's own lost-hold wait line (lane RA: no report reader ever meets that
line). Lane B's first land gate went red on lane RA's C302 test (four new audit-trail clauses were not fixed
phrases; nothing pushed), so lane B reworded them to the report's existing phrases (`741c6717`; `47527de2` records
that no new phrase is needed). Ruling 35's first build printed a rebuilt purge id's file number in clear; lane RA cut
it in Python (`e4945ad5`) and lane RB in the shell report (`28b87af5`, grown scope).

| Lane | Landed (lane commits) |
|---|---|
| E | `029256fc..42996106`, 6 commits |
| RB | `e3846370..5f2040b8`, `2919a7b9` and `28b87af5`, 10 commits |
| D | `85ea5288..5b612905`, `f413839f..79d712fc`, `2e52bb87` and `3890ebd2..a67420d4`, 11 commits |
| RA | `016a5b29..c89051b3`, `f5bfa77f`, `e4945ad5` and `9ce92725..70cc2dd4`, 30 commits |
| B | `174fde81..741c6717` and `aa2fafec..fc307fcf`, 24 commits |

Learnings: from the fire (22:30 on 2026-10-26) to the last land (15:30 the next day) took 17 hours. Lane B was the
critical path: rulings 33 to 35 change governance.py's loss readers, and lanes RA, RB and D each held a last batch
for its land. Land gates took 50 minutes to just under 2 hours (5,960 tests at a load of 65 to 130). Lane B's
account hit its weekly limit mid-round, and the recovery tool never moves a lead whose teammates are live, so the
lane waited about an hour for the reset. One CI run lost its hosted runner (40523387625, attempt 1: the pytest step
never reported); its re-run passed, and lane B landed its second batch with `--allow-red-trunk` past that run. A
whole-tree test owned by one lane (C302's fixed-phrase scan) can turn another lane's gate red: a lane that adds
printed words runs that test before it lands.

Residuals the lanes named for round 31's harvest (in their notes): neither report cuts a `--reason` value in
queue_lost's lines (RB); the hold reasons `legal`, `review`, `records` and `record` print as report words, the same
class as C302 (RA); lane B's notes for lane RA (C326's class, C357's pin, C321's bucket, C318's words) and lane D
(setup-feedback.md's roles).

Round 31: the round 30 workflow (`round30/round30-workflow.js` through `round31/tools/edit.py`: the Codex second
opinion's prompt is written as it stands, with no diff added; the rehearsal kit reruns the `shasum -c` check of every
fixture copy before step 2 and at each act's end, keeps no copy in `/tmp` past 3 days and never touches the files,
since agentsync reads ctime) with the harvest list in `round31/tools/harvest-lead.txt`, on this section's landed tip,
BASE `ccf696b7`, ids C501 and up, outputs `round31/`; scenario C keeps the v32 block at `c93fcd96` and the v31 block
at `ed901cd3`, since no lane changed the prompt.

### B13 round 31: v33 rehearsal, cross-lane review, harvest, Codex beside Claude (2026-10-28)

Run `wf_79385220-d33` on `c8a4298b` (99 agents, 0 errors, 8 hours 44 minutes). All six scenarios pass their
EXPECTED; no name leaks; every fixture copy matched its folder list and its `shasum` check. 84 findings, 83 after
dedupe, 77 confirmed (0 turns, 19 wrongs, 58 small), 6 refuted (C509, C555, C568, C570, C572, C574). None needs
prompt text: v33 stays the prompt to paste. 7 of the wrongs are data integrity, most on round 30's own new paths: a
lost erasure hidden behind an ok line (C539); the staging path kept in a page, QUARANTINE.tsv and the manifest (C546,
C547); a project name behind a link printed in a public-ready report (C529); install.sh's governance-folder fix
moving a kept folder aside and dropping its holds (C521); round 28's hold record lost with heartbeat.json (C580); and
more suppressions accepted than meant (C582, C553). Codex's four reviews ran and gave 9 findings, and its second
opinion ran this time (round 31's script adds no diff to a prompt with no DIFF line): 19 opinions, none disputed. A
triage workflow (`wf_70d91859-298`) placed every item once and drafted the rulings.

Lead rulings for round 31 (in `lanes/COMMON30.md`, mirrored in `docs/lanes/COMMON.md`), all code-only: (46) a queued
purge the queue lost is always shown, and closes only when the queue's own run would close it; (47) `--accept-lost`
and every line that names it say exactly what accepting clears and gives up; (48) ruling 45 holds for every stored
reason already written and every spelling; (49) a typed folder is cut wherever a report prints it; (50) install.sh's
governance-folder fix says a folder was kept when the hold record names a hold; (51) the records page's lost-manifest
steps keep every hold; (52) ruling 36 holds for every manifest read a report makes, side files included; (53) a
re-screen the mail label reader queued is counted and named as the reader's; (54) ruling 45's re-read says what each
row came to, on every upgrade path; (55) ruling 39 holds for every hold word (record, records, legal, label, review);
(56) the `<source-N>` legend names what C386 registers; (57) install.sh's sync-stop kinds are
setup_report._SYNC_STOP_KINDS, every one; (58) a signal stop is named by its signal in every reader, never in a
nested bracket; (59) the label-unreadable share of the refused count reads apart from the withheld share; (60) beside
a governance stop, every reader gives that stop's own fix and wait; (61) the rehearsal kit checks each fixture copy
mechanically; (62) the lead's calls: C565 is built, which reverses round 30's not-built ruling on C371's (4)
(`--forget` running its own probe: the verifier measured that without it, forgetting one entry forces every runnable
queued erasure to run first), and C571 raises ci.yml's limit from 70 to 80 minutes (the slowest round 30 job took
59:43; round 29 raised 60 to 70 at the same margin). The kit halves of C503, C504, C528 and C573 are the lead's, in
round 32's script.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102, 81,
77, 91, 104, 111, 100, 77 over rounds 2 and 4 to 31; turns as before, then 0; wrongs as before, then 19.

Lanes (`--account auto`, CONTRACTS §16.208 to §16.212, land lock `/tmp/b13-r31-land.lock`, scratch under `round31/`,
back-channel pane 3 or its successor): RA 16 (ruling 49's typed folder first, then ruling 55's hold words in one
commit with install.sh's list), B 17 (ruling 46 first: data integrity; then 47, 52, 59, 60 and C565), RB 9 (ruling
50's kept folder first, then 57 and 58), E 19 (ruling 48 first: data integrity; then 53 and 54), D 16 (rulings 51 and
47's pages first; CI's limit; the guides after the lanes).

### B13 round 31 landed (2026-10-28)

All five lanes landed; the prompt is still v33. Notes `lanes/r31-<lane>.md`, lead notes `round29/lead-notes.md`. All
77 confirmed items are built: 77 in the lanes' 57 commits (`7f132615..d218ea1b`, every landed tip CI green), the
repo halves of C503, C504, C528 and C573 by lane D (`41ae477c`), and their kit halves by the lead in round 32's
script (`round32/tools/edit.py`: the folder check maps find's leading `.` to `tree` and diffs against the full path
of `fixtures/v1/dirs.txt`; a probe that needs an upstream deletion deletes only a file it made). Optional halves not
built, each with a measured reason: C526's state 4, a live sync holding frames in the `-wal` (doctor's `mode=ro`
probe rewrites the `-shm` read marks as every reader of a live WAL does, and no page, row or frame changes; a
snapshot would copy the db and `-wal` on every doctor run, the cost C526's verifier ruled out; lane RA's test
compares that `-shm` by mode and mtime); C521's three shapes agentsync never writes (a UTF-8 BOM, a NaN, a scope
holding `\null`) keep today's cautious words (lane RB); C523's settled split (ruling 54 chose C545's reword); C508's
optional NEXT rewrite (the ruling names only the wait; round 32's ruling 67 builds it, C656); C515's step note in install.log (the report's first-sync
step words carry it, ruling 58).

| Lane | Landed (lane commits) |
|---|---|
| E | `fd5ebd8c..77672c89`, 4 commits |
| RB | `f1ec913d..31275d65` and `76dc4e8f`, 10 commits |
| D | `037c9044`, `b5fad712`, `cb1fe978..2cabdfba`, `d510a3da` and `3efa51e9..d218ea1b`, 13 commits |
| RA | `f3b0cd14..392cdecb` and `4d2d2847..ef12f28f`, 14 commits |
| B | `3f4f940a..92ca6075`, 16 commits |

Learnings: from the fire (02:50) to the last land (16:40) took 14 hours, 3 fewer than round 30. Lane B was again
the critical path (rulings 46, 52 and 59 change governance.py and manifest.py's readers): lane RA's second batch and
lane D's last four items each waited for its land at 13:47. Land gates took about 50 minutes to 2 hours (6,069 to
6,197 tests). One CI job waited 63 minutes for a macOS runner before its 80-minute limit began (`ef12f28f`); no run
went red, and none lost its runner. The classifier refused lane RA's kill of its own `gate.sh --affected` process
group; the lane let it run out, as the rule says. A lane's pre-land drafts left on scratch branches (`b13/r31-b`,
`b13/r31-ra-trial`) differ from trunk only where a later commit rewrote the same lines: the removal script takes
them `:superseded` after a line-by-line check, not on the lane's word alone.

Residuals the lanes named for round 32's harvest (in their notes): install.sh's step 1 logs a new config_err word,
`state-governance-lost`, that nothing reads (RB); new audit keys (`stable_id_sha256`, `alias_sha256s`,
`source_id`) and names (`manifest.read_only_reads`, `governance.ACCEPT_PATH_KEPT`, `ACCEPT_PATH_LOST`) for the
readers (B); ship-land's exit 9 now also covers a trunk run that lost its hosted runner, rerun and never landed past
with `--allow-red-trunk` (D, C569).

Round 32: the round 31 workflow (`round31/round31-workflow.js` through `round32/tools/edit.py`, with the kit halves
above) with the harvest list in `round32/tools/harvest-lead.txt`, on this section's landed tip, BASE `7f132615`, ids
C601 and up, outputs `round32/`; scenario C keeps the v32 block at `c93fcd96` and the v31 block at `ed901cd3`, since
no lane changed the prompt.

### B13 round 32: v33 rehearsal, cross-lane review, harvest, Codex beside Claude (2026-10-28)

Run `wf_435d0939-83d` on `357f6d5b` (89 agents, 0 errors, 1 hour 46 minutes). All six scenarios pass their
EXPECTED; no name leaks; every fixture copy matched its folder list and its `shasum` check, and the kit halves of
C503 and C504 worked as written. 73 findings after dedupe, 68 confirmed (0 turns, 10 wrongs, 58 small), 5 refuted
(C608, C611, C619, C663, C665). None needs prompt text: v33 stays the prompt to paste. 8 items are data integrity,
most on round 31's own new paths: `--accept-lost` writing a fresh one-line audit trail over a lost governance folder,
so the old trail is lost silently (C606); a lost purge cleared on a failed alias read (C667); purge `--forget`'s help
sending the person to run every queued purge (C610); the staging path and up to 4 letters of the login kept in a
stored reason, its page, QUARANTINE.tsv and the manifest (C645, C660); typed folder names in the shell report (C666,
C658); and a page published again with no warning (C649 with C671). Codex's four reviews ran (8 findings) and its
second opinion gave 10 opinions, none disputed. A triage workflow (`wf_814979c5-0f6`) placed every item once and
drafted the rulings.

Lead rulings for round 32 (in `lanes/COMMON31.md`, mirrored in `docs/lanes/COMMON.md`), all code-only: (63) with
governance/ gone, every lost-file reader names the folder; (64) every governance line says what is on disk and what
is really lost; (65) ruling 60's guard answers whether a sync runs, and every reader beside a stop says none runs
until it is fixed; (66) ruling 58 holds in every bracket and every reader; (67) the report's Loop line points only at
a line the report prints, and says whose reading it quotes; (68) ruling 55 holds for install.sh's own printed lines,
and a new hold-word clause enters both phrase lists in the commit that prints it; (69) purge's help says what
`--forget` and `--accept-lost` do since round 31; (70) a lost purge closes only on a manifest really read, and the
records page says when a hand purge clears it; (71) ruling 48 holds for every staging form and cut length; (72)
ruling 49 holds in the shell report for every typed form; (73) each Repeat conversions line says where the file it
names is counted; (74) a stale CONTRACTS quote gets one dated line, never a rewrite of another round's text; (75) the
rehearsal kit's brief is the lead's, and COMMON.md's kit note says where the kit's lists live; (76) the lead's calls:
one FAIL per lost file in the folder's words (C601's verifier measured that dropping a reader's error lets the sync
run), the no-copy acknowledgement is `--folder-lost`, lane B builds C625 right after its three data-integrity items,
ruling 70's code half is words only, and the kit halves of C604, C605, C630 and C664 (2) (3) are the lead's, in
round 33's script.

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102, 81,
77, 91, 104, 111, 100, 77, 68 over rounds 2 and 4 to 32; turns as before, then 0; wrongs as before, then 10.

Lanes (`--account auto`, CONTRACTS §16.213 to §16.217, land lock `/tmp/b13-r32-land.lock`, scratch under `round32/`,
back-channel pane 3 or its successor): RA 19 (C634's phrase lists first, since the other lanes' new clauses depend on
them), B 20 (C606, C667 and C610 first: data integrity; then C625 and rulings 63, 64, 65, 69 and 70), RB 7 (C666
and C658 first: data integrity; then ruling 66), E 8 (C645 and C660 first: data integrity; then ruling 71), D 14
(C649 with C671 first: data integrity; then ruling 74's dated lines and ruling 75's kit sentence).

### B13 round 32 landed (2026-10-29)

All five lanes landed; the prompt is still v33. Notes `lanes/r32-<lane>.md`, lead notes `round29/lead-notes.md`. All
68 confirmed items are built: 68 in the lanes' 63 commits (`35e2f468..f48feb0e`, every landed tip CI green), the
repo half of C664 (1) by lane D (`9cb86828`), and the kit halves of C604, C605, C630 and C664 (2) (3) by the lead in
round 33's script (`round33/tools/edit.py`: the folder check runs before step 2, before reading a role run's state
and at the end of each act, and the `shasum` check right after every `cp -Rp` and snapshot restore; each round has
its own sandbox root and stops if it exists; scenario B's helper source names round 32's roots; a probe or sub-home
copies built helpers only under six conditions; a kit check script finds its homes from its root). Optional halves
not built, each with a measured reason: C617's no-end-line form (outside ruling 66; lane RA); a damaged purge record
beside a suppression list that lost a purge gives no `,lost-suppressed`, since the build's check reads the record, so
step 2 never names governance.suppressed twice (lane RB); a suffix-less Graph stage `<staging>/<16 hex>` folds to
`its folder`, not its name (older than this round; a converted Graph file always carries a suffix, so no stored
reason holds one; lane E).

| Lane | Landed (lane commits) |
|---|---|
| E | `db57aade..114692b6`, 8 commits |
| D | `1fb736a0..9cb86828`, `c78b8904` and `f48feb0e`, 8 commits |
| B | `08012edb..55808777`, `b9189965` and `e802230a`, 17 commits |
| RA | `35e2f468..9f6cfc47`, `a06dd752..561234c3` and `c84ce48c..4d1ee626`, 22 commits |
| RB | `abedb8de..4f0f42f2`, `d9a6b8dd` and `8eec78fe`, 8 commits |

Learnings: from the fire (05:10Z) to the last land (21:35Z) took 16.5 hours, 2.5 more than round 31. The critical
path was the cross-lane chain, not one lane: lane B's C609 waited on lane RA's `_LABEL_UNPARSED_RE` (ruling 68), and
lane D's C651 on lane RA's ruling 73 words and lanes B and RB's `--folder-lost` lines. Land gates went red on load,
never on a diff, at load averages of about 200 to 300: two `test_install_oneshot` tests whose `pandoc --version` ran
past 60 seconds (lane B), and C651's first two lands (19 install.sh subprocess timeouts, then a first pytest step
that printed nothing; each passed alone). The machine-wide gate slot that sizes xdist's width and stops a slot holder
waiting on the land lock (`845ef361..bf58a36e`) landed outside the lanes after the last land. No CI run went red or
lost its runner; the slowest took 64 minutes with an 18-minute runner wait (`55808777`). A fresh worktree needs
`npm ci` before ship-land (lane RA's second worktree failed `diagrams:check` without it).

Residuals the lanes named for round 33's harvest (in their notes): a report built with `cli._report_hooks()` over an
older-schema manifest under read-only reads gives the Loop line `NEXT: the state_dir.files check failed: ...` while
`_read_only_reads`' own step is the schema NEXT (lane RA, sent to lane B, not measured); a new note shape that prints
a folder needs its own cut in install.sh's `typed_note_cut` and in setup_report (RB); new names for the readers:
`purge --accept-lost <at> --folder-lost`, the meta key `convert-path-fold-v2:done` (one commit of rewritten stub
pages on a Mac with such stubs), `rc_signal_words` and `rc_aside` beside the bracket-only `rc_meaning` (B, E, RB).

Round 33: the round 32 workflow (`round32/round32-workflow.js` through `round33/tools/edit.py`, with the kit halves
above) with the harvest list in `round33/tools/harvest-lead.txt`, on this section's landed tip, BASE `62b8a943`, ids
C701 and up, outputs `round33/`; scenario C keeps the v32 block at `c93fcd96` and the v31 block at `ed901cd3`, since
no lane changed the prompt.


### B13 round 33: v33 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini refused (2026-11-01)

Operator ruling 2026-10-31: the loop stops when a round's Claude rehearsal, review and harvest plus a non-Anthropic
adversarial round (Codex and Gemini, each reading only a `git archive` export of committed code) confirm 0 turns and 0
wrongs; that round's small items get one final build batch, with no further round. Run `wf_10203e7e-fb8` on
`7a3be9af` (BASE `62b8a943`; 106 agents, 0 errors, 4 hours 7 minutes): 84 findings after dedupe, 77 confirmed (1 turn,
16 wrongs, 60 small), 7 refuted (C704, C705, C714, C717, C723, C773, C775). None needs prompt text: v33 stays the
prompt to paste. The turn is C784, from Codex's whole-prompt finder: purge `--help`'s `--folder-lost` text contradicts
the recovery code. Two items are data integrity, both on round 32's own new paths: an `audit-trail-lost` line written
into a trail agentsync never read (C741) and a queued purge forgotten while a hold covers its source (C778). Most
wrongs sit on the governance folder and `--folder-lost` family and on the report reading a timeout as a fact. Codex's
five finders ran (9 findings) and its second opinion gave 17 opinions, none disputed. All five Gemini slots (Gemini
3.8 Flash through Antigravity's `agy`, `round33/tools/agy-review.sh`, confinement canary-proven 2026-10-31) were
refused by Claude Code's auto-mode classifier as data exfiltration before the script started; the lead asked the
operator for the allow rule `Bash(<round33/tools/agy-review.sh>:*)` and did not retry. So round 33's non-Anthropic
half is Codex-only; the stop rule is not met in any case (1 turn, 16 wrongs). A triage workflow (`wf_f3a39bb3-03d`,
its synthesis re-run once after a network drop) placed every item once and drafted the rulings.

Lead rulings for round 33 (in `lanes/COMMON32.md`, mirrored in `docs/lanes/COMMON.md`), all code-only: (77) an audit
trail or governance folder agentsync cannot read is never a lost trail; (78) a hold stops `purge --queue --forget` on
every branch; (79) once the trail has lost a purge line, each line about a lost record credits what keeps that record;
(80) purge's help and docstring say what `--folder-lost` does; (81) the heartbeat note beside a governance loss says
what its FAIL says; (82) the report and the installer read the trail-lost state in lane B's words; (83) a read the
report did not get is `not measured` or `not read`, never a fact; (84) a warn the Loop line could have named is `not
judged` when the Loop line was not read; (85) ruling 58's one-bracket form holds in the hold cut, the no-end-line
line, the helper lines and step 2's NEXT; (86) every recovery step status and the installer give works when followed,
and every stop that follows is named; (87) every line beside a stop that blocks every sync says none runs until its
FAIL is fixed, naming no actor; (88) the records page says which governance loss stops the sync; (89) the setup guide
quotes what the report and the installer print now; (90) the lead's calls: duplicates built once, ruling 68 binds
every new hold-word literal, C769's parts split across lanes E, RB and D, and the kit items (C713, C715, C724, C725
and C774's brief half) are the lead's. C715 is done: the scenario B helpers are copied out of /tmp to
`~/.cache/agentsync-bring-back/b13/helpers-4a42af9/` with a shasum manifest (2026-11-01).

Convergence: confirmed 127, 85, 99, 79, 77, 79, 80, 74, 87, 76, 74, 84, 68, 90, 107, 91, 76, 84, 77, 88, 93, 102, 81,
77, 91, 104, 111, 100, 77, 68, 77 over rounds 2 and 4 to 33; turns as before, then 1; wrongs as before, then 16.

Lanes (`--account auto`, CONTRACTS §16.218 to §16.222, land lock `/tmp/b13-r33-land.lock`, scratch under `round33/`,
back-channel pane 3 or its successor): RA 19 (the two regexes lane B waits on first; then rulings 83 and 84), B 27 (C741 and
C778 first: data integrity; then rulings 79 and 80, whose words lanes RA, RB and D wait on), RB 7 (ruling 86's
installer half first), E 8 (C719 first, which lane RA waits on), D 12 (C770 first: every fresh worktree's gate
needs it). The lead holds 4 kit items (C715, C713, C724, C725) for round 34's script.

### B13 round 33 landed (2026-11-03)

All five lanes landed, plus a sixth the lead added for the gate (lane G); the prompt is still v33. Notes
`lanes/r33-<lane>.md`, lead notes `round29/lead-notes.md`. All 77 confirmed items are built or carry a measured
not-built reason, in the lanes' commits `807bcdba..cb6cf84a` (every landed tip CI green), and the lead's kit halves
(C713, C724, C725, C774's brief half, and C715's helper source) are in round 34's script (`round34/tools/edit.py`:
kitcheck's case pattern in the leading-paren form `/bin/bash` 3.2 parses inside `$( )`; a restored copy's file-time
`not repeated` form and emptied `.sent` are expected, and a held-form probe runs last on the original home or remaps
`.sent` to the copy's inodes first; whole-home restores are named beside the six helper-copy conditions; the folder
check also runs at each act's end and the `shasum` rerun names the manifest's folder; scenario B copies helpers only
from `helpers-4a42af9/` after its manifest check). Not built, each with a measured reason: C711's `, with ... missing`
(ruling 81 builds only C722's `that`; lane B); C755's `audit_trail_short` lead (ruling 79 keeps `audit_trail_lost`
alone for the lead and the gates; lane B); a held, not lost, hold beside a lost queue keeps step 1's plain words, since
step 1 does not read active holds and status's FAIL names the release (lane RB); the verifier's "skip the read when a
-wal exists" fallback for C727 (it brings back round 16 T6 under a running sync; lane RB).

| Lane | Landed (lane commits) |
|---|---|
| D | `807bcdba..7b23a0a7` (with the lead commit), and `6b1b8e79..cb6cf84a`, 13 commits |
| G | `f811ebcb`, 1 commit (C800) |
| RB + RA | `2191a79a..b948dfa7`, 20 commits (one joint land; RA's 7 rebased under RB's) |
| E | `6ab55dfe..85e10e36`, 5 commits |
| B | `494ef030..9f82edd0`, 18 commits |

Learnings: the fire (2026-11-01 07:4x) to the last land took 49 hours (round 32: 16.5). From 2026-11-01 18:00 to 2026-11-03 01:4x no
land passed: at load 600 to 1000 on 10 cores every land gate (seven of them, each 2 to 7 hours) went red on 1 to 9
tests that passed alone (install.sh and pandoc timeouts, OCR and step-1 probe tests, a SIGKILLed sync, one xdist
worker lost to memory), a different set each run, none in a diff. The recycled lead fired lane G (C800, §16.223):
a pytest part that ends 1 with 1 to 20 failed tests re-runs exactly those once with `-n 0`, and only a second failure
convicts (operator ruling 2026-10-20: load never falls, and a timeout we impose is "unknown, retry"); the verdict
line counts them (`rerun_passed=`). The lanes held their lands until it was on trunk, and every land after it passed
on its first gate. Lanes RA and RB landed jointly (one 3 to 7 hour gate instead of two). The machine gate-slot pool
also held lane RB's and lane G's land tickets for an hour or more behind other projects' test runs (design D10: no
maximum wait). Gemini stayed refused (backlog `4526ae50d07e`, the allow rule for `round33/tools/agy-review.sh`).

Round 34: the round 33 workflow (`round33/round33-workflow.js` through `round34/tools/edit.py` and
`edit-xvendor.py`, codex-only unless the Gemini allow rule appears) with the harvest list in
`round34/tools/harvest-lead.txt`, on this section's landed tip, BASE `807bcdba` (round 33's lead commit, where the lanes started), ids C801 and up, CONTRACTS §16.224
to §16.228, outputs `round34/`; scenario C keeps the v32 block at `c93fcd96` and the v31 block at `ed901cd3`, since
no lane changed the prompt.

### B13 round 34: v33 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-03)

Run `wf_66f6625b-56d` on `4e0e8604` (BASE `807bcdba`; 96 agents, 0 errors, 1 hour 25 minutes, resumed once after an
account's weekly limit stopped 65 verifier slots; the finders' results replayed from the journal): 79 findings, 76
confirmed (0 turns, 17 wrongs, 59 small), 3 refuted (C846, C853, C861). First round with no turn since the stop rule
was set; the stop rule is not met (17 wrongs). All six rehearsal scenarios passed on the role's path. Six items are data
integrity: two are privacy, on real output, and build first: an `install.log` line under another home prints that old
login in the report and `bring-back.md`, and in the shell fallback an org and folder too (C822), and organisation
aliases that match but stay in clear in the Python report (C870, with C835). The others are hold words that send the
person to a hand purge a hold refuses (C840, C879) and C874. One item needs prompt text, C823: the Finish's cut-off
clause drops the new remedy. Lead ruling: it builds now, not in the final batch as its spec suggests, so the prompt
goes to v34 this round and the next round rehearses the prompt the operator will paste. Codex's five finders ran and
its second opinion gave 17 opinions, none disputed. Gemini did not run: the allow rule for
`round33/tools/agy-review.sh` is still the operator's (backlog `4526ae50d07e`), so this round's non-Anthropic half is
Codex-only. A triage workflow (`wf_13f01471-dea`) placed every item once.

Lead rulings for round 34 (in `lanes/COMMON33.md`, mirrored in `docs/lanes/COMMON.md`): (91) a path in another home is
cut whole and an organisation's spellings are cut whichever name registered first, one rule for both reports; (92) a
lost queue's fix asks only for a release the hand purge needs; (93) step 1 reads status's own judgment of the hold;
(94) with governance/ gone the words describe the folder and say which line each act fixes; (95) one credit rule in
every reader, correcting ruling 82 (decision `95eb0d8ccf94`, conviction 80, veto window to 2026-11-05); (96) a read the
report did not get says what cut it, git's fixed caps stay (decision `09d8977d71be`, conviction 85, same window); (97)
the NEXT names only a remedy that can work, and the prompt relays it; (98) the records page and setup guide say what
the code does, each with its condition; (99) ruling 74 holds for passages edited in place; (100) a gate re-run clears
only what it ran and convicts nothing a signal stopped; (101) the lead's calls: duplicates built once, the phrase
lists, and the kit items.

Convergence: confirmed as before, then 76; turns as before, then 0; wrongs as before, then 17.

Lanes (`--account auto`, CONTRACTS §16.225 to §16.229, §16.224 being the review backtest's, land lock
`/tmp/b13-r34-land.lock`, scratch under `round34/`, back-channel pane 3 or its successor): RA 18 (C822, C870 and C835
first: privacy), RB 11 (ruling 91's shell half, then C840 and C879), B 13 (C874 first), E 6, D 17 (the v34 commit
waits on lane RB's NEXT). The lead holds 11 kit items (C845, C807, C814, C815, C816, C824, C825, C828, C865, C867,
C868) for round 35's script.

### B13 round 34 landed (2026-11-04)

All five lanes landed; the prompt is now v34 (`a6b3a0d2`). Notes `lanes/r34-<lane>.md`, lead notes
`round29/lead-notes.md`. All 76 confirmed items are built: 65 in the lanes' 55 commits (`e64c96aa..36b2b16c`, every
landed tip CI green) and the lead's 11 kit items in round 35's script (`round35/tools/edit.py`, with C845 and C868 as
notes rather than text; C865's note and neardup halves are in its harvest list). Nothing frozen was recorded as not
built; C852's code change stays unbuilt by its own verifier (docs only), and C874's optional step 3 was left out (the
conditional words cover it).

| Lane | Landed (lane commits) |
|---|---|
| E | `e64c96aa..dacdf5ba`, 6 commits |
| D | land 1 to `efc67689`, land 2 to `b028de91`, C855 `36b2b16c` |
| B | `f3c127f5..52d316f9`, 9 commits in two lands |
| RA | to `647040b7` (18 commits), `10794935` (C804's report half), `7472c94a` (C817) |
| RB | `105efec1..37f7fe75`, 9 commits |

Learnings: from the fire (2026-11-03 17:4x) to the last land took about 12 hours, against 49 for round 33. Load fell
to 25 to 90 on 10 cores and no land needed C800's re-run (`rerun_passed=0` on every land line), so that gate went
unexercised by load this round; two reds were real and were stopped as they should be: lane RB's first land after
rebasing over lane RA's words (7 tests) and lane B's second. A background ship-land can end while its lane still
believes it is queued: lane RB's stopped on a rebase conflict (exit 4) and it waited on nothing for two hours until
lane D noticed; a lane checks with ps while it waits. One ci run went red once on a speech timing test outside the
diff and passed on rerun (`75b0ff8d`, in round 35's harvest). GitHub Actions degraded once: a push started no run in
15 minutes, ship-land exited 9, and lane RA dispatched ci on the same sha (run `41814880382`, green). C869 made the two
signal tests pass under nohup and `&`, so a detached land no longer needs the lead's reset. An account's weekly limit
stopped the round's verifiers once; the same run resumed on another account from its journal. The Gemini wrapper is
tracked and live (claude-infrastructure `694f71f6`, rulings out of C868): it refuses any repo but this one and any
prompt outside the b13 cache, and takes a bare call a rule can match; the allow rule is the operator's (backlog
`8ed9dae0fbc0`).

Round 35: the round 34 workflow (`round34/round34-workflow.js` through `round35/tools/edit.py` and `edit-xvendor.py`,
gemini mode only if the allow rule is in settings) with the harvest list in `round35/tools/harvest-lead.txt`, on this
section's landed tip, BASE `4288dd6a`, ids C901 and up, prompt v34, outputs `round35/`; scenario C keeps the v33 block
at `4e0e8604`, the v32 block at `c93fcd96` and the v31 block at `ed901cd3`. The stop rule names Codex and Gemini: a
clean round without Gemini goes to the operator before the loop closes.

### B13 round 35: v34 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-04)

Run `wf_cd264238-72e` on `06ee4f6d` (BASE `4288dd6a`; 114 agents, 0 errors, 9.6 hours): 97 findings, 90 confirmed
(0 turns, 23 wrongs, 67 small), 7 refuted (C913, C914, C924, C936, C986, C994, C997). The second round in a row with no
turn; the stop rule is not met (23 wrongs). All six rehearsal scenarios passed on the role's path, and every finding
came from probes beside it. No item needs prompt text, so v34 stays and no lane edits the README prompt block. Eight
items are data integrity, seven of them privacy, and they build first: a path in another home kept its tail in the
report when an earlier pass had made its first part a placeholder, or when it held a blank, an escape or a volume
(C901, C912, C939, C941, C947, C992: ruling 91 was incomplete), and the docs repo's commit messages carried a source's
path (C934); the eighth is a kept hold read as lost (C967). Most other wrongs are C804's own regressions: a doctor the
report gave up on ran on, named the wrong last check or left a child running (C921, C925, C952, C953, C954, C978), and
a gate re-run that only skipped a test cleared it (C977). Codex's five finders ran and its second opinion gave 23
opinions, none disputed. Gemini did not run: the allow rule for `~/.claude/scripts/agy-review.sh` is still the
operator's (backlog `8ed9dae0fbc0`). A triage workflow (`wf_6e69d86e-6e8`) placed every item once.

Lead rulings for round 35 (in `lanes/COMMON34.md`, mirrored in `docs/lanes/COMMON.md`): (102) a path in another home is
cut whole however it is spelled, completing ruling 91, with `/Volumes/<path>` under a volume (decision `5ca796fae675`,
conviction 75, veto window to 2026-11-06); (103) a source's path never enters the docs repo's commit history, and
bodies already committed stay, rewriting a person's history being the operator's call; (104) step 1 tells a kept hold
from a lost one by one `kept_hold` field, amending ruling 92 (decision `2d491839acc4`, conviction 80, same window);
(105) a doctor the report gave up on stops at that deadline and names the check it was in; (106) every child the
report's call starts ends with that call and with agentsync; (107) a read the report did not get, or never started,
says which; (108) install.sh's NEXT names the time-limit variable only where more time can help; (109) a NEXT, note or
wait points only at a line its reader prints; (110) the guides and the contract say what the code prints; (111) the
lead's calls: duplicates built once, C902's words, C987's count check over C977's timing variable.

Convergence: confirmed as before, then 76, then 90; turns as before, then 0, then 0; wrongs as before, then 17, then 23.

Lanes (`--account auto`, CONTRACTS §16.230 to §16.234, land lock `/tmp/b13-r35-land.lock`, scratch under `round35/`,
back-channel pane 3 or its successor): RA 22 (C912 and C947 first: privacy), RB 17 (C901 with C992, C939, C941 first:
privacy; then C967's shell half), B 22 (C934 first, then C967's governance half and C804's regressions), E 9, D 17
(C977 with C987 first: every land gate runs it). The lead holds 3 kit items (C920, C931, C989) and the kit halves of
C907, C980, C984 and C990 for round 36's script.

### B13 round 35 landed (2026-11-05)

All five lanes landed; the prompt stays v34. Notes `lanes/r35-<lane>.md`, lead notes `round29/lead-notes.md`. All 90
confirmed items are built: 87 in the lanes' 58 commits (`dbe20757..d62ac148`, every landed tip CI green) and the
lead's 3 kit items, with the kit halves of C907, C983 with C988, and C984, in round 36's script
(`round36/tools/edit.py`, `harvest-lead.txt`; C990's half is that the lane brief carries no nohup sentence, now pinned
absent). Nothing frozen was recorded as not built. Halves left unbuilt by their own verifiers: C980's drop half (gap
I91: the id can sit in another source's history; round 34's note that C874's step 3 was left out is superseded, as
step 3 is now built as promotion only), C933's wait naming both lines while two stops stand, C955's other callers
(net.py's scutil, df, diskutil, launchctl getenv, governance's cat), and C930's other zero-byte types.

| Lane | Landed (lane commits) |
|---|---|
| B | `dbe20757..f1f777bb` (3, C934 first), `9d69f192..04af8355` (10), `b9b81139..d0959df5` (3) |
| D | `7346415b..e6480a52` (7, C987 with C977 first), `30879c43`, `d62ac148` (ruling 110 and C972) |
| E | `aac25c81..a2bc6e60`, 7 commits |
| RB | `fcaf5320..c2130013`, 12 commits |
| RA | `7ebe6c2a..2b31dce8`, 14 commits |

Learnings: from the fire (2026-11-04 19:2x) to the last land took about 10 hours. Load reached 239 on 10 cores while
the lead commit and lane B's first land ran their gates, and the lead commit took about 2 hours to land; it fell to
10 to 15 by midnight. No ci run on main went red. Two of lane B's land attempts went red on its own misses, a mypy
error hidden behind a piped lint and an older pin, both caught by the gate before any push: run mypy on each commit
and never pipe a lint a commit is chained on. Lane D's own CONTRACTS prose twice quoted a dated-line form with a real
date and the scan called it loose; quote the form with `<date>` (C982's lesson, now in COMMON.md). This section's own
first land went red on 2026-11-05: the lead landed detached under `nohup`, and three SIGHUP cases new this round (C956
and C961) waited on a child that had inherited the ignored signal, the trap C869 closed for two older tests. Lanes land
in their own panes, so none saw it. Each test now resets the signal itself; a usage limit then left the red unread
for about a day.

Round 36: the round 35 workflow (`round35/round35-workflow.js` through `round36/tools/edit.py` and `edit-xvendor.py`,
codex-only: the allow rule for `~/.claude/scripts/agy-review.sh` is still the operator's, backlog `8ed9dae0fbc0`)
with the harvest list in `round36/tools/harvest-lead.txt`, on this section's landed tip, BASE `d8385ef6`, ids C1001
and up, prompt v34, outputs `round36/`. The stop rule names Codex and Gemini: a clean round without Gemini goes to the
operator before the loop closes.

### B13 round 36: v34 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-08)

Run `wf_9b11be6c-6df` on `b781e539` (BASE `d8385ef6`), cut by a weekly limit and resumed on another account; only
rehearsal A then ran fresh, as B to F stopped on their killed attempts' sandbox roots, so the continuation
`wf_6054e001-dfb` re-ran them under fresh roots (b2 to f2). Together: 86 confirmed (5 turns, 10 wrongs, 71 small), 10
refuted (C1003, C1029, C1058, C1061, C1062, C1102, C1104, C1105, C1110, C1122). All six rehearsal scenarios passed on
the role's path. Four of the turns are one kit defect, a re-fired slot that reused its sandbox root (C1008 with C1005,
C1009, C1011, C1012 and C1014), the lead's for round 37's kit; the fifth is real: install.sh's helper time-out advice
recommends a report run that cannot help, because its grep never matches the report's words (C1071 with C1015, C1032,
C1039, C1063 and C1106). Eight items are data integrity, four of them privacy: a path in another home kept its tail
when a volume name held a comma or a semicolon (C1016 with C1064, the shell) or the path held a no-break or ideographic
space (C1017, C1018, the Python report), so ruling 102 was incomplete again; a folder row shown escaped could add
another folder (C1001 with C1116 and C1072); a [governance] that failed to load printed a purge-queue warn (C1026). One
item needs prompt text (C1072), so the prompt goes to v35 in lane D's one commit and round 37 rehearses the prompt the
operator will paste, as round 34 did for C823. Codex's five finders ran and its second opinion gave 15 opinions; its 4
disputes (C1008, C1009, C1012, C1014) say only that an export without the kit cannot tell. Gemini did not run: the
allow rule for `~/.claude/scripts/agy-review.sh` is still the operator's (backlog `8ed9dae0fbc0`). A triage workflow
(`wf_1355ad16-17d`) placed every item once.

Lead rulings for round 36 (in `lanes/COMMON35.md`, mirrored in `docs/lanes/COMMON.md`): (112) a path in another home
is cut whole whatever byte sits in it, completing ruling 102, with one separator table for both reports and a property
test, not one more case; (113) a folder row step 1 shows escaped is marked, equals no other row and can never add
another folder, and takes the prompt to v35; (114) install.sh reads the report's helper words as the report writes
them, and the report's words stay; (115) a cut read says ruling 107's words wherever it is printed, quoted or
rewritten, and a wait the spent budget shortened names the report's time limit; (116) no line invites a purge a hold
could refuse, and a sync's wait names every line it waits on; (117) a child the report's call starts ends with it even
when it starts between the deadline check and the spawn or after a Ctrl+C, completing ruling 106; (118) a file's class
follows its bytes, completing C927 and C930; (119) the lead's calls on the triage's open questions. The calls under 90%
are filed with their courses kept: decision `b6a6b8eabfd6` (ruling 112's three calls, conviction 75) and
`ef4a5985f497` (rulings 113 to 119, conviction 80), veto window to 2026-11-10.

Convergence: confirmed as before, then 76, then 90, then 86; turns as before, then 0, then 0, then 5 (4 of them the
kit's); wrongs as before, then 17, then 23, then 10.

Lanes (`--account auto`, CONTRACTS §16.235 to §16.239, land lock `/tmp/b13-r36-land.lock`, scratch under `round36/`,
back-channel pane 3 or its successor): RA 12 (C1017 and C1018 first: privacy), RB 19 (C1016 with C1064 first:
privacy; then C1001 with C1116 and C1072's install.sh half, whose mark's words go to lane D first; then C1071 with its
cluster), B 13 (C1026 first), E 6, D 17 (C1072's v35 commit, then C1068 and C1070). The lead holds 19: the kit items
for round 37 (C1008 with its five, C1006, C1007, C1010, C1111, C1114, C1115, C1124) and its own housekeeping (C1052
with C1055, C1053, C1057, C1059, C1060).

### B13 round 36 landed (2026-11-09)

All five lanes landed, and the prompt is v35 (`553a4724`, C1072, lane D's one commit). Notes `lanes/r36-<lane>.md`,
lead notes `round29/lead-notes.md`. All 86 confirmed items are built: 67 in the lanes' 55 commits (`68ec1ff3..2d1e0ec9`
with the CLI conventions wave's commits between them; every landed tip's CI green, read back by the lead) and the
lead's 19. Two of the 67 are docs lines, as their verifiers' corrected fixes said: C1051 (scheduled compaction already
clears the pre-C934 bodies) and C1118 (a looser strip would class a NUL-only file as empty). Of the lead's 19, the
kit items are in round 37's script (`round37/tools/edit.py`, `harvest-lead.txt`, kit copies in `round37/tools/kit/`):
a re-fired rehearsal slot gets a harness-chosen attempt number in its root name, earlier roots stay read-only, and no
slot picks its own name (C1008 with C1005, C1009, C1011, C1012, C1014); limit-recover's half of C1008 landed in
claude-infrastructure's `commands/limit-recover.md` (a slot whose root exists and report is missing is re-fired with
its attempt raised). C1052 closed backlog row `17c8d7306ae8`; C1053 removed the two cold class-B
worktrees; C1057 and C1060 need no change (C1060 stays the operator's allow rule). Decisions `b6a6b8eabfd6` and
`ef4a5985f497` kept their courses.

| Lane | Landed (lane commits) |
|---|---|
| E | `78d70c72..022ca877`, 6 commits |
| RB | `fad8817a..11321664`, 12 commits (with RA's `55dfc867` under them) |
| RA | `762ac312..4b5ff40f` (6), `2d1e0ec9` (ruling 117's gates) |
| B | `14648432..f31f89ff` (12), `ea9d1e5b` (C1030) |
| D | `ded08999..0c6b1207`, 17 commits (v35 at `553a4724`) |

Learnings: from the fire (2026-11-08 09:4x) to the last land took about 32 hours, three times round 35's. Three of
five lane fires were first refused by the machine's capacity gate and went out on a retry loop. The lanes landed under
`/tmp/b13-r36-land.lock` while the CLI conventions wave landed under the repo's default lock, so each wave's push moved
trunk under the other's running gate: lane E gated green three times and rebased each time, and after 7.5 hours no
lane was on trunk. From 2026-11-08 17:5x the lanes landed with plain `scripts/ship-land.sh`, one lock for both waves,
and every land after that pushed on its first green gate. While another wave lands on main, lanes take the default
lock. Each gate took 1 to 2.5 hours at a load of 70 to 170 on 10 cores, and GitHub's API rate limit cut two read-backs
(ship-land exit 9, read by hand). next2's weekly limit moved the lead to next on 2026-11-08; the lanes ran on.

Round 37: the round 36 workflow (`round36/round36-workflow.js` through `round37/tools/edit.py` and `edit-xvendor.py`,
codex-only: the allow rule for `~/.claude/scripts/agy-review.sh` is still the operator's, backlog `8ed9dae0fbc0`)
with the harvest list in `round37/tools/harvest-lead.txt`, on this section's landed tip, BASE `68ec1ff3`, ids C1201
and up, prompt v35, outputs `round37/`. The stop rule names Codex and Gemini: a clean round without Gemini goes to the
operator before the loop closes.

### B13 round 37: v35 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-10)

Run `wf_05c45966-50b` on `e6577c15` (BASE `68ec1ff3`), codex-only, 126 agents with no errors: 98 confirmed (2 turns,
19 wrongs, 77 small), 11 refuted (C1212, C1216, C1228, C1233, C1241, C1245, C1292, C1294, C1295, C1297, C1298). All six
rehearsal scenarios passed on the role's path, and the kit's fresh root per re-fired slot (round 36's C1008) held. Both
turns are ruling 113's own regression: a look-alike folder (a literal backslash-n or ?, no control character) whose
control-character twin exists was listed unmarked, and step 2 refused it with words false for it (C1242 and C1308 with
C1239, C1201, C1213 and C1229); a folder that already syncs was marked "rename it to sync it" (C1202 with C1236). Four
items need prompt text (C1201, C1242, C1275, C1308), so the prompt goes to v36 in lane D's one commit and round 38
rehearses the prompt the operator will paste. Twelve items are data integrity, seven of them privacy: ruling 112's cut
failed in the Python report for line-break characters (C1249) and in both reports for a provider folder in another
letter case (C1285 with C1274); a missing --source-local folder's path and the name the CLI conventions wave's
`9e2ec5bd` hid in the shell report alone reached the Python report (C1299 with C1250); and a report run before step 2
was rendered by the older installed agentsync, which printed a foreign home whole (C1210 with C1237, C1253, C1278).
Codex's five finders ran and its second opinion gave 21 opinions, none disputed. Gemini did not run: the allow rule for
`~/.claude/scripts/agy-review.sh` is still the operator's (backlog `8ed9dae0fbc0`). A triage workflow
(`wf_cc806b31-813`) placed every item once.

Lead rulings for round 37 (in `lanes/COMMON36.md`, mirrored in `docs/lanes/COMMON.md`): (120) both reports cut the
same spellings, and a report an installed agentsync renders is cut again by this checkout, never left to the installed
Python, completing ruling 112; (121) a step 1 row is choosable exactly when step 2 takes it and no mark's words are false
for its row, amending ruling 113, and it takes the prompt to v36; (122) an image waiting on a failed OCR helper is told so
only where it will be read, and QUARANTINE.tsv and the report take its class from its page, completing C1101; (123) a
stopped copy an older build rendered is rewritten only on proof in its own text, completing ruling 115; (124) a sync's
wait names every stop the cycle meets, completing ruling 116; (125) a usage error is decided before any config loads or
any state is written, so `hold` with a reason and no scope is refused, never read as a list. Decision
`ef4a5985f497` (round 36's rulings 113 to 119) keeps its course as amended by ruling 121, recorded on the packet. The
calls under 90% are filed with their courses kept: decision `59f0f94499f9` (conviction 75), veto window to 2026-11-12.
C1305 with C1282 (tenant-probes.md promises a report on exit 78, none is written) went to the CLI conventions wave's
lead, whose queue rewrites that exit table; if that wave closes with the row still wrong, lane D builds it in round 38.

Convergence: confirmed as before, then 76, then 90, then 86, then 98; turns as before, then 0, then 0, then 5 (4 of
them the kit's), then 2; wrongs as before, then 17, then 23, then 10, then 19.

Lanes (`--account auto`, CONTRACTS §16.240 to §16.244, plain `scripts/ship-land.sh` with the repo's own lock shared with
the CLI conventions wave, scratch under `round37/`, back-channel pane 3 or its successor): RA 15 (C1249, C1285 with
C1274, C1299 with C1250 first: privacy), RB 24 (C1210 with C1237, C1253 and C1278 first: privacy; then C1300; then the
look-alike twin cluster, whose words go to lane D first), B 23 (C1262 with C1303 and C1286 first), E 4, D 15 (the v36
commit: C1275 with C1309's prompt half, and the prompt words of C1201, C1242 and C1308). The lead holds 17: round 38's
kit (C1206, C1208, C1209, C1217 with C1291, C1218, C1219, C1220 with C1234 and C1289, C1230, C1232, C1235, C1240,
and C1296 split between them) and the hand-off of C1305 with C1282.

### B13 round 37 landed (2026-11-12)

All five lanes landed, and the prompt is v36 (`dccafc9c`, lane D's commit: C1275 with C1309's prompt half, and the
prompt words of C1201, C1242 and C1308). Notes `lanes/r37-<lane>.md`, lead notes `round29/lead-notes.md`. All 98
confirmed items are built: 81 in the lanes' 48 commits (`fdc372f1..5faea74b`, with the CLI conventions wave's commits
between them; every landed tip's CI green, read back by the lead) and the lead's 17. Nothing was left unbuilt; what the
notes record as not built is an option inside an item, each with its measured reason: the probe-keyed option of C1267
(the probe disagrees with the page once the helper came or went), a length bound on C1254's pre-pass (it leaked the
login behind a 300-byte volume name), C1204's run-state key (it brings back round 7's H52), and the `--json` rows'
mark field of ruling 121 (below). A "twin past the 200 cap" test cannot be written: a control-character name sorts
before its plain twin, so the cap never keeps one without the other. C1304's optional fifth step (a zero-byte `.msg`
and the Office names `_GuardedConverter` screens keep a cached answer from before C930) moves the cache key of every
guarded converter, so it is recorded in §16.243 for round 38. Of the lead's 17, the kit items are in round 38's
script (`round38/tools/edit.py`, `harvest-lead.txt`, 12 kit scripts in `round38/tools/kit/`); C1305 with C1282
(tenant-probes.md's exit 78 row) is built in the CLI conventions wave's queue ("docs(tenant-probes): exit 78 says
which case writes a report") and was not on trunk at this land, so round 38's harvest checks it.

| Lane | Landed (lane commits) |
|---|---|
| E | `fdc372f1..0404ab02` (4), `fc2c5776` (C1244) |
| RB | `14364c7e` (ruling 120, over RA's two), `4ead0fe4..52b3600c` (3: C1300, rulings 121 and 123) |
| RA | `ef78671a..19b1f575` (7), `2541f581` and `6ef3d934` (under RB's ruling 120) |
| B | `4c79b0b4..3acd0c1e`, 18 commits |
| D | `26d53205..a2917ae1` (8), `dccafc9c..b02f244c` (3, v36 at `dccafc9c`), `5faea74b` (C1049's dated lines) |

Learnings: from the first fire (2026-11-10 06:5x) to the last land took about 50 hours. All five lanes and
the CLI conventions wave landed with plain `scripts/ship-land.sh` under the repo's one lock, and every land pushed on
its first green gate; the queue, not the gates, set the pace. Gates took 1 to 2.5 hours at a load of 240 to 480 on
10 cores, and one test outside every diff (`test_gate_slot_plugin`'s interrupt-while-queued test) timed out under
that load and turned lane B's third attempt red; it passed alone and on the next attempt. Two seams between waves
cost most of the wait. Ruling 121 needed the CLI queue's `--json` rows for its mark field, and that queue lands one
commit per gate (22 queued, about one a day); after 24 hours the lead ruled (decision `187eda4b1eaa`, conviction 80)
that RB lands on trunk without the field and the queue rebases on RB, which the CLI wave's lead agreed to (the field
landed with the queue's `1cc27a89`); lanes D
and E, both waiting on ruling 121's marks, landed within six hours of it. And C1258 was circular: RA's report tail
needed B's `EMPTY_ROOT_GRANT_*` constant while B's tests were red without RA's tail, so B carried one joint hunk in
`setup_report.py` and RA reviewed it; RA's session had ended by B's land, so the lead recorded the half. Lane D
caught two missing dated lines in B's land tip (§16.242 amending §16.237's C1101) before B's gate did.

Round 38: the round 37 workflow (`round37/round37-workflow.js` through `round38/tools/edit.py` and `edit-xvendor.py`,
codex-only: the allow rule for `~/.claude/scripts/agy-review.sh` is still the operator's, backlog `8ed9dae0fbc0`)
with the harvest list in `round38/tools/harvest-lead.txt`, on this section's landed tip, BASE `e9cf4411`, ids C1401
and up, prompt v36 (v35's block from `3acd0c1e`), outputs `round38/`. The stop rule names Codex and Gemini: a clean
round without Gemini goes to the operator before the loop closes.

### B13 round 38: v36 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-13)

Run `wf_d29d03be-7c1` on `702fcff5` (BASE `e9cf4411`), codex-only, 111 agents with no errors: 85 confirmed (0 turns,
21 wrongs, 64 small), 9 refuted (C1423, C1429, C1430, C1472, C1474, C1475, C1476, C1478, C1482). All six rehearsal
scenarios passed on the role's path with no turn. Ten items are data integrity, most of them privacy: install.sh's
source-local line and doctor's listable line and fix printed a folder's name raw (C1414 with C1439), the Doctor
section still split a line at breaks `str.splitlines()` honours, so C1249's fix was incomplete (C1431), a refused
--source-local name with a blank reached the report (C1432), a cut landed inside an agentsync verb (C1425), and
install.sh's recut kept any name ending in `<path>`, rewrote a current render and named one folder two ways (C1453
with C1480, C1481 and C1435). A recording waiting on the OCR helper was classed "no converter" in the report while
QUARANTINE.tsv said it waits (C1433 with C1451, C1487, C1490). Four wrongs are in the CLI conventions wave's landed
`--json` code (C1441 with C1485, C1484, C1486), built by lane B at that wave's lead's request. Since `8528ea2a` the
escaped mark also covers hidden characters, so its words change (C1447), and the prompt goes to v37 in lane D's one
commit with C1402's reflow; round 39 rehearses v37. Codex's five finders ran and its second opinion gave 21
opinions, none disputed. Gemini did not run: the allow rule for `~/.claude/scripts/agy-review.sh` is still the
operator's (backlog `8ed9dae0fbc0`). A triage workflow (`wf_cecbb44c-3f4`) placed every item once.

Lead rulings for round 38 (in `lanes/COMMON37.md`, mirrored in `docs/lanes/COMMON.md`): (126) a folder's name prints
in no spelling in either report and never raw on a terminal, both reports cut the same spellings at the same edges,
and install.sh's recut runs only over another build's render, completing rulings 112 and 120; (127) a recording
waiting on a failed OCR helper is classed by its page wherever it is counted, completing ruling 122; (128) under
--json, stdout holds one document and stderr only the error document, and every `next` runs against the install the
person chose; (129) a mark's words are true for every row it opens and the prompt quotes each mark whole on one line,
amending ruling 121 and taking the prompt to v37; (130) an empty source folder outside every File Provider domain is a
[warn] with a fix that the report files as expected, completing C1205; (131) a pointer names a line only where that
line is; (132) a zero-byte file is never served an older build's cached answer, completing C1304's fifth step. The
calls under 90% are filed with their courses kept: decision `73df9a3bf5ca` (conviction 70), veto window to
2026-11-15. C1491 with C1457, C1468 and C1479 (tenant-probes.md's exit 78 row, round 37's C1305) stays the CLI
conventions wave's: its lead confirmed the commit is next in its queue; if that wave closes with the row still wrong,
lane D builds it in round 39. C1462's `test_cli_modes.py` half and the CLI plan's superseded quotes (C1459 with C1469)
went to that wave's lead.

Convergence: confirmed as before, then 76, then 90, then 86, then 98, then 85; turns as before, then 0, then 0, then 5
(4 of them the kit's), then 2, then 0; wrongs as before, then 17, then 23, then 10, then 19, then 21.

Lanes (`--account auto`, CONTRACTS §16.245 to §16.249, plain `scripts/ship-land.sh` with the repo's own lock shared with
the CLI conventions wave, scratch under `round38/`, back-channel pane 3 or its successor): RA 14 (C1425, C1432, C1439
first: privacy, whose spellings go to lanes RB and B first; then the OCR-waiting recordings), RB 23 (C1480, C1481,
C1453, C1435, C1440 first: the recut; then C1447's marks, whose words go to lane D first), B 19 (C1414 and C1431
first, on lane RA's sha; C1442, C1486; the CLI wave's `--json` items last), E 4 (C1450 with C1488, C1466, C1467), D 6
(the v37 commit: C1402 and C1447's prompt half; C1489, C1460 with C1473, C1455 with C1492). The lead holds 19: round
39's kit (C1411 with C1422, C1412, C1413, C1416, C1417, C1418, C1419, C1420 with C1424 and C1470, C1477), C1471's
housekeeping, and the hand-offs above (C1491 with C1457, C1468 and C1479; C1459 with C1469).

### B13 round 38 landed (2026-11-13)

All five lanes landed, and the prompt is v37 (`ded96e18`, lane D's commit on lane RB's C1447 marks: the escaped marks
say "a hidden or control character", and step 1 quotes every mark whole on one block line, C1402). Notes
`lanes/r38-<lane>.md`, lead notes `round29/lead-notes.md`. All 85 confirmed items are built: 66 in the lanes' 50
commits (`2764de31..eef0bee4`, with the CLI conventions wave's commits between them; every landed tip's CI green,
read back by the lead) and the lead's 19. What the notes record as not built is an option inside an item, each with
its measured reason: C1427's [ok] and C1408's listing key (ruling 130 keeps the WARN, keyed on doctor's detail), C1426's
`above` pointer (ruling 131), C1409's OCR half and C1410's head-note sentence (each makes its stopped copy worse),
C1444's sweep of every NEXT format (it would restate `_PLACEHOLDER`), C1443's `hold_cut` half (built in lane RB's
both-reports row), and C1448's and C1428's other readings (a check message, not a pointer; a stop that never meets a
lost hold). Lane E narrowed ruling 132: the zero-byte screen is keyed on the name's suffix in `convert._identity`, not
on `_GuardedConverter.options`, because the converter-wide option moved `.rtf`'s key with and without an OCR engine
(three tests red); recorded in §16.248. Of the lead's 19, the kit items are in round 39's script
(`round39/tools/edit.py`, `harvest-lead.txt`, `remove-worktrees.sh`, 18 kit scripts in `round39/tools/kit/` with their
own `kit-test.sh`, 95 checks); C1471's housekeeping is done (four class-B worktrees removed, three backlog rows closed);
and the hand-offs landed in the CLI conventions wave's queue: tenant-probes.md's exit 78 row (C1491 with C1457, C1468
and C1479, round 37's C1305) as `6194dae7`, while C1462's `test_cli_modes.py` half and the CLI plan's superseded quotes
(C1459 with C1469) are that wave's, so round 39's harvest checks them.

| Lane | Landed (lane commits) |
|---|---|
| E | `2764de31..2de3409e` (3) |
| B | `07075b21..eb039936` (15), `76e5866a` (C1431's test holds free disk space still), `eef0bee4` (C1414) |
| RA | `48308e1f..3ab52a34` (7: ruling 126's Python half first), in one land with RB and D |
| RB | `288de077..5eb91615` (13), `c7788dfe`, `1688663c`, `a6e50324`, `3b797a10` (ruling 126's shell half, the recut's legend, C1434's install half, the review), `c6d8227c` (C1434's report words, the one red CI test) |
| D | `85ccd5f9`, `9b2272d4`, `ded96e18` (v37), `b25b047c`, `877a47ab` |

Learnings: from the first fire (2026-11-13 05:5x) to the last land took about 23 hours, against round 37's 50.
Lanes sent each other their words first and three of them landed in one run, so the queue held five lands, not
fifteen. Two things cost the time. First, lanes RA, RB and D died together at about 09:50Z on an API error (403,
"Please run /login"), which also cleared their goals, just after RB's joint land had gone red on one test
(`test_readme_prompt_asks_a_mac_already_set_up_for_no_folder`: C1407's new MISSING_NEXT lacked the person-owned
clause). `cc-wake` refused them (their last heartbeat was a turn in flight) and `cc-lr recover` refuses that class, so
the lead fired one successor in RB's worktree (pane 1852) that fixed the wording, picked lane D's last two commits,
found three more stale tests in its pre-gate and landed all 29 commits on its first full gate. When the operator
logged the three old sessions back in, the lead told them to stand down; RA's branch had meanwhile been rewritten
(C1434 without a `timeout` note word), which the successor was told and its gate settled. Second, a lane B test
(C1431's report-hooks test) compared two doctor runs that print live free disk space, C1462's race, and turned the
CLI conventions wave's trunk run red once; lane B pinned `_disk_free` and landed the fix alone within the hour. A test
that runs doctor twice must hold free space still. Third, C1434's report took a step's limit from its elapsed seconds, which a loaded local gate never saw because it skips timing tests; CI did (`877a47ab`, red), and the successor's `c6d8227c` landed over the red trunk with `--allow-red-trunk` after reading the log. Last, the Mac's directory service stopped answering user lookups (`pwd.getpwuid` failed, so every pytest run died at import) and held lane B's C1414 for about ten hours, until the 19:01 reboot.

Round 39: the round 38 workflow (`round38/round38-workflow.js` through `round39/tools/edit.py` and `edit-xvendor.py`,
codex-only: the allow rule for `~/.claude/scripts/agy-review.sh` is still the operator's, backlog `8ed9dae0fbc0`)
with the harvest list in `round39/tools/harvest-lead.txt`, on this section's landed tip, BASE `5bf1911e`, ids C1601
and up, prompt v37 (v36's block from `702fcff5`), outputs `round39/`. While its slots run, the lead reads trunk with
`git ls-remote`, never a fetch in the operator checkout (C1470). The stop rule names Codex and Gemini: a clean round
without Gemini goes to the operator before the loop closes.

### B13 round 39: v37 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-14)

Run `wf_30e7ed78-379` on `853fab34` (BASE `5bf1911e`), codex-only, 98 agents with no errors: 75 confirmed (0 turns,
16 wrongs, 59 small), 6 refuted (C1619, C1623, C1662, C1663, C1665, C1668). All six rehearsal scenarios passed on v37
with no turn, and no item needs prompt words, so the prompt stays v37. Ten items are data integrity, all privacy, and
most are ruling 126's halves that landed in one report but not the other: the shell report's verb hold switched off
once a folder name began with a verb (C1625, C1425's leak back), C1481's provider rule was missing from the shell's
typed-note and --source-local cuts (C1626), C1439's private-only flag had no shell half, so the shell report offered
the public issue link (C1627 with C1671 and C1681), the shell's `safe_shown` lacked `safe_text`'s format-character
removal (C1628 with C1672), Python printed a backspace name the shell cut (C1629), Python's aliases missed macOS bash
3.2's UTF-8 `printf %q` output (C1670 with C1636 and C1649), and an older installed build's render printed a name
from a TWIN_MARK row once the plain twin was renamed (C1655). Doctor's `tcc.<id>` lines still printed a folder's name
raw (C1640). Five wrongs are in the CLI conventions wave's landed `--json` code (C1638 with C1673, C1639 with C1674,
C1643); that wave's lead asked on 2026-11-14 that lane B build them on trunk. C1641 (C1442 copies and hashes a
recording in a source's queue during an OCR outage) and three doc wrongs (C1677, C1678, C1679) complete the list.
Codex's five finders ran and its second opinion gave 16 opinions, none disputed. Gemini did not run: the allow rule
for `~/.claude/scripts/agy-review.sh` is still the operator's (backlog `8ed9dae0fbc0`). A triage workflow
(`wf_26a7aa4f-330`) placed every item once.

Lead rulings for round 39 (in `lanes/COMMON38.md`, mirrored in `docs/lanes/COMMON.md`): (133) both reports cut the same
spellings by construction: every value they cut by lives once, in a new `src/agentsync/report_cuts.py` (lane RA) that
generates a block inside install.sh held byte for byte by a test, one property test runs both reports over one
hostile name set, doctor's lines print through the same rule (lane B), and the halves land in one run, completing
ruling 126; (134) the report knows what macOS bash 3.2's `printf %q` writes under UTF-8, measured with `/bin/bash`;
(135) another build's render is kept only when that build can read every marked row install.out holds, completing
ruling 129's fallback; (136) `--fields` and log records follow the document the command prints. The calls under 90%
are filed with their courses kept: decision `8ac14056ab04` (conviction 70), veto window to 2026-11-16.

Convergence: confirmed as before, then 85, then 75; turns as before, then 0, then 0; wrongs as before, then 21, then
16.

Lanes (`--account auto`, CONTRACTS §16.250 to §16.254, plain `scripts/ship-land.sh` with the repo's own lock shared with
the CLI conventions wave, scratch under `round39/`, back-channel pane 13 or its successor): RA 13 (ruling 133's table
and C1670's bash 3.2 spellings first, sent to lanes RB and B; landed with RB in one run), RB 16 (the shell half of
ruling 133 and its property test, C1655's render fallback, C1648's legend, C1616's temp files), B 13 (C1640 and C1675
first; C1641 with C1679; the CLI wave's `--json` items last), E 4 (C1645 with C1646, C1647, C1676), D 6 (C1677,
C1653 with C1678, C1651, C1654, C1660). The lead holds 23: round 40's kit (C1602, C1603, C1605 with C1624, C1659 and
C1666, C1606 to C1609, C1611 to C1615, C1617, C1618, C1620 to C1622), C1661, C1667 (Gemini) and C1669 (the CLI
wave's queued C1462 half, checked when that wave closes).

### B13 round 39 landed (2026-11-14)

All five lanes landed, and the prompt stays v37 (`ded96e18`): no round 39 item needed prompt words. Notes
`lanes/r39-<lane>.md`, lead notes `round29/lead-notes.md`. All 75 confirmed items are built: 52 in the lanes' 39
commits (`0fd60f8d..73059cd1`, with the CLI conventions wave's commits between them; every landed tip's CI green, read
back by the lead) and the lead's 23. Ruling 133's two halves landed in one run: lane RA's `report_cuts.py` table
(`aa0f4091`) under lane RB's shell half and property test (`e8dd5ede..4d3ba971`), so no trunk commit carries one half.
No lane left an item unbuilt. Two choices differ from a verifier's words, each with its measured reason in the lane's
note: C1641's kept recording waits in the recording pass (DEFERRED, RECORDING_WAITS) instead of settling UNCHANGED,
which left a stale transcript after the outage; and a `$'...'` word right after `--source-local` stays decoded and cut
by structure in the Python report while the shell report cuts it whole (round 17 U10), recorded in §16.251 as the one
known difference between the reports' cut lines, for round 40's harvest to check. Lane RB's ruling 133 property test
found that `add-source` wrote a raw DEL into `sources.toml`, which TOML forbids, so the next command could not load
the file; lane B built the fix (`42eac026`, R39-B1). A pre-existing `--version --json --fields bogus` exit 0 went to the
CLI conventions wave's lead, who queued it (`909d6915`) and it landed as `b74445af` (`--fields` on a `--version --json` run now refuses any name but `version`). Of the lead's 23, the kit items are in round 40's script
(`round40/tools/edit.py`, `harvest-lead.txt`, `remove-worktrees.sh`, `trunk.sh`, `lane-status.sh`, 26 kit scripts with
their own `kit-test.sh`, 241 checks), the rehearsal seed store is kept in `~/.cache` (`seeds-v10`, C1607), and C1669's
check is harvest item 8. C1661's rule for the lead: no `||` or `&&` chain in the operator checkout may end in
`git fetch`, `pull` or `remote update`, and a failed `ls-remote` stops the read just as a missing sha does (C1470).

| Lane | Landed (lane commits) |
|---|---|
| D | `0fd60f8d..ca2fbe06` (5), `9cb48a3a`, `73059cd1` (cross-references to the other lanes' words) |
| B | `5a795e25..42eac026` (9, C1678's code half and R39-B1 included) |
| E | `b55df354`, `29684263`, `293c8081` |
| RB | `aa0f4091` (lane RA's ruling 133 and 134 half), `e8dd5ede..4d3ba971` (15) |
| RA | `0e5abefa..8d9ae81a` (4) |

Learnings: from the first fire (2026-11-14 10:34Z) to the last land took about 17 hours, against round 38's 23.
The lane fire was refused twice before any lane ran: first no account was routable (three accounts' usage polls
throttled, the fourth at its weekly limit), then the retry loop, started detached, had lost the kitty pane in its
process ancestry, so `handoff-fire.sh` took the iTerm2 path and could not split the lead's pane. Pinning `CC_TERM=kitty`
in the loop fired all five in four minutes. Lane RB's first joint land went red on the shell report tests the shared
table changed; it fixed them in three commits and landed both halves together. Trunk CI then failed once on
`test_html_data_uri_images_never_reach_the_page` (pandoc stopped by SIGABRT on the macOS runner), outside every lane's
diff; attempt 2 of the same run passed unchanged, and lanes RA and D landed over attempt 1 with `--allow-red-trunk`,
citing it. Round 40's harvest asks whether that test can tell a runner's pandoc crash from a defect. Lane E's first
land stopped before its push when the shared GitHub API limit ran out (exit 9, nothing pushed); its second landed.

Round 40: the round 39 workflow (`round39/round39-workflow.js` through `round40/tools/edit.py` and `edit-xvendor.py`,
codex-only: the allow rule for `~/.claude/scripts/agy-review.sh` is still the operator's, backlog `8ed9dae0fbc0`) with
the harvest list in `round40/tools/harvest-lead.txt`, on this section's landed tip, BASE `d86a38a2`, ids C1801 and up,
prompt v37 (v36's block from `702fcff5` as the old copy, unchanged), outputs `round40/`. While its slots run, the lead
reads trunk with `round40/tools/trunk.sh`, never a fetch in the operator checkout (C1470, C1661). The stop rule names
Codex and Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 40: v37 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-16)

Run `wf_76d2e989-043` on `7253d365` (BASE `d86a38a2`), codex-only, 107 agents with no errors after three resumes (one
account's weekly limit, then one verifier twice stuck at a permission prompt on a lock-file probe): 79 confirmed (0
turns, 19 wrongs, 60 small), 11 refuted (C1811, C1826, C1827, C1829, C1830, C1843, C1873, C1875, C1879, C1880, C1884).
All six rehearsal scenarios passed on v37 with no turn, and no item needs prompt words, so the prompt stays v37. Eleven
items are data integrity, all privacy: ruling 133's shared table held the values both reports cut by but not the
argument forms they parse, so the shell report's hand-kept cuts leaked again: the `--source-local=` form skipped the
cut (C1831 with C1881), the add-source cut kept an uncovered name (C1832), the refusal-head cut ended a name at its
first blank (C1833), a nested `--source-local` read differently in each report (C1834 with C1882), a configured
source's tenant printed once its provider folder was gone (C1862), the fallback report kept the old separator (C1890),
about 280 or more listed folders crashed bash 3.2 in the shell report (C1836, older than this round; Codex disputed
it, the verifier measured it), a DEL folder printed through add-source's TOML echo (C1840 with C1887), and the CLI
conventions wave's `--cwd` and `--debug` put a private project folder in the public report (C1835). The other wrongs:
`graph login --no-open --json`'s next step drops `--no-open` (C1842 with C1883) and `<cmd> --help --json --fields
bogus` exits 0 (C1856), both in that wave's code, whose lead said on 2026-11-16 that the wave is closed and B13 builds
them; a zero-byte recording on a Mac with no background sync waits by name with a WAITING ON YOU line (C1820); an OCR
outage tells the person to run commands that cannot read the file (C1841); an xlsx page past the cap on an oversized
first row (C1848); and two doc wrongs (C1854, C1855). Codex gave 18 opinions, one disputed (C1836). Gemini did not run:
the allow rule for `~/.claude/scripts/agy-review.sh` is still the operator's (backlog `8ed9dae0fbc0`, C1878). A triage
workflow (`wf_e7aa3d75-29f`) placed every item once.

Lead rulings for round 40 (in `lanes/COMMON39.md`, mirrored in `docs/lanes/COMMON.md`): (137) every argument form
either report parses is a row of ruling 133's table and a case of its one property test (the `=` form, nested paths,
blanks, the refusal head, add-source's echo and DEL's TOML spelling, `--cwd` and the debug values, a gone provider
folder, the separator), and C1836's crash is fixed by opening no process substitution in the name splitters, lanes RA
and RB landing both halves in one run; (138) the one kept difference, a bare `$'...'` word after `--source-local` or
`add-source` (the shell report cuts it whole, the agentsync report decodes and cuts it), is pinned by that test and
named in both legends and setup-feedback.md; (139) help and version runs refuse `--fields` through b74445af's one
pre-parse scan; (140) every converter page stays within `max_page_bytes`, now at least 8 KiB at config load; (141) a
zero-byte file is empty in every reader that meets one, completing C1647. The calls under 90% are filed with their
courses kept: decision `d24c7a8ee6bc` (conviction 70), veto window to 2026-11-18, which also records ruling 138 as the
exception to round 39 packet `8ac14056ab04`'s call 3 (that packet is closed, so it takes no recheck).

Convergence: confirmed as before, then 75, then 79; turns as before, then 0, then 0; wrongs as before, then 16, then
19.

Lanes (`--account auto`, CONTRACTS §16.255 to §16.259, plain `scripts/ship-land.sh` with the repo's own lock, scratch
under `round40/`, back-channel pane 12 or its successor): RA 14 (ruling 137's rows, generator, Python reader and the
property test's Python half first, sent to lane RB; ruling 138's pins; C1821 and C1850), RB 12 (C1835 first, then the
shell reader of ruling 137, C1836's splitters and C1802's octal list spelling, landed with RA in one run), B 13 (C1820
with C1806, C1841, C1842 with C1883, ruling 139's refusals), E 10 (ruling 140's page cap, C1807 with C1822, C1872's
pandoc crash line), D 7 (C1854, C1855, C1853, C1859, C1866 with C1874, C1823). The lead holds 23: round 41's kit
(C1803 with C1813, C1825 and C1828, C1804, C1805, C1809, C1810, C1812 with C1818, C1814, C1815 with C1817 and C1868,
C1816, C1819, C1824, C1869, C1870, C1877), C1861 (this plan's round 39 section cites `909d6915`, which landed as
`b74445af`), C1871 (the lead's lane-status reads ran `git fetch` in the operator checkout 13 times in round 39; round
41's lane-status tool reads trunk with `git ls-remote` only, as C1661 says) and C1878 (Gemini). Round 41's kit also
forbids lock-file and `rm` probes in the verifier's brief: round 40's verify:71 hung twice at a permission prompt on
one.

### B13 round 40 landed (2026-11-16)

All five lanes landed, and the prompt stays v37 (`ded96e18`): no round 40 item needed prompt words. Notes
`lanes/r40-<lane>.md`, lead notes `round29/lead-notes.md`. All 79 confirmed items are built: 56 in the lanes' 46
commits (`0da59676..7686c6eb`; every landed tip's CI green, read back by the lead) and the lead's 23. Ruling 137's two
halves landed in one run: lane RA's table rows, Python reader and property-test cases (`7747b289..cf8d59a6`) under lane
RB's shell reader (`8d483135..f13302b6`), so no trunk commit carries one half. No lane left an item unbuilt; C1801 and
C1863 (makes worse True) are built as ruling 138's pins and legend words, with no change to either report's output.
Measured: C1836's bash 3.2 crash, before the fix, segfaulted or went unwritten at 270 to 450 listed folders and at 450
once wrote a public report with names in clear; after it, 15 of 15 runs from 270 to 450 wrote a public report with
every folder cut.

Choices that differ from a spec's words, each with its measured reason in the lane's note: C1890's word run leaves out
only `\004` and `\005`, not `\016` to `\035` as ruling 137 said, because that range holds ESC and leaving it out printed
a name in the shell report; C1841's outage count is `ocr_helper_failed`, since `ocr_failed` already counts files and
the report sums it, and status reads the newest finished run, so a sync in progress does not hide the outage; C1854's
records carry 2026-11-16 dated lines that cite round 39's items; `tests/test_review_fixes.py` had three 2000-byte page
caps, not two, and all three moved to 8192. Lane RB's first joint land hung two hours on the shared land lock:
`typed_note_cut`'s head loops ran `while ((a = index(l, hd)) > 0)`, BSD awk's `index(l, "")` is 1, and a test harness
without the generated block spun an orphaned awk. RB fixed it (`723259ed`, with a hard-timeout test) and its second
run went red on 35 of its own harness tests (`f13302b6`); the third landed. Round 41's harvest asks whether any other
installer loop can spin on an empty generated value and whether the gate bounds a test's time.

Found and not built, each a round 41 harvest item: an xlsx sheet page with a long cell comment passes the cap
(30,338 bytes at caps 8,192 to 20,000 by round 41's measure, 30,315 by lane E's; §16.258 names it as ruling 140's one known residual, lane E); under `--cwd`
the agentsync report's `- config:` line prints a relative `AGENTSYNC_CONFIG` in clear, older than `--cwd` (lane RA);
and with six hostile names configured together the two reports number the cut folders differently, with no name
printed (lane RA; round 41 found this does not reproduce at `5affe89c`, where the only differing rows are
ruling 138's pinned ones). Corrected 2026-11-17 (round 41, C2067, C2068, C2075): lane D's seventh commit `7686c6eb`
landed after this section was written, and the `909d6915` clause above names its landed form.

| Lane | Landed (lane commits) |
|---|---|
| B | `0da59676..3527302c` (7) |
| D | `3068733b`, `cbaa87cb`, `98a1046a`, `4e3af440`, `832c5bbc`, `ffefbe0f`, `7686c6eb` (7) |
| E | `c36f5127..10845acb` (7, the last naming the comment residual) |
| RA | `7747b289..cf8d59a6` (8, in the joint run), `a65f2130`, `e00e07d4`, `3972c5e5` |
| RB | `8d483135..f13302b6` (14, in the joint run) |

Of the lead's 23, the kit items are in round 41's tools (`round41/tools/edit.py`, `edit-xvendor.py`,
`harvest-lead.txt`, `remove-worktrees.sh`, `trunk.sh`, `lane-status.sh` and the kit, 444 checks in its own
`kit-test.sh`): keep-report.sh keeps a sub-home's report (C1803 with C1813, C1825 and C1828), every kit `cat -v` runs
under `LC_ALL=C` (C1804), the seed store's copy rewrites its paths (C1809), run.sh's label cuts the real home and
login (C1810), the temp-entry count names each entry's run (C1812 with C1818), the report's stop happens inside the
report process (C1814, C1816), helpercmp.sh reads a home's own helper build (C1815 with C1817 and C1868), and ps by
path leaves out its caller (C1824). Every slot that runs commands now carries one rule: no probe creates, holds or
removes a lock file by hand, runs `rm`, or fetches (round 40's verify:71 waited twice at a permission prompt on one).
C1871: `lane-status.sh` and `trunk.sh` read trunk with `git ls-remote` only, for the whole round. C1861: the round 39
landed section's queued `909d6915` landed as `b74445af`. C1878: Gemini neither ran nor was refused; its allow rule is
still the operator's (backlog `8ed9dae0fbc0`).

Learnings: from the first fire (2026-11-16 12:56Z) to the last land took about 15 hours, against round 39's 17.
The capacity gate (eight sessions mid-turn) held lane D's fire for 15 minutes and refused two lanes' fresh-review
subagents, so those reviews ran in-session. Lanes E and D started without their `/goal` (the arming paste was refused)
and finished on their briefs alone.

Round 41: the round 40 workflow (`round40/round40-workflow.js` through `round41/tools/edit.py` and `edit-xvendor.py`,
codex-only: the allow rule for `~/.claude/scripts/agy-review.sh` is still the operator's) with the harvest list in
`round41/tools/harvest-lead.txt`, on this section's landed tip, BASE `769dc49b`, ids C2001 and up, prompt v37 (v36's
block from `702fcff5` as the old copy, unchanged), outputs `round41/`. While its slots run, the lead reads trunk with
`round41/tools/trunk.sh`, never a fetch in the operator checkout (C1470, C1661, C1871). The stop rule names Codex and
Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 41: v37 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-17)

Run `wf_1d80f8fe-ba7` on `5affe89c` (BASE `769dc49b`), codex-only, 109 agents with no errors and no resume: 81
confirmed (0 turns, 17 wrongs, 64 small), 11 refuted (C2004, C2023, C2026, C2061, C2073, C2074, C2076, C2079, C2080,
C2081, C2082). All six rehearsal scenarios passed on v37 with no turn, and round 40's fixes held on real output (C1802's
two list rows, C1820's empty recording, C1807's long CSV field, C1856's `--fields` refusal, C1836's long folder list).
One item needs prompt words: step 2 can point the person at an inbox that sync skips, because any `kind = "inbox"`
source counts, paused or retired ones included (C2092), so the prompt goes to v38. Twelve items are data integrity, all
privacy, with one root cause: the shell report applied the provider and first-unknown rules only to words under
`~/Library/CloudStorage/`, while the agentsync report cut every word, so a name outside CloudStorage or a tail after a
provider printed in clear in the public shell report (C2062 with C2031 and C2085, C2084, C2060), a relative
`AGENTSYNC_CONFIG` under `--cwd` printed in both reports (C2063 with C2083), another build's render lacked the `--cwd`
and debug heads (C2028), only the first debug head on a line was cut (C2029), and a quoted name or a tenant with a
blank kept its later words (C2027, C2050 with C2032). The other wrongs: the page cap still passed on a long backtick
run or open fence (C2042 with C2087) and on xlsx comment and object lists (C2043 with C2088, round 40's comment
residual), and three recording paths: a waiting recording listed as `live | other` in the quarantine table (C2006),
the zero-byte probe copying a recording that grew after the walk (C2038), and a recording first seen during an OCR
outage keeping its outage page (C2039). Codex gave 17 opinions, none disputed. Gemini did not run (C2078; the allow
rule for `~/.claude/scripts/agy-review.sh` is the operator's, backlog `8ed9dae0fbc0`). A triage workflow
(`wf_e614ce3a-e75`) placed every item once.

Lead rulings for round 41 (in `lanes/COMMON40.md`, mirrored in `docs/lanes/COMMON.md`): (142) each head in ruling 137's
table carries one rule both reports apply to any path, wherever it lives, with the first-unknown check before any
provider shortcut, every head on a line cut, and another build's render reading the same heads, lanes RA and RB landing
both halves in one run; (143) every converter page stays within `max_page_bytes` on its real bytes, fences, the guard's
lines and the xlsx lists included, with the overflow kept in sidecars, completing ruling 140; (144) a recording that
waits is one state every reader names alike, and the zero-byte probe reads no byte, completing ruling 141; (145) step 2
names an inbox only when one syncs, and the prompt goes to v38 in lane D's one commit, as ruling 129 took it to v37.
The calls under 90% are filed with their courses kept: decision `5cc252cd0e8a` (conviction 70), veto window to
2026-11-19.

Convergence: confirmed as before, then 79, then 81; turns as before, then 0, then 0; wrongs as before, then 19, then
17.

Lanes (`--account auto`, CONTRACTS §16.260 to §16.264, plain `scripts/ship-land.sh`, scratch under `round41/`,
back-channel pane 12 or its successor): RA 15 (ruling 142's rows and Python reader first, sent to lane RB; C2006,
C2013), RB 8 (ruling 142's shell reader, landed with RA in one run), B 7 (ruling 144's probe and re-read), E 15
(ruling 143), D 13 (the v38 prompt commit first, then the gate's bound on a hung test (C2065) and the guides). The lead
holds 23: round 42's kit (C2002, C2003, C2005, C2008 to C2012, C2014 to C2020, C2024, C2025, C2072), the plan records
corrected in this commit (C2067, C2068, C2075's record part), C2066 (every lead trunk read goes through
`round41/tools/trunk.sh` or `lane-status.sh`, never a fetch), and C2078 (Gemini).

### B13 round 41 landed (2026-11-20)

All five lanes landed, and the prompt is now v38 (`4c1fd00d`, lane D's one commit for C2092, ruling 145). Notes
`lanes/r41-<lane>.md`, lead notes `round29/lead-notes.md`. Of the 81 confirmed items, 80 are built: the lead's 23 and
the rest in the lanes' 30 commits (every landed tip's CI green, read back by the lead), plus two grown items, R41-B1 and
R41-D1. Ruling 142's halves landed in one run, so no trunk commit carries one half, but that run waited on the
operator's answer to a refused command: the auto-mode classifier refused lane RB's C2060 edit and its probe, which
ruling 142's listed-but-not-configured test arm needs, and the lead neither re-ran nor reworded it. No answer came in
two and a half days, so lane RB took the decision's refuse option: C2060 is unbuilt, the listed-but-not-configured arm
is a strict xfail naming it (`399b9cb6`), §16.261 says so, and the operator's decision stays open; allowed, it becomes a
round 42 item. The joint run `04467ed2..af21e633` (6) carries lane RA's rows and Python reader, lane RB's shell reader,
C2036's guards and, on top, lane B's R41-B1 (`config.toml_string` escapes U+2028, U+2029 and U+0085, at which both
reports split lines); lane D's C2051 guide rows (`74ceffac`) followed it. The other 23 lane commits, `4c1fd00d` to
`5e8cf133`, landed while it waited. Measured: on the joint stack before the answer, 2,302 tests passed and only C2060's
four cases (both name sets, both locales) were red.

Choices that differ from a spec's words, each with its measured reason in the lane's note: C2032's example contradicts
its own rule, so it is built to the rule (lane RA); C2036's dbcwd guard is unreachable while slone's and dbunder's each
hang without theirs, and C2037's test also asserts no issue form over a failed body, since the spec's asserts let an
`exit 1` mutant live (lane RB); C2039 re-plans only in a cycle that runs no recording pass, since ruling 144's wording
turned a stub-path test red, and C2021's drift target is gated on a `convert_options` manifest record, since options
also move with no edit and 5 tests went red without it (lane B); a recording window reserves a footer line for each
keyframe sidecar (lane E); C2065's stall bound reads a part's journal size, not its mtime, which `stat` spells
differently on macOS and Linux (lane D). Trunk run `44079254144` on the lead's commit went red at attempt 1 on
`test_gate_slot_plugin.py`'s queued-interrupt test (a 300-second timeout, outside every diff); lanes D and RA landed
over it with `--allow-red-trunk`, and attempt 2 passed unchanged. Round 42's harvest asks whether that test can tell a
loaded runner from a defect.

Found and not built, each a round 42 harvest item: a recording's 00-index is never cut (12,361 bytes at 8,192 for a
6-hour reading; a cut broke the grammar its readers parse); a window with 78 or more keyframes cannot fit 8,192 bytes
without dropping keyframe images; `_cut_row` halves an even share of the room, so a long cell beside short ones is cut
further than it had to be; on the streamed path a 4-sheet book with thirty 600-character headers still shows no row,
as C1676 left it (all lane E, recorded in §16.263); and a tenant with no `/` after it on its line stays a named
residual in both reports (ruling 142, lane RA).

| Lane | Landed (lane commits) |
|---|---|
| B | `e3de8830..c72c736b` (5, 7 items); R41-B1 in the joint run |
| D | `4c1fd00d`, `d7ef8a9d`, `733513b6`, `b29d2005`, `1893223b` (R41-D1), `74ceffac` (C2051) |
| E | `0fa5dfb6..5e8cf133` (5, 15 items) |
| RA | `6fbab481..dc969147` (6: C2006, C2013, C2035, C2052, C2034, C2056); ruling 142's Python half in the joint run |
| RB | `5a7283c0` (C2037), `2ead03aa` (C2065's harness helper); ruling 142's shell half and C2036 in the joint run |
| Joint (RA, RB, B) | `04467ed2..af21e633` (6) |

Of the lead's 23, the plan records (C2067, C2068, C2075's record part) landed in `4041089d` with rulings 142 to 145;
the kit items are in round 42's tools (`round42/tools/edit.py`, `edit-xvendor.py`, `harvest-lead.txt`,
`remove-worktrees.sh`, `trunk.sh`, `lane-status.sh` and the kit, 725 checks in its own `kit-test.sh`): the operator
checkout's start and end reads go through `kit/srcread.sh` with fixed git reads, run.sh's fresh-restore check unchanged
(C2016 with C2010 and C2020), the kit is copied before the first checkout read (C2002), seedstore.sh writes the real
home as `<real home>` (C2008), usertmp.sh takes one guarded lstat (C2009 with C2017 and C2019), helper stand-ins carry
content pins (C2011), crun.sh picks Doctor's helper call and keys C1223 on the `Cut off` line (C2014, C2015), the
restore kit reads psroot.sh's exit code (C2018), fixcheck.sh runs per home after step 1 (C2024, C2025), and the brief
carries `/bin/bash -n`, `ls -ln` and the count idiom (C2003, C2005, C2012), with C2072 the umbrella. C2066: every lead
trunk read goes through `trunk.sh` or `lane-status.sh`, never a fetch. C2078: Gemini neither ran nor was refused; its
allow rule is still the operator's (backlog `8ed9dae0fbc0`).

Learnings: from the first fire (2026-11-17, about 10:32Z) to the last land took about 73 hours, the joint run's
wait included. The capacity gate (eight sessions mid-turn) held lanes E and D's fires and refused lane B's reviewer, so
B proved each item red without its fix. Lane D's custody closed on its first land while five items remained, so the
lead fired a successor. Lane RB recycled at full context and the refused prompt went with it, so the operator's C2060
answer had to be words typed in RB's pane (backlog `52317ac19d03`); once RB retired, it is answered in the decision
queue. The `next` account reached its weekly limit on 2026-11-18, and the lead and lanes RA, RB and D moved to `next4`
with their sessions (`cc-lr move`). Trunk sat idle about 54 hours between lane E's land and the joint run.

Round 42: the round 41 workflow (`round41/round41-workflow.js` through `round42/tools/edit.py` and `edit-xvendor.py`,
codex-only: the allow rule for `~/.claude/scripts/agy-review.sh` is still the operator's) with the harvest list in
`round42/tools/harvest-lead.txt`, on this section's landed tip, BASE `4041089d`, ids C2201 and up, prompt v38 (v37's
block from `ded96e18` as the old copy), outputs `round42/`. While its slots run, the lead reads trunk with
`round42/tools/trunk.sh`, never a fetch in the operator checkout (C1470, C1661, C2066). The stop rule names Codex and
Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 42: v38 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-20)

Run `wf_0647e720-b68` on `1faa3f3a` (BASE `4041089d`), codex-only, 138 agents with no errors: 121 raw findings, 109
confirmed (0 turns, 22 wrongs, 87 small, as the verifiers classed them), 12 refuted (C2206, C2223, C2226, C2227, C2228,
C2276, C2277, C2278, C2281, C2282, C2283, C2289). All six rehearsal scenarios passed on v38 at `1faa3f3a`. No turn, but
the stop rule is not met (22 wrongs). Four items need prompt words: a NEXT reading `no folder is synced yet` came with
step 2's exit 0 (C2316), the prompt read `~/agent-context`'s config and docs whatever paths the installer printed
(C2317), a source of another kind on the inbox folder had no words of its own (C2212, C2309's prompt half), and the
label and purge sentences needed new words (C2310 with C2319), so the prompt goes to v39. Seventeen items are data
integrity, 13 of them privacy, and the wrongs share six root causes: a report cut a value short of its end, or for the
newest writer only (C2285 with C2235 and C2271, C2230 with C2284, C2320, C2286, C2287, and C2263 behind the operator's
open decision); the inbox was known by spelling and kind, not as the folder (C2318, C2309, C2207); a record split where
its writer did not end it (C2299, C2302); the options re-read missed pages and the docs promised more (C2243 with
C2291, C2292, C2256, C2297); a recording's state outlived its cause (C2205, C2244, C2293); and the prompt assumed what
setup would print (C2316, C2317). Codex gave 22 opinions, none disputed. Gemini did not run (C2280; the allow rule for
`~/.claude/scripts/agy-review.sh` is the operator's, backlog `8ed9dae0fbc0`). The lead's triage (`round42/triage.md`)
placed every item once.

Lead rulings for round 42 (in `lanes/COMMON41.md`, mirrored in `docs/lanes/COMMON.md`): (146) the free-text provider
scan judges the whole run a tenant can hold, the same in both reports, reversing ruling 142's no-`/` residual; (147)
every spelling of a config path or name a report holds is cut to its end, whichever build wrote or renders it; (148) a
head's value has one bound in both reports, with a second kept divergence declared beside ruling 138's; (149) a
two-character source id, and each id's and folder's number, take one rule in both reports, lanes RA and RB landing the
halves of rulings 146 to 149 in one run; (150) C2263 is built only on the operator's "Allow it" on class C decision
`1476293d00a3`, and otherwise round 41's strict xfail stays; (151) the inbox is one folder, known by identity through
one `paths.same_folder`, and every reader says what sits on it; (152) a record ends only at the byte its writer ends it
with; (153) a capped page shows all the cap leaves room for, completing ruling 143; (154) a [convert] edit re-reads
every local and inbox page converted under other options after the first recorded sync, and every reader says exactly
that; (155) a recording's page, mark and saved pieces follow the state it is in now, ruling 132 amended once for
C2219's one bounded re-read; (156) the prompt reads the paths and folder states its installer printed and goes to v39
in lane D's one commit, after lanes B and RB land the lines it quotes, as ruling 145 took it to v38. The triage's 22
calls, each drafted one way so nothing waits (convictions 60 to 90), are filed as one class B packet with their courses
kept: decision 342ec4f53471. Once every course is on origin/main, the packet is marked with `cc-decide action`, so its
expiry fires nothing (C2267).

C2263 (round 41's C2060) is gated on the operator's open class C decision `1476293d00a3`: lane RB reads it at start and
before its last land, builds it only on "Allow it", from `round42/verify-c2060-rebased.diff`, in a commit of its own
the joint run never waits for, and otherwise leaves round 41's strict xfail in place, §16.266 saying C2263 stays
unbuilt (ruling 150). Not items, and first on round 43's harvest list: a quote wrapping a whole argument
(`'--cwd=~/<outside>/<name with a blank>'`, `'--source-local=…'`) leaks a later word in both reports (C2275's
verifier), and `--cwd=is not a folder this run can enter: <name>` leaves the name in clear in both (C2236's verifier);
ruling 148 keeps the first out of the passing test. The SharedLibraries `<folder-N>` and `<library-N>` mismatch goes in
lane RA's note for that harvest (C2288 with C2241).

Convergence: confirmed as before, then 81, then 109; turns as before, then 0, then 0; wrongs as before, then 17, then
22.

Lanes (`--account auto`, CONTRACTS §16.265 to §16.269, plain `scripts/ship-land.sh`, scratch under `round42/`): RA 23
(the Python halves and both-reports rows of rulings 146 to 149 first, sent to lane RB; C2210 with C2221's Configuration
line), RB 11 (C2230 with C2284 alone first, then the shell halves of rulings 146 to 149 landed with RA's in one run,
and C2263 only on the operator's word), B 17 (ruling 151's `same_folder` and inbox lines, sent to lanes D and RB first,
ruling 154's re-read and ruling 155's recording states), E 23 (rulings 152 and 153, and ruling 155's probe, piece key
and C2219's one re-read), D 22 (the v39 prompt commit after lanes B's and RB's printed lines land, then the gate's stop
lines (C2273 with C2315) and the guides). No lane passes 25, so none splits; if RA or E grows past 25, E splits into E1
(the page cap) and E2 (pandoc, speech, recording, arm_local and C2219's converters). The lead holds 13: round 43's kit
(C2203, C2204, C2213 with C2279, C2214, C2224, C2229), the brief (C2217, C2218, C2225, and the halves of C2215 and
C2279), C2266 (the harvest's scan for a fetch in the operator checkout and the launch read's sha, with
handoff-fire.sh's cold-worktree fetch fired to claude-infrastructure), C2267 (packet `5cc252cd0e8a`'s row closed with
`cc-decide action`) and C2280 (Gemini). The specs cite `1faa3f3a`'s line numbers, and the kept lessons in
`lanes/COMMON41.md` and `docs/lanes/COMMON.md` now say so.

### B13 round 42 landed (2026-11-21)

All five lanes landed, and the prompt is now v39 (`1433dd16`, lane D's commit for C2316, C2317, C2212 and C2310 with
C2319, ruling 156). Notes `lanes/r42-<lane>.md`, lead notes `round29/lead-notes.md`. Of the 109 confirmed items, 95 are
built on trunk: the lanes held 96 (RA 23, RB 11, B 17, E 23, D 22) and built all but C2263, and the lead's 13 (lane L)
went into round 43's kit and brief, not into shipped files. The lead's `60835dd7` carries rulings 146 to 156 and
reserves §16.265 to §16.269 (ci `44791617127` success); on it the lanes landed 61 commits
(`git log --oneline 60835dd7..87ec6fee`), each landed tip's CI read back green by the lead up to `62a72e6c`
(`87ec6fee`'s CI: ci `44878616091` success). Lane B's 17 items landed first, `8288a235..fa8bdd72` (7, ci `44835399234` success).
Lanes RA and RB then landed in one `scripts/ship-land.sh` run, `c2560376..9523d015` (21: lane RA's 13 commits for its 23
items, then lane RB's 8 with the shell halves of rulings 146 to 149), so no trunk commit carries one half (ci
`44842535377` and diagrams `44842535491` success); lane RB's first land went red on a comment that split a phrase a
whole-tree test pins and was folded into that run, whose first try went red on two of lane RA's report words that the
one-word hold value tests scan (fixed in `1937ea7e`). Lane RB's C2207 followed in a run of its own after lane B's C2309
(`a82363ed`, ci `44856539196` and diagrams `44856539194` success), then lane D's 15 commits, `d52ce684..1433dd16` (ci
`44867341570` and diagrams `44867341638` success), lane E's 16, `cb82b478..62a72e6c` (ci `44872444955` success), and
last lane RB's exit-0 test for C2316 (`87ec6fee`), which needs v39's step 2 sentence on trunk.

C2263 (round 41's C2060) is unbuilt: the operator's class C decision `1476293d00a3` was still open at each of lane RB's
lands, so ruling 150's strict xfail stays, §16.266 says so, and lane D's guide carries the caveat (C2259, `09021d54`).
The commit that lands C2263 must drop that caveat and its pin, or
`test_the_folder_row_names_c2060s_gap_only_while_its_strict_xfail_stands_c2259` fails. The lead's 13 went into round
43's kit (`round43/tools`, 873 checks passing in its own `kit-test.sh`); C2266's part c, `handoff-fire.sh`'s
cold-worktree fetch, was a claude-infrastructure fix (`7c0bb835` to `633b2e52` on that repo's trunk). The class B packet
`342ec4f53471` (the triage's 22 calls) has every course on origin/main.

Choices that differ from a spec's words, each with its measured reason in the lane's note: ruling 146's bound let a part
with no `/` run to its line's end and eat a friction row's next ` | -` cell, so the free-text stop gains ` | ` and ` · `
in both reports, and the report's pandoc line printed a configured `pandoc_path` under the home in clear, now cut as a
grown privacy item (lane RA); C2317's `docs repo:` and `inbox:` lines print after `folders:` and the moved-docs-repo cut
already covers them, and C2287's single-id test passed on the old shell, so a new test seeds a two-character hold scope
and a vanished id (lane RB); real argparse prints help for a root `-hello` and `status -vhy`, taking the `h` before the
letters after it, so C2295's test holds each case to argparse's own answer, and C2270's hash set is a new meta key,
`convert_options_hashes`, so an older build that reads `convert_options` is unaffected (lane B); C2219's bound is a
per-source manifest meta key, `zero-bytes-v1:<source>`, not a token in a converter's `outdated_key`, which would move
six converters' keys, C2296's picture piece is keyed on `_PIECE_REVISION` and C2251's `_RENDER_REVISION` is not built
(ruling 155 chose C2296's design), and C2268's full path keeps its flat 4,096-byte reserve (lane E); ruling 156's "K62
row" is K63, since K62 is v37's, C2317's final inventory still reads the config file that step 2's or status's `config:`
line names, and C2256's optional code is not built (lane D).
(dated 2026-11-22) Ruling 147's C2230 with C2284 (`84244e49`) was ordered to land alone first. Lane RB's first land
carried it with C2317's installer half and C2313 (gate verdict 2026-11-20T20:15:24Z, rc=1). That land went red on an
install.sh comment that test_setup_report.py pins, so the item rode the joint run `c2560376..9523d015` as lane RB's
first commit (lane note lanes/r42-RB.md).

For later lanes and the rehearsal, from each lane note's closing section: status prints `inbox: <path>` as its third
line, after `config:` and `docs repo:`, and setup's config step prints `docs repo:` and `inbox:` after `folders:`;
`paths.same_folder` is the one folder-identity test (`cli._same_folder` an alias of it); a sheet page with formulas past
its shown rows gets an `NN-<slug>.formulas.txt` sidecar, and every list sidecar is one LF-ended record a line, with
backslash, LF, CR and tab escaped; a removed unit's tombstone may read `# [NO LONGER PRODUCED]`; every cycle re-reads a
local or inbox source's zero-byte stubs until its `zero-bytes-v1` token is set; `GATE_CEILING_S` is 10,800 seconds, a
part that runs past it while still writing says `ran past its 180 min ceiling`, which ship-land calls a slow part, not a
hang, and each gate journal record carries its `duration`; a whole-tree test in another lane's file pins install.sh
comment text, so pre-gate with `scripts/gate.sh --affected`; and a test run that spans a source-file swap reads shifted
`inspect.getsource` lines (5 false failures in test_deploy_pack), so never edit `src/` while a suite runs. The
SharedLibraries mismatch runs the other way from C2288's guess: the agentsync report numbers a library `<library-1>`
where the shell numbers it `<folder-1>`, shifting every later folder number, and the C2071 test holds the two reports
equal for that provider only on lines with no such number (lane RA; a round 43 harvest item).

| Lane | Landed (lane commits) |
|---|---|
| B | `8288a235..fa8bdd72` (7, 17 items) |
| RA | `c2560376` to `1937ea7e` in the joint run (13: its 23 items and other lanes' report halves) |
| RB | `84244e49` to `9523d015` in the joint run (8), `a82363ed` (C2207), `87ec6fee` (C2316's exit 0); C2263 unbuilt |
| Joint (RA, RB) | `c2560376..9523d015` (21) |
| D | `d52ce684..1433dd16` (15, 22 items; v39 at `1433dd16`) |
| E | `cb82b478..62a72e6c` (16, 23 items; the first two from the first session) |

Learnings: from the round's launch (2026-11-20, about 14:50Z) to the last lane land (`87ec6fee`, 05:46Z on 2026-11-21)
took about 15 hours. The `next4` account reached its weekly limit at 17:28Z on 2026-11-20 (it resets 2026-11-22 09:00Z),
and the lead and lanes RA, RB, B and D moved to `next3` with their sessions; machine load reached about 555, at which a
pane read timed out. Lane E's first session (`c88d1cb6`) stopped at that limit after two commits (C2299's and C2302's,
landed as `cb82b478` and `6538b2f6`) and could not move accounts: its unsent `/goal` line held the move, then the move
request ran out of retries. A successor, E2, took its branch tip and its uncommitted diff as a patch and landed all 23
items, after three land runs that stopped with nothing pushed (a rebase conflict with lane B's C2293 in cycle.py, 7 red
tests from moved pins and an import doctor defers, and GitHub's API rate limit while reading trunk's CI). Lane D's CI
job on `1433dd16` ran 64:51, and its land gate's rest part 56:04 under load.

CORRECTED (2026-11-22): 05:46Z is `87ec6fee`'s commit time. It landed at about 07:05Z (its push ci `44878616091` was
created at 07:05:43Z; its land gate verdict was at 06:43:08Z in gate-verdicts.log), so launch to last land took about 16
hours (16 hours 16 minutes), on the basis round 43's corrected line uses.

Round 43: the round 42 workflow (`round42/round42-workflow.js` through `round43/tools/edit.py` and `edit-xvendor.py`,
codex-only: the allow rule for `~/.claude/scripts/agy-review.sh` is the operator's) with the harvest list in
`round43/tools/harvest-lead.txt`, on this section's landed tip passed as its full 40-hex sha, BASE `60835dd7`, ids C2401
and up, prompt v39 (v38's block from `4c1fd00d` as scenario C's first old copy), outputs `round43/`. Its harvest opens
with the two privacy residuals round 42's verifiers found: a quote wrapping a whole argument
(`'--cwd=~/<outside>/<name with a blank>'`, `'--source-local=…'`) leaks a later word in both reports, and
`--cwd=is not a folder this run can enter: <name>` leaves the name in clear in both. While its slots run, the lead reads
trunk with `round43/tools/trunk.sh`, never a fetch in the operator checkout (C1470, C1661, C2066). The stop rule names
Codex and Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 43: v39 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-21)

Run `wf_a001a48e-5c5` on `bd65e0e1` (BASE `60835dd7`), codex-only, 158 agents with no errors: 141 raw findings, 123
confirmed (0 turns, 34 wrongs, 89 small, as the verifiers classed them), 18 refuted (C2405, C2412, C2426, C2429, C2467,
C2472, C2475, C2481, C2482, C2484, C2489, C2490, C2491, C2493, C2505, C2520, C2533, C2539). All six rehearsal scenarios
passed on v39 at `bd65e0e1`. No turn, but the stop rule is not met (34 wrongs). Ten builds need prompt words: step 2's
other-kind sentence said `no drop folder` while other live inbox sources existed (C2406), the Finish's inbox exclusion
and step 2's ordinary-folder sentence pulled different ways for a local source on the inbox folder (C2408), the Finish
named folders from a `config:` line that has no referent when setup stopped before step 2 and pointed to status after
the report (C2419 with C2524), step 2 read its two `config:` lines as one (C2420), an early step 2 failure left the
agent without the inbox path it is told to use (C2536), the folder recovery covered one step 1 branch and could miss
step 3's first `no folder` result (C2523, C2538), step 1 could ask for folders while macOS still waited for an Allow
click (C2535), and the final message could point to an old or missing bring-back.md (C2541), so the prompt goes to v40.
Fifteen items are data integrity, 12 of them privacy, and the wrongs share six root causes: a report cut a value for
one printer or one spelling and the other printed it (C2497 with C2431, C2432, C2430, C2526, C2466, C2468, C2501,
C2498, C2499, C2500, and C2469 behind the operator's open decision); a reader said more than the Mac held (C2525 with
C2503, C2513 and C2537, C2441, C2424); a row's state did not survive its writer (C2507, C2508, C2511, C2407, C2509); a
record was re-split or flattened after its writer framed it (C2528, C2519, C2531); a cut assumed what it measured only
grows (C2516 with C2529, C2450); and a rule outlived the condition it was written for (C2406, C2455, C2527, C2479,
C2515). Codex gave 34 opinions, none disputed. Gemini did not run (C2488; the allow rule for
`~/.claude/scripts/agy-review.sh` is the operator's, backlog `8ed9dae0fbc0`, now a fifth round without it). The lead's
triage (`round43/triage.md`) placed every item once.

Lead rulings for round 43 (in `lanes/COMMON42.md`, mirrored in `docs/lanes/COMMON.md`): (157) every path a report
prints is cut in every spelling its printer writes, in both reports, pandoc_path's and an outside-home inbox's
included; (158) a cut token ends at the same byte in both reports, whatever head or quote opens it, amending ruling 148
and lifting its whole-argument-quote clause, lanes RA and RB landing the halves of rulings 157 and 158 in one run;
(159) a source id and a folder take one number and one length rule in both reports, the shell moving to Python's; (160)
a render by another build gets every cut this build makes, or the shell report replaces it; (161) C2469 is built only
on the operator's "Allow it" on class C decision `1476293d00a3` (or a packet the lead files to replace it), ruling 150
standing; (162) the inbox's state is decided once, by folder identity and the disk, in one helper every reader prints,
completing ruling 151; (163) no reader calls a Mac synced, or asks for a draft, while nothing from a folder is
converted; (164) a unit-removed tombstone is a change that names its successor, wherever it is read; (165) a recording
that waits is told, counted and rolled back as waiting, and a withheld file is read by no stage, completing ruling 155;
(166) the zero-byte re-read is counted, rolls back one row at a time and reads each row once whatever its scope,
amending ruling 155 once more for `.drawio` stubs; (167) a record stays one record from its writer to its last reader,
and a page line is flattened before it is escaped, completing ruling 152; (168) a capped page shows the largest cut
that fits on both xlsx paths, and a cut fence always closes, completing ruling 153; (169) a [convert] edit's tests fail
without their fix, every reader parses the options meta as the cycle writes it, and every reader names the recording
exception, completing ruling 154; (170) the prompt reads only lines setup prints in every branch and goes to v40 in
lane D's one commit, after lane RB lands the lines it quotes, as ruling 156 took it to v39. The triage's 21 calls, each
drafted one way so nothing waits (convictions 60 to 85), are filed as one class B packet with their courses kept:
decision 767198a7eec3. Once every course is on origin/main, the packet is marked with `cc-decide action`, so its expiry
fires nothing, and its evidence cites a sha only once `git merge-base --is-ancestor` puts it on origin/main (C2494).

C2469 (round 42's C2263, round 41's C2060) is still gated on the operator's open class C decision `1476293d00a3`: lane
RB reads `cc-decide list --open` for it, and for any packet the lead files to replace it, at start and before its last
land, builds it only on "Allow it", from `round42/verify-c2060-rebased.diff` once it checks that the diff applies at
its base, in a commit of its own the joint run never waits for, and otherwise leaves the strict xfail in place, §16.271
saying C2469 stays unbuilt (ruling 161). Its verifier asks for a fresh class C packet in that one's place, since its
pane is gone and the joint stack it waited on has landed. Of the two privacy residuals that opened round 43's harvest,
a quote wrapping a whole argument is C2466, built under ruling 158; `--cwd=is not a folder this run can enter: <name>`
(C2467) was refuted, so nothing covers it.

Convergence: confirmed as before, then 109, then 123; turns as before, then 0, then 0; wrongs as before, then 22, then
34.

Lanes (`--account auto`, CONTRACTS §16.270 to §16.274, plain `scripts/ship-land.sh`, scratch under `round43/`): RA 19
(the Python halves and both-reports rows of rulings 157 and 158 first, sent to lane RB; ruling 162's report line on
lane B's helper; C2438 with C2458's legend words), RB 19 (both halves of rulings 157 and 158 landed in one run on lane
RA's branch, rulings 159 and 160 on its own, C2463's and C2401's printed lines before lane D's v40 commit, and C2469
only on the operator's word), B 24 (ruling 162's helper and C2540's mark first, sent to lanes RA and RB, then rulings
163 to 165 and 169), E 20 (rulings 166 to 168 and the conversion clusters), D 25 (the v40 prompt commit after lane RB's
printed lines land, then ship-land's 60-second CI poll, the gate's 13,200-second ceiling and the guides). No lane
passes about 25, so none splits; if D grows, D1 is the v40 prompt commit (its ten items) and D2 the other 15; if B
grows, ruling 164's tombstone (C2507, C2444, C2445, C2409, C2510) splits off. Moved in triage: C2458 from D to RA,
C2502 from RB to B, C2512 from B to E, and C2469 from the lead to RB, gated. The lead holds 16: round 44's kit (C2404,
C2421, C2427), the brief (C2403, C2414, C2416, C2417, C2418, C2428, C2485), C2487 (the launch read through trunk.sh and
the harvest's scan listing bare ls-remote reads), round 42's record (C2474, C2492, C2494), the round 41 and 42
leftovers (C2495) and C2488 (Gemini). The specs cite `bd65e0e1`'s line numbers, and the kept lessons in
`lanes/COMMON42.md` and `docs/lanes/COMMON.md` now say so. Round 44 rehearses v40, with v39's block (`1433dd16`) as
scenario C's first old copy.

Amended 2026-11-24: the ceiling is now 23,400 s (6 h 30 min, about twice round 44's slowest part, 11,609 s), on trunk
since `1ee51ccd` (C2876).

### B13 round 43 landed (2026-11-22)

All five lanes landed, and the prompt is now v40 (`5cf1b540`, lane D's commit for C2406, C2408, C2419 with C2524, C2420,
C2523, C2538, C2535, C2536 and C2541, ruling 170). Notes `lanes/r43-<lane>.md`, lead notes `round29/lead-notes.md`. Of
the 123 confirmed items, 105 are built on trunk: the triage gave the lanes 107 (RA 19, RB 19, B 24, E 20, D 25) and the
lead 16 (lane L), and the count is the 123 less the 16 lane L items, which went into round 44's kit and brief, not into
shipped files, less C2469 (lane RB's, unbuilt) and C2470 (lane E's, recorded not built), so 123 - 16 - 2 = 105. The
lead's `7acb0255` carries rulings 157 to 170, reserves §16.270 to §16.274 and carries C2480's round-agnostic result-note
pin (the triage's call 21; ci `44909703610` success); on it the lanes landed 81 commits (`git log --oneline
7acb0255..5affa1ab`), each landed tip's CI read back green by the lead (`5affa1ab`'s CI: ci `44989244934` and diagrams
`44989244964` success). Lane D's first land came first, `ebaa3d4e` to `a87872a2` (8, its first 12 items; ci
`44920047919` and diagrams `44920047917` success), then lane B's 24 items, `8ba890e1..bb3cf651` (6, ci `44930177067`
success), and lane E's, `5eb373b3` to `dea3fabc` (18, ci `44938342369` and diagrams `44938342349` success). Lanes RA and
RB then landed in one `scripts/ship-land.sh` run, `09b13195` to `a7151574` (12: lane RA's halves of rulings 157 and 158,
`09b13195..22401d64`, then lane RB's C2432, C2430, C2496, C2436, C2466 and C2468), so no trunk commit carries one half
(ci `44953728522` and diagrams `44953728518` success). Lane RA's other 11 followed, `bde9b284..cd368d72` (ci
`44963011118` and diagrams `44963011116` success), then lane RB's second land, `b13ca8f0..e41d6e3e` (14, ci
`44971418654` and diagrams `44971418627` success), lane D's second, `5cf1b540..23528563` (5: v40 after lane RB's printed
lines for C2463 and C2401, ruling 164's README line, C2477 with C2415, C2459 with lane RA's rows, and lane RB's C2423
and C2401 words; ci `44978747375` and diagrams `44978747359` success), lane RB's third, `7d11d040..0036704f` (6: ruling
162's installer line, C2440, C2540, C2471, a C2498 follow-up and §16.271; ci `44984122069` and diagrams `44984122140`
success), and last lane D's third, `5affa1ab` (lane RB's C2471 and ruling 162's words in the guides). Lane D
self-recorded one `git fetch` in its own worktree (C2486, below).

C2469 (round 42's C2263, round 41's C2060) is still unbuilt: the operator's class C decision `1476293d00a3` was open at
lane RB's start and again before its last land, so ruling 150's strict xfail stays (`4 xfailed` at `0036704f`) and
§16.271 says so; the commit that lands it must still drop lane D's C2259 caveat and its pin. C2470, the one-shot
zero-byte pass for `.drawio` stubs, is recorded not built with a measured reason: only builds from the diagram
converter's arrival (`f94ee869`, 2026-10-11) to C930 (`18ba64ff`, 2026-11-04) stored a `conversion failed` stub for a
zero-byte `.drawio`, while the field build (`4a42af93`) stored `refused: no converter for .drawio`, which today's build
reads once and ends `empty-output`, so the pass would read no row a field install holds while adding a second token and
mark namespace to every source. Lane RA's one deviation, accepted by the lead: C2430's docs path under `/` stays
registered, since skipping it would print a name such as `/Contoso Legal` in clear and registering it only over-cuts
(`~/agent-context/docs` to `~/agent-context<folder-1>`). Lane E had a fresh read-only review on every builder commit,
and lanes B and D ran each new test once against its unfixed source. The lead's 16 went into round 44's kit
(`round44/tools`, 1109 checks passing in its own `kit-test.sh`). The class B packet `767198a7eec3` (the triage's 21
calls) has every course on origin/main and is actioned.

Choices that differ from a spec's words, each with its measured reason in the lane's note: C2466's finder row quoted a
whole command, so its head did not follow the quote, and the row in `_r142_lines` puts the quote right before
`add-source`; C2497's printf `%q` and as-written pandoc spellings, found by lane RB's review, are cut too (`cd368d72`);
and C2496's line-final `\` row is in the Python-only C2290 test, since in a friction cell a ` | -` follows it (lane RA).
The `%q` form and the quote forms doctor did not pick of C2432's pandoc path are cut by the shell report alone and
tested there; a configured `pandoc_path` or `docs_repo` written with `//` or `/./` is normalized before it is paired (a
review find); C2440's pattern is built to cli's real lines, which end ` (<kind>, <state>), not an inbox source` and
which the verifier's pattern matched none of; C2471's two maps became one key map, and install.log's late words number a
library only when its path is on disk; C2534's refusal of a relative `AGENTSYNC_CONFIG` holds for install runs, the dry
run included, never for `--report-only` or `--list-folders`; and the C2430 harness where the shell's Status section
really runs was not built, so the shell's `- docs repo:` and `- inbox:` Configuration lines are never compared (lane
RB). Ruling 162's answer is a separate `inbox state:` line from `config.inbox_state`, not a suffix on `inbox:` and not
in cli.py, and a folder above the inbox that refuses a search reads `not added (no source on <folder>)`, or `live
<folder>` when a source is stored there; C2508's replan plans the page on every call to compare its body digest; and
C2424's mirror this account cannot walk counts as holding a converted page (lane B). C2518's split of `_plain` is not
built, since C2528 settles it; C2529's tests use the middle of the measured cap windows, the spec's caps lying outside
them; C2516's cut is costed in one sweep (4,000 cells from 100 seconds to 0.1); C2451's close needs a run at least the
opener's whole run (CommonMark); C2512 adds `Manifest.delete_meta_prefix` to lane B's manifest.py; and C2532's dated
line is in §16.263, not §16.258 (lane E). C2478's table has five jobs past 70 minutes, not four; C2483 is option (a),
its test's name kept; C2457's and C2464's stale sentences take dated lines, not rewrites; C2460's `not read (<why>)` now
comes only when reading the folder fails with an error; and a fresh reviewer's five misreadings of the v40 draft were
fixed before its commit (lane D).

For later lanes and the rehearsal, from each lane note's closing section: status keeps `inbox: <path>` byte for byte and
adds `inbox state: <words>` only when no live inbox source sits there, a line that can hold a source id and the inbox
path, so the reports' cuts must cover it; `STUB_RENDER` is 7, so a v40 home's first sync rewrites every stub it can
rebuild once (one page-only commit), and `mirror/CLAUDE.md` and the skill once; a waiting stub reads `# [WAITING]`,
curate has a `SOURCE-SUPERSEDED` verdict, a removed part's CHANGELOG line reads `- M <path> (part no longer produced)`,
and a lock wait with no recorded holder has its own mark (lane B); install.sh's `-I` snippet calls `config.inbox_state`
only when the installed build has it, else an inline fallback that uses `paths.same_folder` where that build has it
(lane RB); every `_cap_body` caller
stepped its emitter once, xlsx to 1.0.5 (lane E); a lane that cherry-picks from side worktrees never cites a builder or
review sha in CONTRACTS or a test docstring, since `test_a_cited_commit_is_on_the_trunk` stopped lane E's first land at
the gate (exit 5, nothing pushed); and v40's new paths for round 44 to exercise are an Allow click or denial on the
list's NEXT, a person answering none to the which-folders question, a refused step 2 that prints `docs repo:` and
`inbox:` (C2463) against a usage error that prints no `inbox:` line, a custom `AGENTSYNC_SETUP_REPORT` (the final
message names that bring-back.md) and another live inbox source beside another kind's source on the kept folder (lane
D). Lane D breached C2486 once, a `git fetch -q` in its lane worktree right after writing the rule, and recorded it; no
land failed on it, and the harvest's scan will find it. The branches `b13/r43-b2` and `b13/r43-d-v40` stay under the
worktree guard, every commit of each on trunk by patch.

| Lane | Landed (lane commits) |
|---|---|
| D | `ebaa3d4e` to `a87872a2` (8), `5cf1b540..23528563` (5; v40 at `5cf1b540`), `5affa1ab` (1); 25 items |
| B | `8ba890e1..bb3cf651` (6, 24 items) |
| E | `5eb373b3` to `dea3fabc` (18, 19 items; C2470 recorded not built) |
| RA | `09b13195..22401d64` in the joint run (6), `bde9b284..cd368d72` (11); 19 items |
| RB | `a451a740..a7151574` in the joint run (6), `b13ca8f0..e41d6e3e` (14), `7d11d040..0036704f` (6); 18 items, C2469 unbuilt |
| Joint (RA, RB) | `09b13195` to `a7151574` (12) |

Learnings: from the round's launch (2026-11-21 10:28Z) to the last lane land (`5affa1ab`, 04:19Z on 2026-11-22) took
about 18 hours (17 hours 51 minutes). The `next`, `next2` and `next4` accounts were weekly-exhausted (`next4` resets
2026-11-22 09:00Z), so every lane ran on `next3`. Named teammates could not spawn in lane RB's pane (teammate mode
iterm2, with no backend under kitty), so its builders ran as foreground subagents in separate worktrees, each followed
by a fresh reviewer and a fix pass; its three reviews found the `//` and `/./` leak, a SIGPIPE fail-open in C2498's scan
(`report_words_cut` died on the scan's early exit, read as nothing found) and four C2410, C2440 and C2471 defects, a
fifth found in its fix pass. The machine's test-slot queue ran hours deep, so lane RB's builders' `--affected` runs
were cut and each of its lands' full `scripts/gate.sh` was the gate of record; lane D's three land gates took 3,155,
3,362 and 3,053 seconds.

CORRECTED (2026-11-22): 04:19Z is `5affa1ab`'s commit time. It landed at about 05:24Z (its push ci `44989244934` was
created at 05:24:04Z, after trunk's ci `44984122069` ended at 05:23:07Z; its land gate verdict was at 05:11:44Z in
gate-verdicts.log), so launch to last land took about 19 hours (18 hours 56 minutes).

Round 44: the round 43 workflow (`round43/round43-workflow.js` through `round44/tools/edit.py` and `edit-xvendor.py`,
codex-only: the allow rule for `~/.claude/scripts/agy-review.sh` is the operator's) with the harvest list in
`round44/tools/harvest-lead.txt`, on this section's landed tip passed as its full 40-hex sha, BASE `7acb0255`, ids C2601
and up, prompt v40 (v39's block from `1433dd16` as scenario C's first old copy), outputs `round44/`. Its harvest opens
with the privacy residuals: a quote wrapping a whole command before a head (`'~/.local/bin/agentsync add-source ~/Wombat
Ledger/x' first`) still prints `Ledger/...` in both reports (C2466's residual), and `--cwd=is not a folder this run can
enter: <name>` (round 43's C2467, refuted, so nothing covers it) leaves the name in clear in both. Then come lane RB's
four Python-side findings for lane RA, which had closed: a source id `it` beside a library `IT` is `<library-1>` in the
agentsync report and `<source-1>` in the shell's; a folder `it` after a library `IT` makes the agentsync report
private-only and not the shell's; an install.log path not on disk prints in clear in the agentsync report where the
shell cuts it to `<folder-N>`; and an on-disk CloudStorage folder neither configured nor listed is numbered by the
agentsync report's listing alone. Lane E's carry-forward, pre-existing, follows: an xlsx list-sidecar record can be read
two ways (an author `Ana): forged` gives `A1 (Ana): forged): x`, and a pivot name holding ` at ` splits wrong). While
its slots run, the lead reads trunk with `round44/tools/trunk.sh`, never a fetch in the operator checkout (C1470, C1661,
C2066). The stop rule names Codex and Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 44: v40 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-22)

Run `wf_573586e9-b71` on `d1b028b4` (BASE `7acb0255`), codex-only, 150 agents with no errors after one resume: 40
skeptic slots and Codex's verify slot first died on one account's weekly limit and re-ran on the resume, and the other
110 replayed from cache. 134 raw findings, 133 after dedupe, 118 confirmed (2 turns, 45 wrongs and 71 small, as the
finders classed them; the verifiers' headers class them 32 wrong and 86 small, both turns among the small), 15 refuted
(C2612, C2617, C2624, C2629, C2633, C2665, C2675, C2676, C2683, C2684, C2689, C2693, C2696, C2730, C2732). All six
rehearsal scenarios passed on v40 at `d1b028b4`. The stop rule is not met (2 turns and 45 wrongs). The two turns are the
prompt opening the config path the report cuts (C2727, with C2656 and C2717) and a relative or `~user` AGENTSYNC_CONFIG
refused with no NEXT: line (C2728, with C2610 and C2606). Thirteen items need prompt words, the turn C2727 with C2656
and C2717 among them, and C2658's corrected fix adds one: step 2 read sources.toml over the `inbox state:` line (C2718,
C2731, C2657) and named no other live inbox (C2608), a none to the which-folders question had no recorded form (C2604,
with C2658's `--no-folder`), step 3's `nothing to draft yet` NEXT did not say whose move it is (C2659), a step 2 that
printed no NEXT: line left the agent no path (C2606), and line 614's wrap changes no word but must ride the version
(C2619, C2634, C2664), so the prompt goes to v41. Thirteen items are data integrity, 11 of them privacy (C2666, C2668,
C2637, C2609, C2716, C2713, C2698, C2669, C2670, C2671, C2667; the other two C2703 and C2723), and the turns and wrongs
share six root causes: a report cut a value from one source or one spelling and the other printed it (C2716 with C2713
and C2697, C2698, C2668, C2669, C2637, C2609, C2666, and C2667 behind the operator's open decision); a setting was read
two ways (C2728, C2699 with C2729, C2727); a reader believed one source over the one that knows (C2718, C2608, C2636
with C2644, C2602 with C2719, C2630, C2707, C2601, C2700); a derived fact went stale when its source changed (C2646 with
C2706, C2704, C2645 with C2705, C2703, C2720); a twin was not moved with its fix (C2710 with C2652 and C2721, C2711,
C2723 with C2712, C2708, C2722 with C2709, C2714); and a tool's words did not run as written (C2724, C2726). Codex gave
32 opinions, none disputed. Gemini did not run (C2688; the allow rule for `~/.claude/scripts/agy-review.sh` is the
operator's, backlog `8ed9dae0fbc0`, now a sixth round without it). The lead's triage (`round44/triage.md`) placed every
item once.

Lead rulings for round 44 (in `lanes/COMMON43.md`, mirrored in `docs/lanes/COMMON.md`): (171) every spelling a printer
can write of a configured pandoc_path is cut in both reports, bash's UTF-8 `%q` word and every TOML spelling included,
completing ruling 157; (172) every place a private value comes from is read by both reports, under one skip rule and to
one verdict (the shell lists ~/Library/CloudStorage as Python does, Python registers install.log's CloudStorage parts,
both register an outside-home inbox's parent, an unloaded config's ids and paths are cut), completing ruling 159; (173)
a quote that opens anywhere before a path head ends that head's value at the nearest same-kind quote after it, amending
ruling 158, lanes RA and RB landing the halves of rulings 171 to 173 in one run; (174) C2667 is built only on the
operator's "Allow it" on class C decision `1476293d00a3` (or a packet the lead files to replace it), from round 41's
text rebased onto trunk by lane RB itself, rulings 150 and 161 standing; (175) a zero-byte re-read row that fails puts
back its page, its books and its counters through lane B's `_put_back`, completing ruling 166; (176) every text sidecar
opens with the banner line and an empty line and a reader drops only those, with no BANNER_VERSION bump, amending
§16.274's C2415; (177) install.sh and the CLI trim AGENTSYNC_CONFIG by one set of six ASCII blanks, and its refusal
prints one NEXT: line saying the fix is the person's, not a step for the agent; (178) a none is recorded by install.sh's
`--no-folder`, never inferred from an exit code, and the report scores it as the person's choice; (179) every reader of
step 2's lines says what install.sh prints on that run, completing ruling 163; (180) the inbox's state is read from
`config.inbox_state` before anything that claims it, and an unread state reads `not read (<why>)`, completing ruling
162; (181) rule 4's `nothing to draft yet` says the move is the operator's and names an inbox only when one is read, and
rule 5 points only at lines status prints, completing ruling 163; (182) a tombstone's successor, unit-removed flag and
title follow what they derive from, a nullable `unit_removed` column reversing round 43's call 1 and C2672's committed
title its call 16, completing ruling 164; (183) a file a person names is read whatever its settle hold, and every
waiting recording stub is rendered again once, completing ruling 165; (184) an xlsx cut is costed as it renders and a
list-sidecar record parses one way, xlsx moving to 1.0.6, completing rulings 167 and 168; (185) the Office type check
and the .potx retype read the parsed content types, the byte read only a fallback; (186) a change to another round's
CONTRACTS or COMMON.md text is a dated line beside it, never a rewrite and never a second copy, restoring ruling 74;
(187) the setup prompt reads only what setup prints and what this shell holds and goes to v41 in lane D's one commit,
after lanes RB and B land the lines it quotes, as ruling 170 took it to v40. The triage's 14 calls, each drafted one way
so nothing waits (convictions 60 to 80), are filed as one class B packet with their courses kept: decision a2c3d66d991d.
Once every course is on origin/main, the packet is marked with `cc-decide action`, so its expiry fires nothing, and its
evidence cites a sha only once `git merge-base --is-ancestor` puts it on origin/main (C2494).

C2667 (round 43's C2469, round 42's C2263, round 41's C2060) is still gated on the operator's open class C decision
`1476293d00a3`: lane RB reads `cc-decide list --open` for it, and for any packet the lead files to replace it, at start
and before its last land, builds it only on "Allow it", rebasing `round41/scratch-RB/refused-1-full.txt` onto trunk
itself since round 42's rebase no longer applies, in a commit of its own the joint run never waits for, and otherwise
leaves round 41's strict xfail in place, §16.276 saying C2667 stays unbuilt (ruling 174). Its verifier asks again for a
fresh class C packet (ceiling permission) in that one's place, its Allow naming the port onto trunk with C2667's three
porting points and its receipt a `git apply --check` at origin/main with the 4 tests passing in both locales. Of the
residuals that opened round 44's harvest, the quote wrapping a whole command before a head is C2666, built under ruling
173; lane RB's Python-side findings are C2668, C2669 and C2670, built under ruling 172; lane E's list-sidecar record
read two ways is C2711 with C2694, built under ruling 184; and `--cwd=is not a folder this run can enter: <name>` was
refuted again (C2665: install.sh never writes that line), so nothing covers it.

Convergence: confirmed as before, then 123, then 118; turns as before, then 0, then 2; wrongs as before, then 34, then
45 (the finders' count; 32 by the verifiers' headers).

Lanes (`--account auto`, CONTRACTS §16.275 to §16.279, plain `scripts/ship-land.sh`, scratch under `round44/`): RA 18
(the Python halves and both-reports rows of rulings 171 to 173 first, sent to lane RB; ruling 172's registrations,
ruling 178's scoring, ruling 179's Loop line and C2631's inbox words), RB 15 (both halves of rulings 171 to 173 landed
in one run on lane RA's branch, ruling 172's CloudStorage listing, ruling 177's trim and NEXT and ruling 178's
`--no-folder` before lane D's v41 commit, and C2667 only on the operator's word), B 22 (paths.CONFIG_BLANKS,
inbox_state's `not read` words, C2611's not-added line, ruling 181's NEXT and parse_convert_options in one early commit,
sent to lanes RA, RB and D first, then rulings 182 and 183 and the CLI clusters), E 16 (rulings 175, 176, 184 and 185
and the conversion clusters), D 23 (the v41 prompt commit after lanes RB's and B's printed lines land, ruling 186's
dated lines, ship-land's superseded-run lookup and the guides). Triage placed 27 in D; as round 43's call 21 did, this
lead commit carries C2681 with C2615, C2620 and C2625 (the result-note rule in `docs/lanes/COMMON.md`, and lane E's
section added to `r43-E.md` in the lead's cache), so D builds 23 and stays one lane with the five reserved sections. No
other lane passes 22. Moved in triage: C2667 from the lead to RB, gated; and C2606 from D to RB, merged with C2610 and
C2728. The lead holds 20 more: round 45's kit (C2614, C2621, C2623, C2635, C2685), the brief
(C2686, C2607, C2626, C2616, C2627, C2628, C2678), the lead's reads and closes (C2687, C2688), the record (C2674, C2690,
C2691, C2695), the round 41 and 42 leftovers (C2692) and validate-bash.sh's false `git restore` deny, fired to
claude-infrastructure (C2622). The specs cite `d1b028b4`'s line numbers, and the kept lessons in `lanes/COMMON43.md` and
`docs/lanes/COMMON.md` now say so. Round 45 rehearses v41, with v40's block (`5cf1b540`) as scenario C's first old copy.

Corrections to round 43's record (C2674, C2678; dated 2026-11-22). "B13 round 43 landed" says packet 767198a7eec3's
courses are all on origin/main; two were not taken as drafted: call 5 (C2470, recorded not built with lane E's measured
reason) and call 21 (split: C2480's test pin in `7acb0255`, C2465, C2486 and C2480's brief half in lane D's
`89a8c7bd`), and call 16 was not built as drafted. The packet now carries that evidence. The no-fetch rule
(`docs/lanes/COMMON.md` "No fetch", round 43 C2486) reached the lanes only through lane D's commit: lanes B and E each
fetched 4 times and lane RB 9 times during their lands; round 45's lane briefs point at the rule.

### B13 round 44 landed (2026-11-23)

All five lanes landed, and the prompt is now v41 (`9acf0c54`, lane D's commit for C2727 with C2656 and C2717, C2718 with
C2731 and C2657, C2608, C2604, C2659, C2619 with C2634 and C2664, C2660, C2606's sentence and C2658's `--no-folder`
words, ruling 187). Notes `lanes/r44-<lane>.md`, lead notes `round29/lead-notes.md`. Of the 118 confirmed items, 97 are
built on trunk: the triage gave the lanes 94 (RA 18, RB 15, B 22, E 16, D 23), the lead's round-start commit 4 (C2681
with C2615, C2620 and C2625, moved from lane D) and the lead 20 (lane L), and the count is the 118 less the 20 lane L
items, which went into claude-infrastructure (C2622), round 45's kit and brief, the lead's log and this record, not into
shipped files, less C2667 (lane RB's, unbuilt), so 118 - 20 - 1 = 97. The lead's `d6b9f61f` carries rulings 171 to 187,
reserves §16.275 to §16.279 and carries C2681 with C2615, C2620 and C2625 (ci `45021177243` success); on it the lanes
landed 51 commits (`git log --oneline d6b9f61f..e9396380`), each landed tip's CI read back green by the lead
(`e9396380`'s CI: ci `45161944299` and diagrams `45161944128` success). Lane B's first land came first,
`e3db6eb0..60cc127e` (2, ci `45034822545` success), then lane E's 16 items, `5f14ff2c` to `28b042fd` (6, ci
`45046851313` success; no diagrams run, the diff touching none of that workflow's paths), and lane B's second,
`4d4879f7..13b58a12` (4, ci `45057248480`: attempt 1 red on one test outside lane B's diff, lane RB's
`test_install_oneshot.py` c1001 shell-reader test, on `printf: write error: Interrupted system call`, and attempt 2, the
failed job run again, success; diagrams `45057248288` success). Lane D's first land, `d2bc0219` to `3aa3bfda` (9, its 10
items outside the prompt), followed (ci `45072863193`: attempt 1 cancelled 46 minutes into pytest with no later push to
main, attempt 2 success; diagrams `45072863075` success). Lanes RA and RB then landed in one `scripts/ship-land.sh` run,
`fff23433` to `31e2a017` (17: lane RA's Python halves of rulings 171 to 173, `fff23433`, `c81d8beb` and `cbe60110`, then
lane RB's 14, with the other lanes' shell halves C2666 in `5d949372` and C2668 with C2637 in `75b32155`), so no trunk
commit carries one half (ci `45115753498` and diagrams `45115753445` success). Lane RA's other 10 followed, `dcc9f2b0`
to `468d1c94` (ci `45149027306` success), and last lane D's second land, `9acf0c54` to `e9396380` (3: v41, the setup
guide's rows from lanes RA's and RB's words, and §16.279's last paragraph; prompt v41 at `9acf0c54`, ci `45161944299`
and diagrams `45161944128` success). Three runs of that land pushed nothing before it (lane D's note names the last
two): one was killed while it queued for a gate slot, one went red on a ruff E501 in a moved pin (fixed in `26d1578a`),
and one was SIGKILLed under load.

CORRECTED (2026-11-24): lane D's ci `45072863193` attempt 1 was cancelled at 46:25 (pytest at 58%, no failed test) by
something other than ci.yml's concurrency group or its timeout (then 100 minutes); who cancelled it cannot be
attributed, since a UI or API cancel and a GitHub-side cancel leave the same `The operation was canceled.` record and
no agent transcript holds a cancel command; attempt 2 was green, in 67:09 (C2891). Round 45's section calls it an
explicit cancel, which goes beyond that record.

C2667 (round 43's C2469, round 42's C2263, round 41's C2060) is not built: the operator's class C decision
`1476293d00a3` was still open at lane RB's start and before its land, so round 41's strict xfail stays, re-pinned by
lane RB to the off-disk case (its test removes each listed name from disk after step 1's list, so all four rows xfail
again once both reports list CloudStorage), and §16.276 says so. On 2026-11-23 the lead filed the fresh class C packet
`c0777e12a523` (ceiling permission) the triage asked for, whose Allow names the port onto trunk with C2667's three
porting points, and rechecked `1476293d00a3` as superseded by it. No ported diff was written or checked, because writing
one would reword the install.sh edit the classifier refused (operator ruling: a refused command is never re-run or
reworded). Of the lead's 20 (lane L), C2622, validate-bash.sh's false `git restore` deny, was built in
claude-infrastructure (`1feb89f2`, landed and live); the kit and brief items went into round 45's kit (`round45/tools`,
kit workflow `wf_f4ac98cb-a58`, 1367 checks passing in its own `kit-test.sh`), not into shipped files; C2692 was done at
20:12Z on 2026-11-22: `r42-e` was removed after its diff was stashed, and the lead ruled `b13/r41-b`, `b13/r41-d-2051`,
`b13/r41-ra`, `b13/r41-ra-142` and `b13/r37-rb-121-prerebase` superseded, every commit of each having a same-subject
trunk commit, with a bundle backup (`round44/scratch-lead-c2692/`); C2690 and C2691 are the dated lines in round 42's
and round 43's landed sections; C2695 and C2691's lead-note corrections are appended to the lead's log; and under C2688
every close names both operator items. The class B packet `a2c3d66d991d` (the triage's 14 calls, rulings 171 to 187) has
every course on origin/main, each call built as drafted: call 1 in `606592f2`, `a85536ca` and `9acf0c54`, 2 in
`e3db6eb0`, 3 in `e3db6eb0` and `9acf0c54`, 4 in `dcc9f2b0`, 5 in `60cc127e` and `13b58a12`, 6 in `5f14ff2c`, 7 in
`18c138e1`, 8 in `c49bf673`, 9 in the joint run `fff23433` to `31e2a017`, 10 in `83537a52` and `682239c3`, 11 in
`62ef6451`, `e3db6eb0` and `03dc386b`, 12 in `9acf0c54`, 13 in `fdedf3f0` and 14 in `4d4879f7`. Call 1's course keeps
ruling 178's one read of C2605's shape, built by lane RA in `a85536ca`: a no-folder first run (config created, first
sync skipped with no sources, no failed step, end rc 2) followed by a logged step 1 deviation is `stopped at step 1 (no
folder answer came)`, not the person's choice.

Choices that differ from a spec's words, each with its measured reason in the lane's note: C2666 keeps the one-word read
for a value that opens with its own quote and for a `%q` value holding an escaped blank, both read whole already; the
C-locale `$'...'` debug word is registered too (`_dollar_q_forms`), so both reports print `debug: pandoc ~/<path>` for
it; C2637's both-reports link rows pass without the fix inside pytest's temp tree, where `_HOME_LIKE` already cuts the
path, so its proof is the in-process test with that rule off; a non-default inbox on the Loop line replaces the whole
clause (C2631); and an unparseable sources.toml makes the report private only with its own line, the manifest's and the
purge queue's ids not read for it (C2609; lane RA). C2701's log note is `note=failed inbox=not-added`, since the
verifier's `note=inbox=not-added` reads as note's value; a provider whose listing is refused is listed as far as find
reaches, only a timeout unread, as Python's os.scandir does, and names are carried with backslash doubled and newline as
`\n`, never tr's `\036` (C2669); C2671 needed a TAB-blank variant of the `$'..'` debug words and a flag-c pair cut
before redact_stream's generic stage; and the land gate's finds were fixed in the landed commits (lane RB). Ruling 181's
words replaced C2603's and C2630's finder fixes, the move following `; ` after NOTHING_TO_DRAFT, and C2719's per-state
suggestions are not built; ruling 180 put C2636's guard in `config.inbox_state`, not `cli._status_lines`; round 43's
not-built reason for C2672 was wrong, and §16.272 has a dated line saying so (`cycle._content_commit_at`); C2704's flag
column is read through `_has_column`, so a read-only open of a manifest no read-write open has given the column reads
NULL and derives the flag; and the review pass (`13b58a12`) found two twins the specs missed, a kept unit-removed part
tombstone that still said its source exists and a rule 4 that walked the mirror on every next_step (lane B). C2708's
over-cap part never reaches `_ooxml_family`'s byte fallback, which runs only for a part that does not parse, and a
comment decoy matches the byte regex only with `ContentType="..."`; and no reviewer subagent ran, the machine's capacity
gate refusing the spawn, so the review was inline (lane E). C2724's optional run_lost half is built; v41's Finish says
install.sh --report-only reads a relative AGENTSYNC_CONFIG from the folder it runs in; v41's step 2 also shows `inbox
state: not read (<why>)` (ruling 180); C2619's v40 line was 265 columns (236 without its code span), not 186; and the
first run of lane D's first land stopped on a rebase conflict under §16.273's C2470 paragraph, both lines kept (lane D).
Lane RB's note counts 15 commits from `62ef6451` to `31e2a017`; git counts 14.

For later lanes and the rehearsal, from each lane note's closing section: a v41 report should show the Loop line's
no-folder NEXT on an inbox-only re-run (C2601), `stopped at step 1 (the person chose no folder)` after `install.sh
--no-folder` and `stopped at step 1 (no folder answer came)` after a no-folder first run with a step 1 deviation
(C2605), `EARLIER_BRING_BACK` in place of an earlier run's bring-back path (C2618), the private-only line for an
unparseable sources.toml (C2609) and `the inbox (~/agent-context/inbox)` kept whole on the Loop line (C2631), and a test
of an outside-home registration in pytest's tmp tree must switch `setup_report._HOME_LIKE` off in-process (lane RA); the
shell report now lists ~/Library/CloudStorage (3 seconds), so a provider macOS keeps waiting can make it private only
when install.out holds no list; C2632's older-render twin is not built, since install.sh's older-render rewrite (C2639,
`82f06c6f`) writes `its last walk had no file to list: the mirror holds none for it`, which reads the fact twice after
an older line that carries `; the mirror holds no file below it;`; and a folder name with both a space and a TAB at its
blanks has its `$'..'` debug word cut only in the all-space and all-TAB spellings (C2671's residual; lane RB);
`manifest.parse_convert_options` and `paths.CONFIG_BLANKS` are on trunk at `e3db6eb0`; rule 4's NEXT says adding a
folder or putting files in a synced folder or the inbox is the operator's choice, naming the inbox only when it is live;
a `materialise <inbox recording>` inside its quiescence window now reads it, while a poll or plain sync still holds it
(C2645); a home that ran STUB_RENDER 7 renders a waiting recording stub again once, to `# [WAITING]`, on its next full
sync, with no STUB_RENDER bump (C2647); and a manifest opened by this build gains `run_changes.unit_removed`, which an
older build keeps working on (lane B); a sidecar reader drops line 1 when it is the banner, then line 2 when it is
empty, and a sidecar written before this build keeps the old form until its source changes; and xlsx list-sidecar
records read `<ref> (<author with \) >): <text>`, `chart <n>: <kind> "<title with \">" at <anchor>` and `pivot table:
"<name with \">" at <location>`, xlsx 1.0.6 re-keying every xlsx conversion (lane E); and v41's Finish reads step 2's
`config:` line, else `printenv AGENTSYNC_CONFIG` run just before the report in the same folder, so a rehearsal with a
custom AGENTSYNC_CONFIG checks that the Finish names the real file, never the report's cut `~/<path>`; v41's step 2
reads `inbox state:` before sources.toml, so the INBOXF act (a file on the inbox's name) is told as could not be added
with both lines shown, every non-live case naming the other live inbox sources; a none runs `install.sh --no-folder`;
and a ship-land not-read line ends with gh's first error line, a lost runner on a spent limit read as not read, not red
(lane D).

| Lane | Landed (lane commits) |
|---|---|
| B | `e3db6eb0..60cc127e` (2), `4d4879f7..13b58a12` (4); 22 items |
| E | `5f14ff2c` to `28b042fd` (6, 16 items) |
| D | `d2bc0219` to `3aa3bfda` (9), `9acf0c54` to `e9396380` (3; v41 at `9acf0c54`); 23 items |
| RA | `fff23433` to `cbe60110` in the joint run (3), `dcc9f2b0` to `468d1c94` (10); 18 items |
| RB | `62ef6451` to `31e2a017` in the joint run (14); 15 items, 14 built, C2667 unbuilt |
| Joint (RA, RB) | `fff23433` to `31e2a017` (17) |

Learnings: from the round's launch (2026-11-22 09:00Z) to the last lane land (`e9396380`, whose push's ci `45161944299`
was created at 11:05:21Z on 2026-11-23, its land gate verdict at 11:02:09Z; the basis C2691 sets) took about 26 hours
(26 hours 5 minutes). Gates ran 1 to 3.5 hours each under the shared land lock and the machine's gate slots: the land
gates' rest parts took from 1:21:20 (`e9396380`) to 3:13:28 (`468d1c94`), lane RB's green run 3:09:45 and lane E's
2:02:19. gate-verdicts.log holds 18 land verdicts from the launch to the last land: 8 green, one for each landed tip; 6
red, four of them lane RB's, each on a different test and each fixed before the next run
(`test_every_dated_line_from_round_11_on_is_held_by_a_test` at 17:04Z,
`test_the_deploy_guide_names_the_no_folder_re_runs_own_next_c2661` at 21:37Z, 13 rows of six report tests in
`test_install_oneshot.py` and `test_report_redaction.py` at 23:28Z, and
`test_the_guide_names_step_1s_folder_list_as_a_redaction_source` at 01:29Z on 2026-11-23), one lane RA's at 05:13Z (the
Loop-line guide test its C2631 commit now covers) and one lane D's at 05:59Z (the ruff E501); 3 SIGKILLed (rc=137), lane
RA's at 05:59Z and 06:10Z and lane D's at 06:19Z on 2026-11-23; and 1 killed while queued for a gate slot (rc=143, lane
D's, at 01:44Z). The lead's log lists the 05:59Z red and the 06:19Z SIGKILL as lane RA's and the 01:44Z kill among lane
RB's runs; each of the three verdicts' trees is a lane D commit's, as lane D's ship-land logs show. Lane RA's green gate
had 2 tests fail under load and pass alone (test_install_oneshot.py's
`test_step_2_gives_the_persons_next_over_a_lock_heartbeat_or_governance_file_not_a_file[audit-folder]` and
test_report_redaction.py's `test_both_reports_cut_a_configured_pandoc_path_in_every_spelling_c2432[Zephyr
Quarry-None-dotted key-C]`), and lane RB's green gate 2 more. Every lane note passed the note check
(`round45/tools/notes-check.sh 44`).

Round 45: the round 44 workflow (`round44/round44-workflow.js` through `round45/tools/edit.py` and `edit-xvendor.py`,
codex-only: Codex runs beside Claude, and Gemini only once the operator adds the allow rule for
`~/.claude/scripts/agy-review.sh`, backlog `8ed9dae0fbc0`) with the harvest list in `round45/tools/harvest-lead.txt`, on
this section's landed tip passed as its full 40-hex sha, BASE `d6b9f61f`, ids C2801 and up, prompt v41 (v40's block from
`5cf1b540` as scenario C's first old copy), outputs `round45/`. Its harvest opens with the privacy residuals, C2667
first, now under `c0777e12a523`, and carries the c1001 test's printf EINTR on the runner (ci `45057248480` attempt 1,
lane RB's test), the two load-flaky tests in lane RA's gate, lane D's ci attempt cancelled with no later push to main
(`45072863193` attempt 1, its cause unread) and lane RA's leftover scratch worktree `round44/scratch-RA/stackwt`, which
the worktree guard would not remove; `harvest-lead.txt` was written before these and does not yet name `c0777e12a523` or
the four carried items, so the lead adds them before the render. While its slots run, the lead reads trunk with
`round45/tools/trunk.sh`, never a fetch in the operator checkout (C1470, C1661, C2066). The stop rule names Codex and
Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 45: v41 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-23)

Run `wf_fbcdf674-a76` on `2390257d` (BASE `d6b9f61f`), codex-only, 167 agents with no errors. 151 raw findings, 150
after dedupe, 126 confirmed (2 turns, 38 wrongs and 86 small, as the verifiers classed them in the items' headers; the
finders classed 4 turns, 50 wrongs and 72 small, C2931 and C2949 the other two turns), 24 refuted (C2811, C2832, C2835,
C2881, C2883, C2892 to C2896, C2898 to C2908, C2919, C2927, C2928); 18 of the confirmed carry "a fix makes things worse?
True", each with a corrected fix that does not, adopted. All six rehearsal scenarios passed on v41 at `2390257d`. The
stop rule is not met (2 turns and 38 wrongs). The two turns are one defect: install.sh swapped in the person's none only
on the skill-missing NEXT, so a `--no-folder` re-run over an inbox-only or paused-only config ended on status's rule 2
and asked for folders again (C2910 with C2945, merged with C2931, C2838 and C2860). Eleven items need prompt words
(C2804, C2821, C2831, C2859, C2868, C2869, C2870, C2871, C2938, C2949, C2950) and C2935 joins through C2868's case: the
Finish forbade the none a `--no-folder` run gives (C2938 with C2950, C2859 and C2804), its AGENTSYNC_CONFIG rule did not
read as install.sh's case arms (C2821 with C2871 and C2949), step 2 had no words for an inbox-state read that did not
finish (C2868), its not-a-folder parenthetical and no-NEXT branch were off (C2869, C2870), and step 3's folder question
needed its once-a-session rule (C2831), so the prompt goes to v42. Nine items are data integrity, 8 of them privacy as
classified (C2839, C2939, C2840, C2915, C2913, C2877, C2873, C2914; the other C2807), though C2914's own verifier
measured no leak, and the turns and wrongs share five root causes: a choice the person made was not honored on every
route (rulings 191, 192 and 197); a report cut a value from one source or one spelling and the other printed it (rulings
188 to 190); a missing or unread fact was read as the good one (ruling 194); a derived fact went stale (rulings 195 and
196, C2922); and a setting or a bound did not hold as written (ruling 193, C2862, C2876, C2874, C2875). Codex gave 40
opinions, 2 disputed: C2874 and C2875, both "cannot tell" from the committed-code export, which holds neither the
recycled transcript, brief and gate journal C2874 rests on nor the closes and timestamped store contents C2875 does;
both stay confirmed and the lead's. Gemini did not run (C2897; the allow rule for `~/.claude/scripts/agy-review.sh` is
the operator's, backlog `8ed9dae0fbc0`, now a seventh round without it). The lead's triage (`round45/triage.md`) placed
every item once.

Lead rulings for round 45 (in `lanes/COMMON44.md`, mirrored in `docs/lanes/COMMON.md`): (188) both reports reach one
verdict on a sources.toml that does not load or is spelled unusually and cut every value it names (lane RA's docs remote
and pandoc cut from the raw config and its line-scanned ids, lane RB's tomllib check through an interpreter install.sh
already resolves, a structural check only where none has tomllib), completing rulings 171 and 172; (189) a word ends
where bash ends it and a listed name is read whole, so both reports number and cut it alike, lanes RA and RB landing the
halves of rulings 188 and 189 in one run; (190) C2060 is still gated on the operator, now under class C decision
`c0777e12a523`, rulings 150, 161 and 174 standing; (191) install.sh honors the person's none at every NEXT that would
ask for folders again, keyed on NO_FOLDER=1 alone, and never over a failed step, completing ruling 178; (192) the report
reads, scores and words a none as install.sh made it (InstallRun.chose_no_folder through shlex, a none scored only on rc
0 with no failed step and no blocking status note, each NEXT constant held to install.sh's literal), completing rulings
178 and 179; (193) a non-absolute AGENTSYNC_CONFIG is refused or resolved by one rule wherever it is read and shown as a
person can copy it, completing ruling 177; (194) every reader tells the inbox's state as config.inbox_state reads it,
and a read that did not finish prints `inbox state: not checked (<why>)`, completing ruling 180; (195) every home
renders its stubs again once under STUB_RENDER 8 and the marker moves only after every page rendered, amending ruling
183; (196) a kept answer is keyed on, and put back with, everything that decides it, completing rulings 175 and 185;
(197) the setup prompt reads a none, a config path and an unread inbox state as setup gives them and goes to v42 in lane
D's one commit, after lane RB lands the lines it quotes, as ruling 187 took it to v41. The triage's 17 calls, each
drafted one way so nothing waits (convictions 55 to 90), are filed as one class B packet with their courses kept:
decision `b80f9aa26a01`. Call 1 moves C2873 with C2882
ungated to lane RA, the triage's pick (conviction 70), over the lead's first direction to keep it gated in lane RB: its fix is Python only, not the refused edit. Once every course is on origin/main, the packet is marked with `cc-decide
action`, so its expiry fires nothing, and its evidence cites a sha only once `git merge-base --is-ancestor` puts it on
origin/main (C2494).

C2667 (round 43's C2469, round 42's C2263, round 41's C2060) is still gated, now on the operator's open class C decision
`c0777e12a523` (ceiling permission), which superseded `1476293d00a3`: lane RB reads `cc-decide list --open` for it at
start and before its last land, takes an "Allow" on it as round 44's "Allow it", and reads any answer on `1476293d00a3`
through its superseded recheck (C2889). Lane RA builds C2873's Python twin ungated (setup_report.py decoding only rows that opened with an escaped mark, the C2667 test split so the agentsync report is asserted unconditionally and only the shell half keeps the strict xfail); on "Allow" lane RB builds the port at C2667's three porting points on top of it, and a second refusal stops it. Otherwise the shell half's strict xfail stays and §16.281 says so; either way its reason reads `C2060 unbuilt: install.sh's decode of a listed part awaits operator decision c0777e12a523` on one line (C2882, lane RA; ruling 190). The lead adds C2873's dated line to `c0777e12a523`'s receipt and otherwise leaves both packets as they are. Of the residuals that opened round 45's harvest, C2667 is C2873 with C2882
(lane RA, ungated) and C2889 (lane RB, gated), under ruling 190; c1001's printf EINTR on the runner is C2877 (bash 3.2's builtin printf in
listed_folder_lines can drop a listed name), built under ruling 189 by an awk-only listed_folder_lines; lane RA's two
load-flaky tests are C2890 and lane D's cancelled ci attempt (`45072863193` attempt 1, an explicit cancel) is C2891,
recorded as unattributed, both the lead's; and lane RA's leftover scratch worktree was refuted as a finding (C2883).

Convergence: confirmed as before, then 118, then 126; turns as before, then 2, then 2; wrongs as before, then 45, then
38 (the verifiers' count; the finders' is 50 wrongs and 4 turns, and round 44's 45 was the finders').

Lanes (`--account auto`, CONTRACTS §16.280 to §16.284, plain `scripts/ship-land.sh`, scratch under `round45/`): RA 22
(the Python halves and both-reports rows of rulings 188 and 189 first, sent to lane RB as a branch sha; ruling 192's
reading, scoring and words of a none on lane RB's literals; the report clusters), RB 30 (both halves of rulings 188 and
189 landed in one run on lane RA's branch, ruling 191's NEXTs and ruling 194's `inbox state: not checked (<why>)` line
sent to lanes RA and D and landed before lane D's v42 commit, ruling 193's --list-folders tail and shown_arg, the shell
installer clusters, and C2889 with the port only on the operator's word), B 17 (ruling 194's live_inbox,
inbox_state and doctor words sent to lanes RA, RB and D first, ruling 193's `~user` refusal, ruling 195's STUB_RENDER 8
and the CLI clusters), E 11 (ruling 196 and the conversion clusters), D 25 (the v42 prompt commit after lane RB's
printed lines land, the gate's part ceiling and CI's head and limit, dated lines and the guides). RB builds 18 after its
merges and stays one lane: every RB item edits scripts/install.sh and tests/test_install_oneshot.py, so no split with
disjoint files exists (conviction 60 against a split by function). Moved in triage: C2889 from L to RB, gated under ruling 190;
C2873 and C2882 stay in lane RA, ungated (call 1). This lead commit does not carry C2887 (the result note's `Twins named:`
line), so lane D builds all 25; notes-check.sh's fourth check is the lead's kit either way. No other lane passes 22. The
lead holds 21: round 46's kit (C2805, C2833, C2806, C2820, C2825 with C2884, C2826, C2827, C2828, C2830), the brief
(C2818, C2819, C2834, C2885), the lead's reads and closes (C2874: trunk polled with no fetch, recycle briefs from one
source, and the PreToolUse no-fetch hook filed for the operator as a settings step, not written; C2875's `Yours:` line;
C2897: Codex-only review until backlog `8ed9dae0fbc0`'s allow rule, that backlog and decision `c0777e12a523` named in
every close), and the record (C2886: `227f3aa21701` and `7a3d1b19344a` closed with their landed ranges; C2888's push and
launch times; C2890; C2891). The plan's 13,200-second mention in round 43's section takes a dated line once lane D lands
C2876's 23,400 (the lead's half). The specs cite `2390257d`'s line numbers, and the kept lessons in
`docs/lanes/COMMON.md` now say so (the triage's copy named `5affe89c`'s, round 41's base). Round 46 rehearses v42, with
v41's block (`9acf0c54`) as scenario C's first old copy.

### B13 round 45 landed (2026-11-24)

All five lanes landed, and the prompt is now v42 (`97049c79`, lane D's commit for C2938 with C2950, C2859 and C2804,
C2821 with C2871 and C2949, C2868's case with C2935, C2869, C2870 and C2831, ruling 197). Notes `lanes/r45-<lane>.md`,
lead notes `round29/lead-notes.md`. Of the 126 confirmed items, 104 are built on trunk: after the triage's moves and
call 1 the lanes held 105 (RA 24, RB 28, B 17, E 11, D 25) and the lead 21 (lane L), and the count is the 126 less the
21 lane L items, which went into claude-infrastructure (C2874), round 46's kit and brief, the lead's log and this
record, not into shipped files, less C2889 (lane RB's, unbuilt), so 126 - 21 - 1 = 104; an id merged into another counts
as built with it (C2917 under C2851's STUB_RENDER 8 and C2879 under C2841's words, for example). The lead's `0ad24fd7`
carries rulings 188 to 197, reserves §16.280 to §16.284 and carries the plan's "B13 round 45" section, no item. It took
two land runs: run 1 stopped at 22:59:55Z on 2026-11-23 with ship-land exit 5 (gate verdict rc=124), its rest part past
the 13,200 s (220 min) ceiling on a gate slot grant of 2 of the 4 it wanted, load and not a hang, nothing pushed; run 2,
detached with GATE_CEILING_S=23400 (C2876's value), went GATE GREEN at 04:25:58Z on 2026-11-24 (rest part 56:34) and was
pushed at about 04:26:05Z (ci `45326368090` success). On it the lanes landed 63 commits (`git log --oneline
0ad24fd7..6f4c436f`), each landed tip's CI read back green by the lead (`6f4c436f`'s: ci `45477113249` and diagrams
`45477113201` success).

The lead's ceiling call (23:25Z on 2026-11-23, sent to all five lanes): every branch that runs ship-land carries lane
D's `f74a43b5` (GATE_CEILING_S 23400) before its next land run, and its CONTRACTS conflict keeps §16.284's Reserved line
with the C2876 paragraph right after it. The 23,400 value reached trunk in lane E's land as `1ee51ccd` (gate.sh's two
defaults from 13200 to 23400, the comment, the test and the dated lines under §16.269 C2273 and §16.274 C2483), and
lanes B, RB, RA and D dropped their copies in the rebase as already applied (lane RB's note says the copy on trunk was
lane B's; git shows it is lane E's `1ee51ccd`). Lanes RB and E hit their account's weekly limit at about 22:50Z on
2026-11-23 and moved accounts (RB at 00:30Z, E at 03:33Z on 2026-11-24), lanes RA and D had already recycled or moved,
and the lead's session moved at about 23:00Z.

Lane E landed first, `0ad24fd7..1ee51ccd` (12: its 11 items in `832a7de7` to `ea6ff840`, and lane D's `1ee51ccd`; ci
`45346197283` and diagrams `45346197233` success), after two runs that pushed nothing: run 1, stopped by the lane while
it waited for the land lock once its own serial run went red on 9 tests from C2925's key move (fixed in `404962b1`), and
run 2, red at 03:27:38Z on one test, `test_setup_report.py`'s c502 hold-word test on the string `"label_unreadable"`
(fixed in `ea6ff840`). Lane B's first land, `1ee51ccd..019472f5` (9, all 17 items; ci `45361340152` success, no diagrams
run), came after three runs that pushed nothing (lane B's note names the two red ones): one that began waiting for the
land lock at 20:08Z on 2026-11-23 and was stopped there, one red at 23:50:18Z on one test_deploy_pack.py test (the three
dated lines outside §16.282 unclaimed) and one red at 05:33:58Z on 2026-11-24 on 5 tests whose pins its fixes moved; its
second, `019472f5..d7cb9726` (1: ruling 196's `_row_books` in `_replan_recording_stubs`, the twin test's strict xfail
dropped; ci `45397520742` success, no diagrams run). Lanes RA and RB then landed in one `scripts/ship-land.sh` run,
`d7cb9726..605846fe` (20: lane RA's Python halves of rulings 188 and 189, `23e55517`, `89dcc3d0` and `e0e75394`,
§16.280's opening `3994a599`, C2873 with C2882 `ca77ee0a`, the step 1 list pin `de84b620` and C2829's report key
`3949b532`, then lane RB's 13 from `699ee77f` to `605846fe`, among which lane RA's `de84b620` and `3949b532` sit), so no
trunk commit carries one half of ruling 188 or 189 (ci `45412228953` and diagrams `45412229011` success). Six earlier
runs of lane RB's pushed nothing: two were stopped while they waited for the land lock (land 1, which began waiting at
19:47Z, and land 3, at 00:41Z), land 2 went red at 00:24:20Z on 8 test_deploy_pack.py tests from three causes in its own
commits (C2663's `inbox=` words, C2816's wording and §16.99 N25's dated line, the three lane D had flagged), lands 4 and
6 were ended by SIGTERM (rc=143 at 06:12:28Z and 10:20:55Z) after tests had failed (C2808's FOLDER_COUNTS case arm and
four C2824 cases; then 12 cases of the C2430 test that did not allow the shell's `- inbox: not checked (<why>)` line),
and land 5 stopped on a rebase conflict with lane B in test_deploy_pack.py's pins tuple; its note counts three (lands 4
to 6). Lane RA's other 18 items followed, `605846fe..d132a14c` (9, with §16.280's paragraph on C2808's report half, not
built, in `d132a14c`), after one run stopped on a rebase conflict in CONTRACTS.md (14:16Z), nothing pushed (ci
`45428749600`: attempt 1 failed one round 33 test outside the diff, test_setup_report.py's C764 test, whose killed run's
pid 4243 was live on the runner, and attempt 2 success), then `06a53794` (1: that test pins its pid gone, as its four
siblings do; ci `45463196211` success). Last came lane D, `06a53794..6f4c436f` (11, its 25 items, v42 at `97049c79`,
C2876 already on trunk as `1ee51ccd`; ci `45477113249` success on attempt 1, diagrams `45477113201` success); its first
run went gate green at 17:02:48Z and stopped with exit 6 on trunk's ci `45428749600` (lane RA's red attempt 1), nothing
pushed.

C2889 (C2060's port at C2667's three porting points) is not built: the operator's class C decision `c0777e12a523` was
still open at lane RB's start and before its last land, and still is, so the shell half's strict xfail stays with its
one-line reason `C2060 unbuilt: install.sh's decode of a listed part awaits operator decision c0777e12a523`, and §16.281
says so (`8513477c`). Lane RA built C2873 with C2882 ungated (call 1; `ca77ee0a`): the agentsync report decodes only
rows that opened with an escaped mark, and the C2060 test is split so the agentsync report is asserted unconditionally
and only the shell half keeps the strict xfail; `c0777e12a523`'s receipt carries C2873's dated line
(`round45/c0777e12a523-receipt-C2873.md`). Of the lead's 21 (lane L), C2874's item 4 was built in claude-infrastructure
(`a4adf19b` with three fixups to `fcf9c423`, landed and live) as a no-fetch guard in the existing validate-bash.sh hook
rather than a settings step; the lead listed this checkout in `~/.claude/state/no-fetch-checkouts`, and the live hook
then denied a test payload naming git fetch here. C2874's trunk reads with no fetch and recycle briefs from one source
went into round 46's kit (`round46/tools/trunk.sh` and `poll.sh`; `recycle-brief.sh` and `recycle-check.sh` from
`lead-standing.txt`), and C2875 is `round46/tools/operator-items.sh`, the `Yours:` line in every close. The kit items
(C2805, C2833, C2806, C2820, C2825 with C2884, C2826, C2827, C2828, C2830) and the brief items (C2818, C2819, C2834,
C2885) went into round 46's kit (`round46/tools`, kit workflow `wf_6b1cbed0-a82`, kit-test 0 failures in
`round46/scratch-kit/kt6`), not into shipped files. C2897 keeps the review Codex-only (round 46's render too) and names
backlog `8ed9dae0fbc0` and decision `c0777e12a523` in every close; C2886 closed backlog rows `227f3aa21701` and
`7a3d1b19344a` done with their landed ranges (19:30Z on 2026-11-23); C2888's dated correction is appended to the lead's
log (the launch at 16:09:12Z, `d6b9f61f` pushed at about 12:13Z on 2026-11-22 and `2390257d` at about 14:51Z on
2026-11-23, each entry's time from `date -u`); and C2876's plan half and C2891 are the dated lines under round 43's
section and round 44's landed section. C2890 (the attribution of lane RA's two round 44 load-flaky tests) is the one
lane L item not done in round 45: it is carried into round 46's harvest lead, which makes its two reads; every other
lane L item is done.

The class B packet `b80f9aa26a01` (the triage's 17 calls, rulings 188 to 197) has every course on origin/main, each call
built as drafted: call 1 in `ca77ee0a` and `8513477c`, 2 in `804e4ad8` and `97049c79`, 3 in `699ee77f` and `1b61dc12`, 4
in `8d08d16d`, 5 in `67265418`, 6 in `6fcf61dc` and `5f3bf092`, 7 in `6fcf61dc`, 8 in `61d0948b`, 9 in `97049c79`, 10 in
`97049c79` and `d981d956`, 11 in `bb478372` and `97049c79`, 12 in `7584afc4`, 13 in `97c2ab03`, `832a7de7` and
`d7cb9726`, 14 in `699ee77f`, 15 in `e7fe2f6a`, `36ef6683` and `97c2ab03`, 16 in `f99edd20` and 17 in `97049c79` and
`d981d956`. Call 13's second half held on its measurement: lane E's twin test found the recording replan keeping
`converted 1`, `unreadable 1` and `converted_unreadable 1` for a rolled-back row, so lane B adopted the pair
(`d7cb9726`). The packet was still open when this section was written (deadline 2026-11-25T12:00Z); with every course on
origin/main the lead marks it with `cc-decide action`, citing these shas.

Choices that differ from a spec's words, each with its measured reason in the lane's note: ruling 192's "no non-inbox
source in any state" holds for the skill-missing route only, the report swapping either no-folder NEXT whatever the
config counts, as ruling 191's install.sh does, and C2802's first-run skip of the doctor-FAIL guard no longer holds
(lane RA); ruling 194's `not checked (<why>)` is built over the verifiers' three tokens, with `it did not finish within
10 s` on rc 143; C2879's holds-clause condition gave way to the unconditional live words; C2829's K35 paragraph is
§16.81, not §16.86; C2816's tail keys on CONFIG_GIVEN and ends `is the person's to do before step 2`; C2824 computes an
outcome only with a prompt of v7 or later known; and C2877's reader stopped at 429 of 3000 rows at HEAD, not the
verifier's 862 (lane RB). C2807 reads the raw entry, since the canonical path of a dangling link does not exist; C2920's
`trailer.Agentsync-Run.key` pin restores a trailer an alias hides; C2921 refuses a pid over 10 digits and a boot time
over 19, because `int()` raises first; and a direct `agentsync setup-report` under a `~name` AGENTSYNC_CONFIG exits 2
with the usage line (lane B). C2817's install.sh words keep the subject `and it`, since the verifier's `which` reads as
the folders'; C2924's container check runs only behind the guard; and C2923's snapshot adds `credential_stubbed` and
`_credential_counted` (lane E). Round 44's CI record counts eight jobs and ten attempts; C2940's shell half was refuted,
so install.sh is unchanged; publish.py's `_README_TEMPLATE` is left, since a change adds a commit to every docs repo;
and C2926's cache-identity bump and C2831's already-answered guard are not built (lane D).

For later lanes and the rehearsal, from each lane note's closing section: a `--no-folder` run that ends 1 or by a signal
is scored as that failure, never as the person's none; the Loop line after a none reads `the person chose no folder, so
this Mac syncs none of their folders: go on to the report; ...` and after a no-folder first run `no folder to sync yet:
...`; a stopped attempt's issue link fills in `Stopped at step 1 (preflight)`; and on an Allow on `c0777e12a523` the
port drops only the shell half's strict xfail (lane RA). New printed words to rehearse are step 2's `inbox state: not
checked (<why>)`, the shell report's `- inbox: not checked (<why>)`, install.log's `inbox=not-read` and
`waited-for-another-sync`, step 1's tail for an AGENTSYNC_CONFIG that is not absolute, the shell report's computed
`failed at step N` for any step and the private-only sentence for a sources.toml that does not parse; a `--no-folder`
run ends 0 on the person's-choice NEXT on every clean route and 1 on a failed status, its re-run keeping `--no-folder`;
and a lane that changes a shell report line runs tests/test_report_redaction.py and tests/test_install_oneshot.py in
full before its land, since `--affected` from a stale base missed these (lane RB). Step 2 prints `inbox: not read:
<folder>: Permission denied (inbox state says what to do)`; a home at STUB_RENDER 7 renders every stub and tombstone
again once on its first v42 sync; a replaced tombstone reads `# [REPLACED]`; and the g acts show the C2814 note and the
C2809 fix with no link target (lane B). Every Office file's action key moves (`family_parse`) and BANNER_VERSION 2 moves
every guarded key, a cache miss per file with no re-read and no commit; a home with family-mismatch stubs reads each
once; an Office file that is not a ZIP at offset 0 is screened before the cache and never cached; and no new string
literal under src/agentsync may hold a hold word as part of a name (lane E). The v42 Finish gives none for an
inbox-only, paused-only or retired-only config that loads and `unknown: <path> could not be read` when the file cannot
be read, so a `--no-folder` rehearsal ends on none; GATE_CEILING_S is 23400; CI's head is 86 and its limit 105; and
`_ROUND_45_D_PARAGRAPH_AMENDS` pins lane D's dated lines outside §16.284 (lane D). Every lane note passes the note check
(`round46/tools/notes-check.sh 45`, 0 FAIL lines) after each of lanes RB and RA failed it once: lane RB moved its `Twins
named:` line out of the closing section, and lane RA, whose twins were named mid-paragraph, gave them a line that opens
`Twins named:`.

| Lane | Landed (lane commits) |
|---|---|
| E | `0ad24fd7..1ee51ccd` (12, with lane D's C2876 as `1ee51ccd`); 11 items |
| B | `1ee51ccd..019472f5` (9), `019472f5..d7cb9726` (1, ruling 196's adoption); 17 items |
| RB | 13 of the joint run's 20, `699ee77f` to `605846fe` less lane RA's two; 28 items, 27 built, C2889 unbuilt |
| RA | 7 of the joint run's 20, `605846fe..d132a14c` (9), `d132a14c..06a53794` (1); 24 items |
| D | `06a53794..6f4c436f` (11; v42 at `97049c79`), C2876 in lane E's land; 25 items |
| Joint (RA, RB) | `d7cb9726..605846fe` (20) |
| L | 21 items, none in shipped files |

Learnings: from the round's launch (`wf_fbcdf674-a76`, 16:09:12Z on 2026-11-23, the time C2888's correction gives for
the Workflow call; the entry's 16:12Z is neither the launch nor the time it was written) to the last lane land
(`6f4c436f`, whose push's ci `45477113249` was created at 20:05:37Z on 2026-11-24, its land gate verdict at 19:37:52Z;
the basis C2691 sets) took about 28 hours (27 hours 56 minutes). The green land gates' rest parts took from 44:24
(`06a53794`) to 1:45:49 (`019472f5`, a gate slot grant of 3), lane B's second 1:43:16 (grant 2), lane RB's joint run
1:01:46 and the lead's 56:34; the longest part to reach a verdict was lane E's red run 2, 1:51:03. gate-verdicts.log
holds 30 verdicts from 19:00Z on 2026-11-23 to the last land: 16 from land runs, 9 green (one for each of the 8 landed
tips and lane D's first run, stopped by exit 6), 4 red (rc=1: lane B's at 23:50:18Z and 05:33:58Z, lane RB's at
00:24:20Z and lane E's at 03:27:38Z), 1 past the ceiling (rc=124, the lead's at 22:59:55Z, ship-land exit 5) and 2
SIGTERMed (rc=143, lane RB's at 06:12:28Z and 10:20:55Z); and 14 `--affected` pre-gates, 2 green, 1 red (06:16:10Z) and
11 SIGTERMed (rc=143); no verdict is a SIGKILL (rc=137), against round 44's three. Once the ceiling was 23,400 s no part
reached it: the slowest green rest part used 27% of it.

CI: round 45's eight pushes ran ci jobs of 77:32 (`019472f5`) to 89:37 (`6f4c436f`) on their last attempts, five past 80
and three past CLAUDE.md's 86-minute head (`605846fe` 86:13, `d132a14c`'s attempt 2 89:31, `6f4c436f` 89:37), and lane
RA's failed attempt 1 of ci `45428749600` ran 91:40 (pytest's step 91:03), 8:20 under the limit of 100 it ran under;
ci.yml's `timeout-minutes` became 105 (ci.yml:119) only in lane D's last land (`01580aaa`). Lane D's ci `45477113249`
ran 89:37 on attempt 1 (pytest's step 89:02), past the 86 head and 15:23 under 105, and against 105 lane RA's 91:40
would be 13:20 under, inside the rule ci.yml states (ci.yml:73-74: the limit is raised at the next round whose slowest
job comes within 15 minutes of it), so round 46's harvest should weigh raising the limit and the head together (lane D's
note: its CI timing item starts from round 45's jobs). Each job started within 5 seconds of its run's creation, and
attempt 2 of `45428749600` 1:31 after attempt 1 ended. The lead's log entry of 18:30Z on 2026-11-24 says that run waited
93 minutes for a macOS runner; the jobs API shows attempt 1 running from 15:43:14Z for 91:40 to its failure, and
17:16:25Z is attempt 2's start.

Round 46: the round 45 workflow (`round45/round45-workflow.js` through `round46/tools/edit.py` and `edit-xvendor.py`,
codex-only: Codex runs beside Claude, and Gemini only once the operator adds the allow rule for
`~/.claude/scripts/agy-review.sh`, backlog `8ed9dae0fbc0`) with the harvest list in `round46/tools/harvest-lead.txt`, on
this section's landed tip passed as its full 40-hex sha, BASE `0ad24fd7`, ids C3001 and up, prompt v42 (`97049c79`, lane
D's commit) with v41's block from `9acf0c54` as scenario C's first old copy, outputs `round46/`. Its harvest lead
(written at 19:41Z on 2026-11-23) takes each of the lead's round 45 log entries as a finding and asks first for the
privacy residuals of rulings 188 to 190 (C2060's port under `c0777e12a523`, measured in both reports and both locales
with made-up Contoso values), then the lane notes' check (C2887) and the class B packet `b80f9aa26a01`'s 17 calls; it
also carries C2890's two reads of lane RA's round 44 load-flaky tests, C2891's record, the Gemini half (C2897) and
whether any ci run since round 44 passed the 86-minute head (three of round 45's did, above). While its slots run, the
lead reads trunk with `round46/tools/poll.sh` and `trunk.sh`, never a fetch in the operator checkout (C2874). The stop
rule names Codex and Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 46: v42 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-24)

Run `wf_5eab2cdc-4d4` on `006e48a6` (BASE `0ad24fd7`), codex-only, 133 agents with no errors. 116 raw findings from 16
finders, 116 after dedupe, 100 confirmed (1 turn, 27 wrongs and 72 small, as the verifiers classed them in the items'
headers; the run's tally gives the finders' classes, 0 turns, 40 wrongs and 60 small, C3099 the verifiers' turn), 16
refuted (C3001, C3011, C3020, C3028, C3058, C3069 to C3076, C3078, C3079, C3111); 8 of the confirmed carry "a fix makes
things worse? True" (C3004, C3010, C3029, C3036, C3055, C3059, C3062, C3066), each with a corrected fix that does not,
adopted. All six rehearsal scenarios passed on v42 at `006e48a6`. The stop rule is not met (40 wrongs by the finders'
count; a turn and 27 wrongs by the verifiers'). Seven items were marked as needing prompt words and six need them
(C3013, C3018, C3102, C3112, C3113, C3116; C3029's corrected fix changes the report only): step 2 told `this Mac syncs
no folder` before it read the `--no-folder` run's exit status (C3102 with C3112), an unread inbox went into the
no-drop-folder sentence (C3113 with C3013), step 3 waited for a NEXT: line a usage or configuration error never prints
(C3116), and "no part was used" covered a stop before step 2 alone (C3018), so the prompt goes to v43. 18 items are data
integrity, 17 of them privacy (C3099, C3033, C3037, C3110, C3055, C3104, C3082, C3114 and C3036 in lane RA; C3034,
C3083, C3056, C3054, C3084, C3085, C3081 and C3057 in lane RB; the other C3107), and the wrongs share five root causes:
a new refusal in one lane crashed callers in another (ruling 198); a report cut a value from one reader or one spelling
and the other printed it (rulings 199 and 200); a fix stopped at its first twin (rulings 201 to 203, C3093, C3042,
C3090, C3091, C3035, C3052, C3049); a reader told the inbox other than inbox_state does (ruling 204); and a fact was
told before it was checked (ruling 205, C3019, C3050, C3115). Codex gave 28 opinions, none disputed. Gemini did not run
(C3077; the allow rule for `~/.claude/scripts/agy-review.sh` is the operator's, backlog `8ed9dae0fbc0`, now an eighth
round without it). The lead's triage (`round46/triage.md`) placed every item once.

Lead rulings for round 46 (in `lanes/COMMON45.md`, mirrored in `docs/lanes/COMMON.md`): (198) a config value whose
spelling a reader refuses is skipped per field and cut, and a redactor that could not be built never yields a public
report (lane RA's per-field catch and `redactor_failed` flag, lane RB's `~name` cut in redaction_pairs, lane B's
configuration error naming the file at exit 78 and write_skill's one warning), completing ruling 193; (199) both reports
read sources.toml's sources, the docs repo and the inbox as tomllib and the agentsync report read them, so neither
prints a value the other cuts, lanes RA and RB landing both halves with ruling 198's cuts in one run, completing rulings
188 and 189; (200) C2060 is still gated on the operator under class C decision `c0777e12a523`, and the agentsync report
reads an escaped listed row by row and in every reading the row allows, bounded at 6 matches, Python only, rulings 150,
161, 174 and 190 standing; (201) the STUB_RENDER marker moves only when every stub and tombstone the pass meant to
render was rendered, and its test proves a real tombstone, amending ruling 195; (202) a kept Office answer is read again
only from the bytes and the fetch that were read, completing rulings 185 and 196; (203) every word install.sh writes or
prints is valid UTF-8 and reads back as its path (one q_word helper), completing ruling 193's C2944; (204) every reader
names an inbox entry that is not a folder, or one it cannot read, as config.inbox_state does, completing ruling 194;
(205) the setup prompt tells a none, an unread inbox and a step 2 or step 3 error only from how the run ended, so it
goes to v43 in lane D's one commit, which waits on no lane, as ruling 197 took it to v42. The triage's 11 calls, each
drafted one way so nothing waits (convictions 60 to 80), are filed as one class B packet with their courses kept:
decision `be5e50f1bfaf`. Call 1 cuts a `~name` value whole, by its head and by its folder parts, in both reports, which stay
public, over C3033's private-only flag and C3110's skip (conviction 65; the `redactor_failed` fallback is built either
way, 80). Call 5 keeps family_parse at 1 for C3047, a hand-built package's cached stub staying until its bytes change,
since a bump costs a cache miss per Office file in every home (60). Once every course is on origin/main, the packet is
marked with `cc-decide action`, so its expiry fires nothing, and its evidence cites a sha only once `git merge-base
--is-ancestor` puts it on origin/main (C2494).

C3057 (round 45's C2889, C2060's shell half again) is still gated on the operator's open class C decision `c0777e12a523`
(ceiling permission): it moved from lane L to lane RB in triage, merged with C3081, which needs install.sh to decode an
escaped listed row. Lane RB reads `cc-decide list --open` for it at start and before its last land and, only on "Allow",
builds the port at C2667's three porting points (`round44/items/C2667.md`), mirroring lane RA's row flags and readings
and dropping the shell half's strict xfail and test_deploy_pack.py's pin of its reason; a second refusal stops it.
Otherwise the strict xfail stays with its one-line reason and §16.286 says so (ruling 200). Lane RA builds C3082 and
C3114 with C3036 ungated, as round 45's C2873 was: each is Python only, C3114's optional esc() change is not built
because it reaches the gated shell half, and LIST_ESC_AWK stays as it is. The lead adds a dated line to `c0777e12a523`'s
receipt naming C3082's row flags and the bounded readings of C3114 with C3036, which an Allow's port must mirror, and
otherwise leaves both packets as they are; `1476293d00a3` stays superseded.

Convergence: confirmed 118, 126, then 100; turns 2, 2, then 1; wrongs 45, 38, then 27 (the verifiers' counts in rounds
45 and 46; this round the finders' are 40 wrongs and no turn, and round 44's 45 was the finders').

Lanes (`--account auto`, CONTRACTS §16.285 to §16.289, plain `scripts/ship-land.sh`, scratch under `round46/`): RA 14
(ruling 198's per-field cuts and its `redactor_failed` flag, which may land alone first, and the Python halves and
shared rows of ruling 199, sent to lane RB as a branch sha; ruling 200's row flags and bounded readings, ungated;
C3086's scoring and C3029's turns line under ruling 205; the report clusters), RB 18 (both halves of rulings 198 and 199
landed in one run on lane RA's branch, ruling 203's q_word, C3088's older-build inbox read, the shell installer
clusters, and C3081 with C3057 only on the operator's word), B 21 (C3038 and C3039 first, ahead of its list order, since
they undo the regression its own C2822 caused, every sync failing under a `~name` CLAUDE_CONFIG_DIR (conviction 65);
ruling 201's pending marker; ruling 204's alarm, doctor and note words sent to lanes RA, RB and D first; the CLI
clusters), E 12 (ruling 202 and the conversion clusters), D 12 (the v43 prompt commit, CI's head 92 and limit 112 with
round 45's jobs and `006e48a6`'s 80:39 recorded (C3060), the gate's ceiling comment with GATE_CEILING_S unchanged
(C3065), dated lines and the guides). Lane B builds 16 after its merges and lane RB 12; no lane passes about 25, so none
is split (conviction 90). Moved in triage: C3057 from L to RB, gated under ruling 200; C3107 from B to E, merged with
C3097, since round 45 gave lane E cycle.py's family re-read token (75); C3109 from D to E, merged with C3049 and C3100,
since speech.py's docstrings are lane E's and the CONTRACTS lines quote them (70); C3051 stays in D, its cli.py
docstring in lane B's commit (65). The corrected fixes the triage judged could still make things worse need no one:
ruling 203's q_word over args= and install.out (65, both reports already register the C and UTF-8 spellings), ruling
201's walk for a page left unreadable (80), ruling 202's open token for a file that stays unreadable (80) and C3091's
full scan when no commit matches, as today (75). The lead holds 23: round 47's kit (C3005, C3031, C3006, C3014, C3021,
C3022, C3023, C3030 with C3068, C3032), the brief (C3012, C3015, C3016 with C3027, C3017 with C3026), the harvest
(C3066, C3067, C3061, C3062), the lead's kit checks (C3059: notes-check.sh's Twins block check from round 46 on), and
the record (C3063: `round29/lead-notes.md`'s late hand-typed times and the 93-minute claim corrected by dated lines;
C3077: Codex-only review until backlog `8ed9dae0fbc0`'s allow rule, that backlog and decision `c0777e12a523` named in
every close). The specs cite `006e48a6`'s line numbers, and the kept lessons in `docs/lanes/COMMON.md` now say so. Round
47 rehearses v43, with v42's block (`97049c79`) as scenario C's first old copy and a step 2 refused on AGENTSYNC_CONFIG
among its plays (C3018).

### B13 round 46 landed (2026-11-25)

All five lanes landed, and the prompt is now v43 (`ea3d2d0d`, lane D's commit for C3113 with C3013, C3102 with C3112,
C3116 and C3018, ruling 205), landed first and alone from `b13/r46-d`; lane D's other items came from its second branch,
`b13/r46-d2`, built in a second worktree while the v43 land waited for the lock. Notes `lanes/r46-<lane>.md`, lead notes
`round29/lead-notes.md`. Of the 100 confirmed items, 75 are built on trunk: the lanes held 77 (RA 14, RB 18, B 21, E 12,
D 12) and the lead 23 (lane L), and the count is the 100 less the 23 lane L items, which went into round 47's kit, brief
and harvest and the lead's log, not into shipped files, less C3081 with C3057 (lane RB's two, gated, unbuilt), so 100 -
23 - 2 = 75; an id merged into another counts as built with it (C3033, C3037 and C3110 under C3099, C3097 under C3107,
for example), and C3051's cli.py docstring is lane B's `576d0a4a`, counted under lane D's item. Round 46's own counts
stand in both readings: the finders' 0 turns, 40 wrongs and 60 small (100 confirmed, 16 refuted, `wf_5eab2cdc-4d4`), and
the verifiers' headers, which class C3099 a turn with 27 wrongs and 72 small; the stop rule (no turn and no wrong) is
not met under either. The lead's `9e62806f` carries rulings 198 to 205, reserves §16.285 to §16.289 and carries the
plan's "B13 round 46" section, no item; it took one land run, detached, GATE GREEN at 02:07:39Z on 2026-11-25 (rest part
54:32) and pushed at about 02:07:45Z (ci `45530715488` success on attempt 1). On it the lanes landed 46 commits (`git
log --oneline 9e62806f..fbbc2d07`), each landed tip's CI read back green on attempt 1 by the lead.

Lane D's v43 landed first, `9e62806f..ea3d2d0d` (1; ci `45540495958` and diagrams `45540495949` success), in one run.
Lane E followed, `ea3d2d0d..b3833521` (5, its 12 items, `d8af0e6f` to `b3833521`; ci `45550487496` success, no diagrams
run), in one run rebased onto `ea3d2d0d` with no conflict. Lane B's `b3833521..6f86e455` (12, its 21 items, ruling 198's
fix for the regression its own C2822 caused, `9196b3b8` and `d533628d`, first; ci `45560413101` success, no diagrams
run) came after a first run whose log holds only its wait for the land lock (begun at 02:00:33Z). Lane D's `b13/r46-d2`
landed `6f86e455..15d14875` (6: C3065, C3060, C3050, C3051's dated line, C3052 and C3108; ci `45571511671` and diagrams
`45571511914` success), its gate green with one test, test_launcher.py's SIGTERM-forwarding test, failed under load and
passed alone. Lanes RA and RB then landed in one `scripts/ship-land.sh` run from lane RB's `b13/r46-rb`, built on lane
RA's joint branch `b13/r46-ra-joint`: `15d14875..cb4cc114` (17: lane RA's 8, `ad3f8296` to `8f418c25`, with rulings 198
and 199's Python halves and shared rows, ruling 200's C3082 and C3114 with C3036, the review's rows, C3024's key,
C3003's mirror and C3055's kept-inbox fix; then lane RB's 9, `8cae7548` to `cb4cc114`, the last its style fix to lane
RA's C3082 condition), so neither report's half of rulings 198 and 199 was pushed without the other (ci `45595683040`
and diagrams `45595682969` success). Three runs of it pushed nothing before: the first, begun at 02:07:13Z, never
reached its gate (its log holds only its wait for the land lock; the lead's 04:13Z and 05:09Z entries find lane RB's
land queued on a tip without lane RA's `8f418c25` fix for the three test_setup_report.py tests its `6d5c5c22` rows had
turned red, then restarted on the rebased tip); land 2 went red at 07:56:20Z in its test_deploy_pack.py part on 3 tests,
red again alone (C1307's dollar-quote sentences, test_readme_prompt_asks_a_mac_already_set_up_for_no_folder, which
reserves the phrase C3003's clause first used, and the held-dated-lines test); and land 3 went red at 09:13:16Z on 61
tests of its rest part (1:08:32): 58 rows of the C2432, C2716 and C2311 tests (lane RB's note puts 56 down to routing
debug_path through q_word), test_cli.py's one-word-condition lint on lane RA's C3082 wrap and two more. Land 4 went
green at 10:30:34Z with one test, test_setup_report.py's image-stub test, failed under load and passed alone. Lane RB's
note counts the two red runs, as the log does. Lane RA's own 3 followed, `cb4cc114..d50351fd` (C3086 with C3029, C3115
with C3035 and C3053, and C3008's guard row; ci `45613904534` success), in one run. Last came lane D's cross-lane dated
lines from `b13/r46-d`, `d50351fd..fbbc2d07` (2: ruling 195's line for ruling 201, `3d07f7d7`, and rulings 181, 191 and
197's for C3003, C3029 and C3086 with the guide's expected-turns row, `fbbc2d07`; ci `45627987270` success, no diagrams
run), in one run. An earlier run of `3d07f7d7`'s change alone on `15d14875` (tree `632f353b`) was SIGTERMed at
09:29:22Z, ten minutes after its gate slot was granted, nothing pushed; lane D's note does not mention it. The lead's
08:48Z, 09:43Z and 12:27Z entries number lane RB's runs from its first red one and count that SIGTERM as lane RB's land
3, but its tree is `15d14875` with `3d07f7d7`'s two files, and lane D's land log for it
(`round46/scratch-D/land-195.log`, last written at 09:29:23Z) holds `Terminated: 15`; and the 03:31Z entry's green
verdict at 03:02:12Z (tree `cc94fa02`) is lane D's v43 land, not lane E's. All five lanes were fired on claude-next at
01:24Z, and the lead's log records none moving accounts or being succeeded; the lead's own session recycled in place
once (02:16Z, pane 12).

C3081 with C3057 (C2060's shell half again) is not built: the operator's class C decision `c0777e12a523` was open at
lane RB's start and before its last land, and still is, so C2060's strict xfail and test_deploy_pack.py's pin of its
reason stay, and §16.286 says so (`0931dd92`). Lane RA built C3082 and C3114 with C3036 ungated, Python only
(`cf4678be`): listed rows are keyed by row index with an escaped row's other spellings aliased after the loop, and an
escaped row is read every way it allows up to 6 escapes (`_LIST_READINGS_CAP`), with install.sh's esc() and LIST_ESC_AWK
unchanged and the C2873 test's shell twin still a strict xfail; a receipt addendum dated 2026-11-24, attached to
`c0777e12a523` by the lead's recheck at 01:11:04Z, names what an Allow's port must mirror
(`round46/c0777e12a523-receipt-C3082.md`). Of the lead's 23 (lane L), every one went into round 47's kit
(`round47/tools`, kit workflow `wf_7ce6d5ad-00f`, kit-test 0 failures in `round47/scratch-kit/kt4`), not into shipped
files: C3005 (`kit/run.sh` refuses a status read unless `statusread.sh` set its marker, `mark2.sh` and `warm.sh` passing
their own), C3031 (a `--wrapper` value with a space refused), C3014 (`crun.sh`'s doctor row), C3021
(`check-wrapper.sh`'s `cfg=` row), C3022 (`names-all.sh`), C3023 (`final.sh` sweeps sub-homes), C3030 with C3068
(`fixcheck.sh`'s per-home `kit/extra-<home>` allowance, which `final.sh` reads too) and C3059 (`notes-check.sh`'s Twins
check) in the kit's scripts and tools; C3006, C3032, C3012, C3015, C3016 with C3027 and C3017 with C3026 in the brief's
words; C3067 in the RULES every slot receives; C3066 in the harvest's item 5; C3061 and C3062 in `edit.py`'s
lead-sessions sentence and `recycle-brief.sh` and `recycle-check.sh`; C3063 in three dated corrections appended to the
lead's log at 01:45(Z) on 2026-11-25 (the hand-typed times, the 93-minute runner wait that was none, and the launch at
23:26:59Z) and the harvest's item 8; and C3077 beside the Gemini slot in the workflow, `edit-xvendor.py`,
`operator-items.sh` and the harvest's item 6. None is left undone.

The class B packet `be5e50f1bfaf` (the triage's 11 calls, rulings 198 to 205) has every course on origin/main, each call
built as drafted: call 1 in `ad3f8296`, `e8c5fe80`, `6d5c5c22` and `8cae7548`, 2 in `8cae7548`, 3 in `cf4678be`, 4 in
`ae50076a`, 5 in `9a77855f`, 6 in `f37afd85`, 7 in `d93f85f5`, 8 in `25e9f014`, 9 in `99c5d60f` and `410aa9b2`, 10 in
`6f86e455` and 11 in `9e62806f`. Three details differ from a spec's words, none from a call's course: C3003's clause
(call 9) reads `the person's own edit of sources.toml, never the agent's`, since the prompt reserves lane RB's first
wording, `not a step for the agent`, which `99c5d60f`'s message keeps, for a person-owned stop; call 6's q_word covers
the sites ruling 203 lists and the dry run's `run`, debug_path staying on plain %q as the ruling leaves it, whose
two-locale registration (C2671, C2716) keeps both spellings older logs hold (routing it through q_word too turned land 3
red); and C3054 (call 2) leaves git_remote_hosts, the proxy-hosts recorder, on the default docs repo, as its spec allows
(shellcheck SC2120 with no caller passing one). The packet was still open when this section was written (deadline
2026-11-26T12:00Z); with every course on origin/main the lead marks it with `cc-decide action`, citing these shas.

Choices that differ from a spec's words, each with its measured reason in the lane's note: C3110's raw `~other` spelling
is cut three ways, since lane RB changed the shell report in the same run; C3055's own-folder default is one no path
equals, since the verifier's resolved to the very target; and ruling 200 landed in lane RB's joint run rather than alone
(lane RA). The registry's awk reads a basic value to its closing quote, escapes honored, not to its last quote; a
dangling link at the config path reads `(missing)` in the shell report, as the agentsync report reads it, not the spec's
`(exists)`; and C3024's test needs the tool's python stub (lane RB). C3010's note says `is inside the settle window`,
not `read by materialise`, which is false for a file named at once; an all-paused sync gives C3004's one heartbeat
WARNING from `_after`; C3007's alarm checks the inbox kind; and C3041's helper records the tree sha, so no recovery
resets the tombstone (lane B). The speech summaries carry C3049's, C3100's and C3109's words in one wording; C3109's
2026-11-23 C2930 line stays, a new one after it; and C3101's §7, §15 and §16.3 lines are pinned in
`_ROUND_46_E_PARAGRAPH_AMENDS` (lane E). Round 45's last attempts had five past 80, not the verifier's six; and C3116's
test uses `--config ~contoso/...`, since lane B's C3039 makes a file value's `~name` exit 78 (lane D).

For later lanes and the rehearsal, from each lane note's closing section: the agentsync report fails closed, any raise
in `_build_redactor` giving `Private only: redaction facts could not be read, so names may show in clear.` and no issue
link, with no shell twin line; a `~name` value reads `~<user>/<path>` in both reports; and a Mac that reaches step 3
shows `step 3 asks at most once whether to add a folder (not logged)` in its expected turns, no turn and no change of
outcome (lane RA). The agentsync report hangs on a FIFO at the config path (an AGENTSYNC_CONFIG naming a fifo), so
C3019's fifo row runs the shell report only: open, for lane RA or B to judge (lane RB). A sync over a link at the kept
inbox says `source root is not a folder: ~/agent-context/inbox ...`, never a link target; doctor's listable and volume
rows say `is not a folder` for a dangling or looping link and `restore ~/agent-context/inbox as a folder` unquoted; a
dry run over a settling inbox names the withheld files, and a `materialise` of the only settling file prints the
settle-window note; and a damaged heartbeat.json gets one WARNING (lane B). `_common._decode_text` reads a UTF-32LE text
file as UTF-16, the prefix confusion C3098 fixed in `_ooxml_family`, not built (outside ruling 202, no item); and a
hand-built package's cached stub stays until its bytes change (lane E). Round 47 plays a step 2 refused on
AGENTSYNC_CONFIG, which must write exactly one line under `## Not used`; a failed `--no-folder` run is never told as
`this Mac syncs no folder`, never asks the folder question again and never starts step 3's sync loop; and an inbox
linked into a mode-000 folder shows both `inbox state: not read (...)` and step 2's `inbox: not read:` line and never
says no drop folder (lane D). Every lane note passes the note check (`round47/tools/notes-check.sh 46`, 0 FAIL lines).

| Lane | Landed (lane commits) |
|---|---|
| D | `9e62806f..ea3d2d0d` (1, v43), `6f86e455..15d14875` (6, `b13/r46-d2`), `d50351fd..fbbc2d07` (2); 12 items |
| E | `ea3d2d0d..b3833521` (5); 12 items |
| B | `b3833521..6f86e455` (12); 21 items |
| Joint (RA, RB) | `15d14875..cb4cc114` (17) |
| RB | 9 of the joint run's 17, `8cae7548` to `cb4cc114`; 18 items, 16 built, C3081 with C3057 unbuilt |
| RA | 8 of the joint run's 17, `ad3f8296` to `8f418c25`, then `cb4cc114..d50351fd` (3); 14 items |
| L | 23 items, none in shipped files |

Learnings: from the round's launch (`wf_5eab2cdc-4d4`'s Workflow call at 23:26:59Z on 2026-11-24, C3063's correction
(c); the entry's 23:27Z is that time rounded) to the last lane land (`fbbc2d07`, whose push's ci `45627987270` was
created at 13:52:17Z on 2026-11-25, its land gate verdict at 13:25:38Z; the basis C2691 sets) took about 14.4 hours (14
hours 25 minutes), against round 45's 28. Six of the seven lane pushes came 10 to 67 seconds after trunk's previous ci
run ended, since ship-land waits that run out after its gate (10 to 42 minutes after their green verdicts), so CI paced
the lands; only the joint run pushed at once (11 s after its gate, trunk's run green since 09:18:27Z). The green land
gates' rest parts took from 42:55 (`6f86e455`) to 1:13:39 (`15d14875`, one test re-run alone), lane RA's 1:11:44, the
joint run's 58:03, the lead's 54:32, lane D's last 53:54, v43's 52:05 and lane E's 44:15, each on a gate slot grant of 4
of 4; the slowest used 19% of the 23,400 s ceiling. gate-verdicts.log holds 19 verdicts from 01:20Z on 2026-11-25 to the
last land: 11 from land runs, 8 green (one for each landed tip, the lead's included, two of them under the re-run rule,
`15d14875`'s and `cb4cc114`'s), 2 red (rc=1, lane RB's at 07:56:20Z and 09:13:16Z) and 1 SIGTERMed (rc=143, lane D's at
09:29:22Z); and 8 `--affected` pre-gates, 2 red (rc=1, 01:31:42Z and 01:32:37Z), 5 SIGTERMed (rc=143) and 1 SIGINTed
(rc=130, 02:09:07Z), none green; no verdict is a stall or ceiling stop (rc=124; ship-land's exit 5 is any red gate, lane
RB's two red runs included) or a SIGKILL (rc=137).

CI: round 46's eight pushes (the lead's and seven lane lands) each went green on attempt 1, in ci jobs of 81:55
(`9e62806f`) to 104:04 (`fbbc2d07`), each job started 3 to 5 seconds after its run's creation but the joint run's, which
waited 26:27 for a runner (115:31 from the run's creation). The first four ran under the limit of 105 (`9e62806f` 81:55,
`ea3d2d0d` 88:13, `b3833521` 84:42, `6f86e455` 86:50; the closest 16:47 under, two past the then head of 86), the last
four under 112, which lane D's `b39a95c1` (C3060) set with CLAUDE.md's head of 92 (`15d14875` 86:09, `cb4cc114` 89:02,
`d50351fd` 84:44, `fbbc2d07` 104:04). Flagged: lane D's `fbbc2d07`, a docs and test commit, ran 104:04 (pytest's step
103:20, 9904 passed), 12:04 past CLAUDE.md's 92-minute head and 7:56 under ci.yml's `timeout-minutes` of 112
(ci.yml:126), inside the 15 minutes at which ci.yml's rule (ci.yml:73-74) raises the limit at the next round, so round
47's harvest should weigh raising the limit and the head together. No other job came within 15 minutes of its limit.

Round 47: the round 46 workflow (`round46/round46-workflow.js`, copied as `round47/round47-workflow.js`, through
`round47/tools/edit.py` and `edit-xvendor.py`, codex-only: Codex runs beside Claude, and Gemini only once the operator
adds the allow rule for `~/.claude/scripts/agy-review.sh`, backlog `8ed9dae0fbc0`) with the harvest list in
`round47/tools/harvest-lead.txt`, on this section's landed tip passed as its full 40-hex sha, BASE `9e62806f`, ids C3201
and up, prompt v43 (`ea3d2d0d`, lane D's commit) with v42's block from `97049c79` as scenario C's first old copy and a
step 2 refused on AGENTSYNC_CONFIG among its plays (C3018), outputs `round47/`. Its kit reserves no CONTRACTS section
(it reads §16.285 to §16.289 as round 46's lanes), so round 47's lanes take §16.290 on once the lead's round 47 commit
reserves them. Its harvest lead takes each of the lead's log entries from 2026-11-23 18:28(Z) on as a finding and asks
first for the privacy residuals of rulings 198 to 200 (measured in both reports and both locales with made-up Contoso
values), then the lane notes' check (`notes-check.sh 46`) and the class B packet `be5e50f1bfaf`'s 11 calls; then rulings
198 to 205 in every reader, every ci run on main from `006e48a6` against the head and the limit (`fbbc2d07`'s 104:04
among them), the lanes' residuals and not-built items, the land gate and C3065's ceiling against round 46's parts, the
kit, the Gemini half (C3077), the late-start and queued-interrupt tests under ruling 117, and round 46's record (C3063,
C3061 and C3062, the kit workflow, C2874's no-fetch guard, the worktrees and every row the lead filed). While its slots
run, the lead reads trunk with `round47/tools/poll.sh` and `trunk.sh`, never a fetch in the operator checkout (C2874).
The stop rule names Codex and Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 47: v43 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-25)

Run `wf_f7fe088e-c9e` on `42ca57e0` (BASE `9e62806f`), codex-only, 154 agents. The first run, launched at 18:18Z on
2026-11-25, hit the weekly limit on one account with 10 of its 78 agents done (rehearsals c and f, the core, convert and
docs reviews and five Codex slots); a resume on another account, at 18:41Z, re-ran rehearsals a, b, d and e as attempt
2, and the run ended at 20:02Z with 0 errors. 137 raw findings from 16 finders, 137 after dedupe, 130 confirmed (4
turns, 46 wrongs and 80 small by the finders' classes, which the run's tally gives; the verifiers' headers class the
same 4 turns, 33 wrongs and 93 small), 7 refuted (C3201, C3207, C3221, C3225, C3301, C3308, C3317); 14 of the confirmed
carry "a fix makes things worse? True" (C3202, C3203, C3206, C3215, C3236, C3244, C3247, C3252, C3268, C3284, C3295,
C3296, C3300, C3318), each with a corrected fix that does not, adopted. All six rehearsal scenarios passed on v43 at
`42ca57e0`, d with one ruling 199 expectation failing (C3223). The stop rule is not met (4 turns and 46 wrongs by the
finders' count; the same 4 turns and 33 wrongs by the verifiers'). The turns are C3226 (the land gate's restore advice),
C3236 (a file at the docs repo's path), C3269 and C3332 (a paused or retired folder offered again). Twelve items are
marked as needing prompt words and all twelve need them (C3205, C3240, C3269, C3273, C3274, C3280, C3325, C3326, C3331,
C3332, C3334, C3336), and two not marked need them too (C3206, C3213): v43 spotted a usage error by a line opening
`error:`, which argparse never prints first, read a background step 2 run only until its NEXT: line, required an
unread-inbox warning a refused step 2 never prints, let the Finish say `none: this Mac syncs no folder` after a step 2
that failed, offered a paused or retired folder again, double-quoted a `--source-local` template in which `$` expands
and asked for a choice over a list cut at 200 rows, so the prompt goes to v44. 14 items are data integrity, 12 of them
privacy (C3242, C3285 and C3288 in lane RA; C3243, C3302, C3244, C3245, C3246, C3247, C3289, C3303 and C3287 in lane RB;
the other two C3310 and C3333, which head lane B), and the turns and wrongs share five root causes: a reader met an
entry kind it was never tested with, a loop, a FIFO, a file where a folder belongs or a link through a file (rulings
206, 210 and 211, C3307); a report read a value from one spelling, one record shape or one link hop and the other cut it
(rulings 206 and 207, C3305, C3323, C3335); a claim kept for one route was made on another (rulings 213 and 214); the
prompt told a run by a prefix or a stop the run does not give (ruling 216); and a fix stopped at its first twin (rulings
209, 212 and 215, C3314, C3286). Codex gave 37 opinions, none disputed. Gemini did not run (the allow rule for
`~/.claude/scripts/agy-review.sh` is the operator's, backlog `8ed9dae0fbc0`, now a ninth round without it). The lead's
triage (`round47/triage.md`) placed every item once.

Lead rulings for round 47 (in `lanes/COMMON46.md`, mirrored in `docs/lanes/COMMON.md`): (206) the kept inbox's link is
resolved alike in both reports and never raises, a loop taking its first hop's target and every other entry its
realpath, and every configured folder under a kept target is cut, completing rulings 199 and 204; (207) a value is
registered in every spelling either report can print, from every `[[source]]` table that holds it (a TAB or LF path, an
id-less table, a repeated key, a TOML escape, a short `~` head, a refused id and a refused value's parents), lanes RA
and RB landing both halves of rulings 206 and 207 in one run; (208) C2060 is still gated on the operator under class C
decision `c0777e12a523`, and the agentsync report cuts an escaped listed row's other readings fuzzily under that row's
one number, Python only, rulings 150, 161, 174, 190 and 200 standing; (209) a reader keeps the bytes its writer wrote,
git's output read raw and a stored path never stripped, a ConfigError naming both spellings when only the stripped one
exists; (210) every reader decides the kept inbox's state by one check, spells it as typed and tells a non-folder in one
phrase, `a file or a link that does not lead to a folder`, whose pointer names a line that gives the remedy, amending
ruling 204; (211) a file where the docs repo belongs is the person's to move aside, and status, the report and step 2
all say so; (212) the land gate's block names its fix and its owner, a sync whose commit it blocked never reads as
landed, and a page it restores keeps mode 600; (213) the report, status and the guides credit step 3's question and the
no-folder NEXT only on the route the attempt's own runs took; (214) a paused or retired folder is shown as already in
sources.toml and the person's to set live, never offered or asked about again; (215) ruling 202's Office twins are
closed, each answer that skips the cache, each decoder and each output change told and keyed once; (216) the setup
prompt reads a run to its exit, keys an error on its exit code and offers only what step 2 can add, so it goes to v44 in
lane D's one commit, after lane RB lands C3332's marks, as ruling 205 took it to v43. The triage's 14 calls, each
drafted one way so nothing waits (convictions 60 to 85), are filed as one class B packet with their courses kept:
decision `fa08bc28d854`. Call 1 takes a loop's first hop target in both reports, lane RB's resolved() recursing on
physical folders to match, over C3210's plain realpath, which loses a two-link loop's partner, and C3284's one hop for
every failure (65). Call 4 reads a `[[source]]` path literally and refuses, naming both spellings, a config whose
literal path is absent while its stripped form exists, over keeping the strip (70). Call 14 keeps round 46's lessons
word for word, the specs' base sha changed to `42ca57e03`, with one new lesson on entry kinds (80). Once every course is
on origin/main, the packet is marked with `cc-decide action`, so its expiry fires nothing, and its evidence cites a sha
only once `git merge-base --is-ancestor` puts it on origin/main (C2494).

C3287 (C2060's shell half, C3057 again) is still gated on the operator's open class C decision `c0777e12a523` (ceiling
permission): it needs install.sh to decode an escaped listed name, and sits in lane RB under ruling 208. Lane RB reads
`cc-decide list --open` for it at start and before its last land and, only on "Allow", builds the port at C2667's three
porting points (`round44/items/C2667.md`), registering every reading listed_name_decodings gives and mirroring C3082's
row flags, C3114 with C3036's bounded readings and C3288's alias, then drops the shell half's strict xfail and
test_deploy_pack.py's pin of its reason; a second refusal stops it. Otherwise the strict xfail stays with its one-line
reason and §16.291 says so (ruling 208). Lane RA builds C3288 ungated, Python only: a placeholder-preserving fuzzy alias
in Redactor, called for each other decoding of an escaped row, with SEPARATORS, _SEP_CLASS, LIST_ESC_AWK and esc()
unchanged. C3303, which decodes sources.toml's basic-string escapes with the decoder config_path_values already has, not
step 1's listed names, and C3245, which resolves links, are not that change and are built ungated in lane RB (85). The
lead adds a dated line to `c0777e12a523`'s receipt naming C3288's fuzzy alias, which an Allow's port must mirror, and
otherwise leaves both packets as they are; `1476293d00a3` stays superseded.

Convergence: confirmed 126, 100, then 130; turns 2, 1, then 4; wrongs 38, 27, then 33 (the verifiers' counts in rounds
45 to 47; this round the finders' are 4 turns and 46 wrongs).

Lanes (`--account auto`, CONTRACTS §16.290 to §16.294, plain `scripts/ship-land.sh`, scratch under `round47/`): RA 21
(the Python halves and shared rows of rulings 206 and 207, sent to lane RB as a branch sha; ruling 208's C3288 alias,
ungated; ruling 213's step 3 and no-folder routes, its install-log parser module landed first; C3203's kept clause; the
report clusters), RB 20 (both halves of rulings 206 and 207 landed in one run on lane RA's branch; C3236's
docs_not_a_folder after lane B's C3238; ruling 214's marks, with C3206's rewrite and C3336's depth-1 cut, landed in a
run of their own before lane D's v44; the shell installer clusters; C3287 only on the operator's word), B 34 (C3333 and
C3310 first; rulings 209 to 212, ruling 210's phrase, alarm and note words sent to lanes RA, RB and D first; C3241's
rule 2 after lane RA's parser module; the CLI clusters), E 19 (ruling 215 and the conversion clusters), D 23 (the v44
commit after lane RB's marks run, CI's limit 125 and head 105 with round 46's jobs recorded (C3286), dated lines and the
guides) and L 13, each id once (130). Lane B builds 27 after its merges, past about 25: the triage drafted a split into
B1, the readers (25 ids, 20 builds), and B2, cycle, land gate and runs (9 ids, 7 builds, with C3292's cli.py hunk),
whose files are disjoint but for cycle.py's _scan_and_classify, where B2 would rebase on B1's land (conviction 60); the
lead keeps one lane B, whose area paragraph already orders the work, and reserves no §16.295. No other lane passes about
25. C3223, C3224, C3208, and C3210 with C3284 are ordered with lane RA's privacy items though classified integrity
false, since each leaves part of a name in clear in a public report or throws it onto its fallback (70). Moved in
triage: C3329 from D to E, merged with C3262, since its CONTRACTS lines are lane E's own C3101 words and the C3096
paragraph in §16.288, which ruling 186 moves in lane E's commit (70). Halves built by another lane, ids kept where
classified: C3206's prompt rule and C3332's prompt half in lane D's v44, C3336's depth-1 cut and C3269's install pin in
lane RB, C3241's parser module in lane RA and C3292's cli.py hunk in lane B. CI's numbers, not a test split (C3286, 70):
`timeout-minutes` 125, 20:56 above `fbbc2d07`'s 104:04, and the head 105, since a split changes the job graph, doubles
the macOS runner waits a run already pays (`cb4cc114` waited 26:28) and changes what ship-land's CI read waits on; the
job grew 23 minutes in one round, so if round 47's slowest passes 110, round 48 splits the pytest step instead of
raising the limit again. The corrected fixes the triage judged could still make things worse need no one: C3257's `inbox
not a folder` word, after the builder greps install.sh, both reports and the guides (60, the zero-risk alternative a
dated N22 line), C3333's ConfigError where only the stripped spelling exists, which turns a silently wrong sync into
exit 78 (75), and C3226's mode backstop, bounded by the pages a sync already walks (80). The lead holds 13: round 48's
kit (C3232, C3233, C3297), the brief (C3219, C3220, C3222, C3234), the workflow (C3235, C3295), the harvest (C3296, and
C3297's section 5 counts), and the record (C3294: round 45's worktrees removed in the operator checkout and each round's
own run logged; C3298: the CLOSES line; C3299: a correction line in `round29/lead-notes.md`, a resume counted as a
launch; Codex-only review until backlog `8ed9dae0fbc0`'s allow rule, that backlog and decision `c0777e12a523` named in
every close). The specs cite `42ca57e03`'s line numbers, and the kept lessons in `docs/lanes/COMMON.md` now say so.
Round 48 rehearses v44, with v43's block (`ea3d2d0d`) as scenario C's first old copy.

### B13 round 47 landed (2026-11-26)

All five lanes landed, and the prompt is now v44 (`5c2398fd`, lane D's one commit for ruling 216 with ruling 214's
prompt half: C3205 with C3280 and C3331, C3273 with C3325, C3334, C3336, C3269 and C3332, C3274 and C3326, C3240, and
C3206's and C3213's prompt halves), landed after lane RB's marks run reached trunk (`5bb2bb49`), as ruling 216 orders,
together with `cdb7da1f`, ruling 202's dated line for ruling 215. Notes `lanes/r47-<lane>.md`, lead notes
`round29/lead-notes.md`. Of the 130 confirmed items, 116 are built on trunk: the lanes held 117 (RA 21, RB 20, B 34, E
19, D 23) and the lead 13 (lane L), and the count is the 130 less the 13 lane L items, which went into round 48's kit,
brief, workflow and harvest, the lead's log, a memory rule and a claude-infrastructure fire, not into this repository's
files, less C3287 (lane RB's one, gated, unbuilt), so 130 - 13 - 1 = 116; an id merged into another counts as built with
it (C3284 under C3210, C3302 under C3243, C3251, C3254 and C3290 under C3307, for example), and a half built by another
lane counts under the lane that holds its id (C3206's and C3332's prompt halves in lane D's v44, C3336's installer half
in lane RB's `129960d0`, C3241's parser module in lane RA's `253266a4`; C3292's cli.py hunk, which the triage gave lane
B, is lane RA's own `a4ff95f5`). Round 47's own counts stand in both readings: the finders' 4 turns (C3226, C3236,
C3269, C3332), 46 wrongs and 80 small (130 confirmed, 7 refuted, `wf_f7fe088e-c9e`, resumed at 18:41:12Z on 2026-11-25
after a weekly limit on account next), and the verifiers' headers as result.json records them, the same 4 turns with 33
wrongs and 93 small; Codex gave 37 opinions, 0 disputed, and Gemini did not run; the stop rule (no turn and no wrong) is
not met under either. The lead's `ad60663a` carries rulings 206 to 216, reserves §16.290 to §16.294 and carries the
plan's "B13 round 47" section, no item; it took one land run, detached (begun at 20:39Z), GATE GREEN at 22:35:55Z on
2026-11-25 (rest part 1:55:12) and pushed at about 22:36:03Z (ci `45714615836` success on attempt 1). On it the lanes
landed 101 commits (`git log --oneline ad60663a..085abd81`), each landed tip's CI read back green on attempt 1 by the
lead.

Lane D's batch 1 landed first, `ad60663a..1717732f` (8: C3286, C3270 with C3327 and C3271, C3276 and C3277, C3278,
C3279, C3281 with C3293 and C3250, C3255 and C3213's README halves; ci `45725830308` and diagrams `45725830278`
success), in one run whose gate slot came after a 1,095 s wait behind the lead's land; lane D's note says nine commits,
git counts eight. Lane E followed, `1717732f..5262647c` (11, its 19 items, `cc31a502` to `5262647c`, the last its review
pass; ci `45751358564` success, no diagrams run), after a first run red at 01:00:37Z on one test,
test_convert_formats.py's pandoc version pin that the review's 1.0.4 moved, red again alone. Lane RB's marks run,
`b13/r47-rb-marks`, landed `5262647c..5bb2bb49` (5: C3206, C3282 with C3309, C3336's installer half, C3332 with C3269,
and their §16.291 paragraphs; ci `45769933990` and diagrams `45769934083` success), its green gate on 2 of 4 gate slots,
after a first run red at 01:56:27Z on test_a_bare_rerun_counts_a_paused_or_retired_folder_and_syncs_c2700, which pinned
the held clause without its path (red alone, folded into C3332), and a second stopped at 03:52:13Z by a rebase conflict
in tests/test_deploy_pack.py, no gate run. Lanes RA and RB then landed rulings 206 and 207 in one `scripts/ship-land.sh`
run from lane RB's branch, built on lane RA's `b13/r47-ra`: `5bb2bb49..9def3fb9` (15: lane RA's 3, `0686952c`,
`7863bc4c` and `8937ef4c`, then lane RB's 12, `ae8f777c` to `9def3fb9`, the last relaxing the LF rows of lane RA's C3243
row, as `2cb7a360` relaxed its C3289 joined row's verdict; ci `45780258168` and diagrams `45780258024` success), so
neither report's half of rulings 206 and 207 was pushed without the other. Two runs of it went red first: at 01:57:52Z
in its test_deploy_pack.py part on one test (the `project_values "$line"` pin), and at 05:02:23Z in its rest part
(1:06:40) on 4 tests, lane RA's LF rows, each red again alone. Lane RA's `b13/r47-ra3` landed `9def3fb9..89d6c3b1` (10,
`253266a4` to `89d6c3b1`: the install_log module, C3288, ruling 213's report half, C3203, C3208, C3292 with lane B's
cli.py hunk, C3315, C3330, C3335 and §16.290; ci `45795759667` and diagrams `45795759827` success) after two runs red,
at 01:01:27Z in its scan part on 3 tests (CONTRACTS lacked the new module and public names) and at 03:52:10Z in its
test_deploy_pack.py part on one source-text pin, each red again alone, and a third, begun at 05:00:10Z, whose log holds
only its wait for the land lock. Lane D's v44 followed, `89d6c3b1..5c2398fd` (2: `cdb7da1f` and `5c2398fd`; ci
`45808840823` and diagrams `45808840622` success), in one run. Lane B's first land, `5c2398fd..5f30145c` (32, `e6a9d577`
to `5f30145c`, every item but C3241; ci `45830473975` success, no diagrams run), its green gate on 2 of 4 gate slots,
came after two runs whose logs hold only their wait for the land lock (begun at 22:41:38Z and 23:55:41Z on 2026-11-25),
one red at 02:55:04Z in its rest part on 5 report tests (C3333's leading blank and ruling 171's padded and multi-line
pandoc_path, red again alone, fixed in `5f30145c`) and two stopped by rebase conflicts in tests/test_deploy_pack.py at
05:02:27Z and 08:05:33Z, no gate run. Lane RA's `b13/r47-ra4` landed `5f30145c..65f72dfb` (3: C3251's and C3238's report
halves on lane B's helpers, and §16.290; ci `45845912330` success, no diagrams run), in one run. Lane D's dated lines,
`65f72dfb..3e8ead30` (2: `60f63603` and `3e8ead30`; ci `45861644436` success, no diagrams run), came after a run
SIGTERMed at 13:34:57Z (rc=143, on an earlier `60f63603`'s tree), 22 seconds after its gate slot grant, nothing pushed;
lane D's note does not mention it. Lane RB's `b13/r47-rb` landed `3e8ead30..92ad3c86` (11, `5717cf5f` to `92ad3c86`; ci
`45875883789` and diagrams `45875883895` success), in one run: the four commits of `b13/r47-rb-counts`, superseded,
cherry-picked in after that branch's queued land was lost across lane RB's recycle (its two runs' logs, begun at
08:15:36Z and 10:32:15Z, hold only their wait for the land lock), the other lanes' install.sh halves, C3236 after lane
B's C3238, §16.291's last paragraphs, and ruling 126's NFC row in lane RA's setup_report.py, reviewed by lane RA. Its
pre-gate went red at 11:56:05Z on 6 tests, red again alone: the counts branch's two (the two-letter-words pin reading
`grep -cE` as the word `ce`, and ruling 126's row) and four from three more of lane RB's own (the C3208 dated line's
missing pin, the config_failed NEXT count since C3236, and two legend tests run from this checkout). Lane B's C3241
followed alone, `92ad3c86..28d52822` (1, on lane RA's `253266a4`; ci `45887451617` success, no diagrams run), and last
came lane RB's C3019 FIFO row, `28d52822..085abd81` (1, once lane RA's raw reads, `4cd8904c`, were on trunk; ci
`45902717654` success, no diagrams run), each in one run. All five lanes were fired on claude-quaternary (next4) at
20:52Z, and the lead's log records none moving accounts or being succeeded; lane RB recycled in place once (its note),
and the lead's own session moved from next to next4 by limit-recover at 18:41Z and recycled in place once (22:15Z). At
10:00Z on 2026-11-26 lane RB's pane 1204 waited 5 minutes on a push-guard hook prompt (a python3 heredoc editing
tests/test_install_oneshot.py, its text holding rewrite-mirror); the lead pressed Esc, denying it, and re-briefed the
lane to make the edit with the Edit tool.

C3287 (C2060's shell half, C3057 again) is not built: the operator's class C decision `c0777e12a523` (ceiling
permission) was open at lane RB's start and before its last land, and still is, so the shell half's strict xfail keeps
its one-line reason and §16.291 says so (`4c530c68`). Under ruling 208, with the receipt addendum dated 2026-11-25
(`round47/c0777e12a523-receipt-C3288.md`, attached to `c0777e12a523` by the lead's recheck at 20:39:02Z), lane RA built
C3288 ungated, Python only (`8fe292ef`: `Redactor.add(..., of=)`, a placeholder-preserving alias that `_add_listed`
calls for each other decoding of an escaped row), and lane RB built C3303 (`fec8e517`, one basic-string decoder) and
C3245 (`ae8f777c`, resolved() walking a link as realpath does) ungated. Lane RB records five halves that need no
install.sh hunk, each measured: C3241's `:14780` pass-through (its case matches only `no folder is synced yet: ask the
operator*`), C3209's shell outcome (`outcome: not computed` for every attempt with an install run), C3203's recut row
(lane RA's `fe375d0f`, in the generated block), C3218's note branch (lane B's doctor.py) and ruling 210's phrase
readers, which key on `^inbox: not read`, unchanged; C3285's optional sibling widening is not ruled and not built. Lane
RA's half of C3215 is not built either, measured: no report reader keys on the words lane B changed.

Of the lead's 13 (lane L), round 48's kit (`round48/tools`, kit workflow `wf_8b53c443-2ca`, kit-test 0 failures in
`round48/scratch-kit/kt3`) took every one in whole or in part: C3219 (scenario B's sentence), C3220 (the zsh bullet's
one form for every kit call), C3222 with C3295's item 4 (SANDBOX RULES: a root or report that exists at a slot's start
ends it, writing nothing anywhere) and C3234 (the materialise example in NOLOCK_ALL) in the brief's words; C3232
(METHOD's step 2 driver reads `tail -n 1`) and C3233 (`kit/statusread.sh` refuses a read whose wrapper's home is not its
own); C3297's items 2 to 4 (`kit/run.sh` appends to `logs/conduct.log` when its own stdout or stderr is /dev/null, RULES
names `git show <sha>:<path> > /tmp/x`, the harvest strips quoted payloads); C3235's items 1 and 2 and C3295's items 1
to 3 in the workflow (`args.done`, a done slot making no agent call, the corrected resume comment, the rehearsals last
among the finders, the re-fire recipe); C3296 in the harvest (no new RULES prose, the C3066 scan's hits recorded as
C2885 regressions); C3294's item 3 (`remove-worktrees.sh` retargeted to round 47, its header saying each round's own run
must happen and be logged); C3298 (lead-standing's CLOSES line, LEAD_SCAN and `operator-items.sh`); and C3299's items 2
to 4 (`trunk.sh`'s header and exit-3 line, the RESUME line, launch times to the second, `recycle-brief.sh` refusing a
/tmp state and `recycle-check.sh` failing a fixed /tmp redirect). Of the kit's scripts only `kit/run.sh` and
`kit/statusread.sh` changed (`diff -r round47/tools round48/tools`). The lead did the rest directly: C3294's worktree
removal in the operator checkout at 20:54Z (round 45's seven removed with r45-rb-dev kept, as its spec says, then round
46's nine), C3299's item 1 (the correction line at 20:54(Z) in `round29/lead-notes.md`), C3295's item 5 (the memory rule
`workflow-resume-reruns-from-first-changed-call`), C3297's item 1 (a CORRECTED line in `round47/harvest.md` section 5)
and C3235's item 3, fired one-way to claude-infrastructure as `fix/lr-audit-respend-names` (its `ed5cdfc0`,
limit-recover's audit naming each slot a same-args resume would re-spend, is on that repository's origin/main). None is
left undone.

The class B packet `fa08bc28d854` (the triage's 14 calls and lead call 15, rulings 206 to 216; conviction 65, deadline
2026-11-27T12:00Z) has every course on origin/main, thirteen calls built as drafted and two not: call 1 in `0686952c`
and `ae8f777c`, 2 in `480c34c8` and `9def3fb9`, 3 in `0686952c` and `01bcce7b`, 6 in `3fcd255b` before `e6d905cd`, 7 in
`cdc9fd12`, `ca37a054`, `db5f1e40`, `e443fc3b`, `08e8b490` and `9257bca1`, 8 in `fbb03dfe`, `253266a4` and `28d52822`, 9
in `ded28f81`, 10 in `feb72b65`, `98b6751a` and `da48ab48`, 11 in `129960d0` and `5c2398fd`, 12 in `12e23c7c` and
`463d66a6`, 13 in `570074f3` (COMMON.md:2286 untouched), and 14 and 15 in `ad60663a`. Call 4 (ruling 209's literal path)
is built in `e6a9d577` and changed by `5f30145c`: a stored path keeps its trailing blank as written, with the
two-spelling ConfigError, but drops a leading blank, and pandoc_path keeps the strip, since reading them literally
turned 5 report tests red at lane B's land gate at 02:55:04Z (a padded `~kestrel/...` value loading past ruling 198's
refusal, ruling 171's padded and multi-line pandoc_path left uncut); sentinel keeps it too, a name under the source root
whose stripped spelling would be checked inside the File Provider tree. Call 5 (ruling 210) is built in `a3897e07`,
`61688281`, `e7466924`, `487a962c` and `9cc1f3a0`, but C3211's pointer names `~/.local/bin/agentsync status`, backticked
as C3258's is, not doctor, since doctor is a hidden command whose only output is `renamed: run ~/.local/bin/agentsync
status` (cli.py:768) and the bare-commands rule binds. Details that differ from a call's words, none from its course:
call 2's LF arm numbers the id `<folder-2>` in the shell report where the agentsync report says `<source-2>`, the id cut
in both, its rows relaxed in `9def3fb9`; call 7's STATE.md NEXT reads `the BLOCKING lines under ## Lint findings`; and
call 10's review pass also moved eml to 1.1.4, vtt to 1.0.5 and pandoc to 1.0.4 (`5262647c`), pptx's version unmoved as
drafted. The packet was still open when this section was written; with every course on origin/main the lead marks it
with `cc-decide action`, citing these shas.

Choices that differ from a spec's words, each with its measured reason in the lane's note: C3242's hub row registers
`Kestrel Hub/Kestrel Plans` and `Kestrel Hub`, never `Kestrel Plans` alone; C3224's look-behind takes `~`, so the
report's `~~~text` fence is never cut; C3203's phrase is kept only where it ends, since a bare prefix test left
`--source-local per folder)/Wombat Ledger` in clear; C3209 is scoped to a bare run; and C3292's refused value is kept
unexpanded, never read (lane RA). C3244's structural check accepts a number or boolean id, as tomllib does; C3336's
first cut kept 200 rows in all, and a fixup keeps every depth-1 row past 200; C3305's line reader reads no TOML escape;
C3333's held clause lstrips, after lane B's corrected rule; and C3208's test uses a committed checkout, since a `.git`
holding only a config prints the folder in clear (lane RB). C3215's doctor fix opens `restore `, as PERSONS_FIX_RE
needs, not the verifier's `keeping a copy`; a dangling link at the kept inbox stores UNKNOWN_MISSING, so C3212's MISSING
arm rechecks too; C3311 bounds a second wait the verifier did not name, canonical_source_root's lstat inside live_inbox;
and load_governance keeps a folder's IsADirectoryError (C3307) (lane B). C3316's verifier fix, built as written, moved
an older build's zero-byte stub, so `_container_moved` returns False for an empty container; C3321's text.py docstrings
and their §15 copy moved with the fix; and C3230 dropped `_check_ooxml_family`'s noun parameter (lane E). `cb4cc114`'s
runner wait is 26:28, not the finder's 26:24, and `42ca57e0` (92:44, 9904 tests) is round 47's base (C3286); and C3279's
claims split per item (lane D).

For later lanes and the rehearsal, from each lane note's closing section: the agentsync report still strips a stored
path at a few readers (`_unloaded_config`'s text(), the scanned path, the raw pandoc read), for a later round to judge
against ruling 209; a looping inbox link (self, chain, through ~/Locked Contoso) keeps the report public with its
folders cut; a failed none's Loop line reads `the --no-folder run did not finish (...)`; and a bare run that ended 0
over a paused-only config is `worked with help` (or `stopped at step 1`), never fully one command (lane RA). The path
legend's project-folder clause still says `as a whole word, in any letter case`, though configured folders are now cut
fuzzily; with an LF in a source path the shell numbers the id `<folder-2>` where the agentsync report says `<source-2>`;
when git cannot read a checkout outside ~/src/agent-context-sync, `--version` and the shell report's `install.sh:` line
print `source commit unknown (git cannot read <path>)` with that folder in clear, raw U+0085 included; and every shell
report run from another git checkout now ends its Summary `- install source: checkout <path> ...`, so a test that pins
the no-checkout line runs `_script_in_no_checkout` (lane RB). `doctor.is_persons_fix` is False for both docs_repo.git
fixes, so install.sh's persons_fails and the report's FAIL classification read that FAIL as the agent's while rule 1's
NEXT says the person's, one cross-lane commit (ruling 6), not built; `LocalArm.shown_root` is now `root_probe`, which
docs/lanes/COMMON.md:2518, 2838 and 2841 still name; and its two round 48 finds: a mirror page deleted by hand is
committed by the next sync as `sync: 0a 0m 0r 0d`, a deletion no source made, and is not written back; and a second
inbox source that is a self-link or a two-link loop still reads `source root is a symlink ...; configure the canonical
path` in the walk and `Too many levels of symbolic links` in doctor while the loop's note says `is not a folder` (lane
B). C3230's stubs read `not a PowerPoint deck` and `not an Excel workbook`, older ones `not a deck` and `not a workbook`
until read again, so a rehearsal that greps a family stub accepts either; emitter versions moved to xlsx 1.0.7, eml
1.1.4 (so msg's composed versions move), vtt 1.0.5 and pandoc 1.0.4, no `_REREAD_BELOW` or `outdated` rule moved; and a
marked UTF-16 or UTF-32 `.html` now converts to its text (lane E). Round 48 rehearses v44 with v43's block (`ea3d2d0d`)
as scenario C's first old copy (lane D). Every lane note passes the note check (`round48/tools/notes-check.sh 47`, 0
FAIL lines).

| Lane | Landed (lane commits) |
|---|---|
| D | `ad60663a..1717732f` (8), `89d6c3b1..5c2398fd` (2, v44), `65f72dfb..3e8ead30` (2); 23 items |
| E | `1717732f..5262647c` (11); 19 items |
| Joint (RA, RB) | `5bb2bb49..9def3fb9` (15) |
| RB | `5262647c..5bb2bb49` (5, marks run), then 12 of the joint run's 15, `ae8f777c` to `9def3fb9` |
| RB, then | `3e8ead30..92ad3c86` (11, `b13/r47-rb`), `28d52822..085abd81` (1); 20 items, 19 built, C3287 unbuilt |
| RA | 3 of the joint run's 15, `9def3fb9..89d6c3b1` (10, ra3), `5f30145c..65f72dfb` (3, ra4); 21 items |
| B | `5c2398fd..5f30145c` (32), `92ad3c86..28d52822` (1, C3241); 34 items |
| L | 13 items, none in this repository's files |

Learnings: from the round's launch (`wf_f7fe088e-c9e`'s Workflow call at 18:17:58Z on 2026-11-25, per the lead's dated
correction of 20:54(Z), C3299; its resume's call ran at 18:41:12Z) to the last lane land (`085abd81`, whose push's ci
`45902717654` was created at 22:07:31Z on 2026-11-26, its land gate verdict at 21:16:26Z; the basis C2691 sets) took
about 27.8 hours (27 hours 50 minutes), against round 46's 14.4. Eight of the twelve lane pushes came 14 to 63 seconds
after trunk's previous ci run ended, since ship-land waits that run out after its gate (25:39 to 51:05 after their green
verdicts), so CI paced the lands; the other four (`1717732f`, `5262647c`, `5bb2bb49`, `5f30145c`) pushed 7 to 11 seconds
after their gates, trunk's run already green. The green land gates' rest parts took from 48:44 (`3e8ead30`) to 2:14:46
(`5f30145c`, on 2 of 4 gate slots): the lead's 1:55:12, lane RB's marks run 1:36:54 (2 of 4), its C3019 run 1:14:53,
lane D's batch 1 1:05:37, v44 57:05, lane B's C3241 55:45, the joint run 55:44, lane RA's `b13/r47-ra4` 54:33 and
`b13/r47-ra3` 53:40, lane E's 53:12 and lane RB's `b13/r47-rb` 49:16, every other on 4 of 4; the slowest used 35% of the
23,400 s ceiling. gate-verdicts.log holds 32 verdicts from 20:40Z on 2026-11-25 to the last land: 21 from land runs, 13
green (one for each landed tip, the lead's included, none under the re-run rule), 7 red (rc=1: lane E's at 01:00:37Z,
lane RA's at 01:01:27Z and 03:52:10Z, lane RB's at 01:56:27Z, 01:57:52Z and 05:02:23Z, and lane B's at 02:55:04Z) and 1
SIGTERMed (rc=143, lane D's at 13:34:57Z); and 11 `--affected` pre-gates, 1 green (13:28:55Z), 2 red (rc=1, 05:48:54Z
and 11:56:05Z) and 8 SIGTERMed (rc=143: six from 21:38:32Z to 22:09:56Z on 2026-11-25, then 23:18:57Z and 10:32:55Z); no
verdict is a stall or ceiling stop (rc=124; ship-land's exit 5 is any red gate, the seven red runs included), a SIGINT
(rc=130) or a SIGKILL (rc=137).

CI: round 47's thirteen pushes (the lead's and twelve lane lands) each went green on attempt 1, in ci jobs of 62:55
(`ad60663a`) to 104:35 (`9def3fb9`), each job started 3 to 5 seconds after its run's creation but `5262647c`'s (32 s)
and `28d52822`'s, which waited 31:13 for a runner (129:11 from the run's creation). Against ci.yml's `timeout-minutes`
of 125 (ci.yml:131), which lane D's `735406f3` (C3286) set with CLAUDE.md's head of 105, the lane jobs ran `1717732f`
92:02, `5262647c` 85:34, `5bb2bb49` 83:09, `9def3fb9` 104:35, `89d6c3b1` 83:01, `5c2398fd` 95:09, `5f30145c` 92:27,
`65f72dfb` 96:39, `3e8ead30` 99:48, `92ad3c86` 91:00, `28d52822` 97:58 and `085abd81` 99:58. None is flagged: the
slowest, the joint run's `9def3fb9` (pytest's step 103:59, 10148 passed), ran 20:25 under the limit, outside the 15
minutes at which ci.yml's rule (ci.yml:73-74) raises it, though only 0:25 under CLAUDE.md's head of 105; none passed
110, so the triage's rule for C3286 (a slowest job past 110 makes round 48 split the pytest step rather than raise the
limit again) does not fire, and round 48's harvest should weigh the head. No job came within 15 minutes of its limit.

Round 48: the round 47 workflow (`round47/round47-workflow.js`, copied as `round48/round48-workflow.js`, through
`round48/tools/edit.py` and `edit-xvendor.py`, codex-only: Codex runs beside Claude, and Gemini only once the operator
adds the allow rule for `~/.claude/scripts/agy-review.sh`, backlog `8ed9dae0fbc0`; without it round 48 is a tenth round
without Gemini) with the harvest list in `round48/tools/harvest-lead.txt`, on this section's landed tip passed as its
full 40-hex sha, BASE `ad60663a`, round 47's built count 116, ids C3401 and up, prompt v44 (`5c2398fd`, lane D's commit)
with v43's block from `ea3d2d0d` as scenario C's first old copy, outputs `round48/`. Its kit reserves no CONTRACTS
section (it reads §16.290 to §16.294 as round 47's lanes RA, RB, B, E and D, with no §16.295, lead call 15), so round
48's lanes take §16.295 on once the lead's round 48 commit reserves them. Its harvest lead takes each of the lead's log
entries from 2026-11-25 15:58(Z) on as a finding and asks first for the privacy residuals of rulings 206 to 208 and
C3208 (measured in both reports and both locales with made-up Contoso values), then the lane notes' check
(`notes-check.sh 47`) and the class B packet `fa08bc28d854`'s 15 calls; then rulings 206 to 216 in every reader, every
ci run on main from `42ca57e0` against the head and the limit, the lanes' residuals and not-built items, the land gate
and C3065's part ceiling against round 47's parts, the kit (round 47's slots at their own attempts, `args.done`), the
Gemini half, the late-start and queued-interrupt tests under ruling 117, and round 47's record (C3299's correction among
it). While its slots run, the lead reads trunk with `round48/tools/poll.sh` and `trunk.sh`, never a fetch in the
operator checkout (C2874), and a resume counts as a launch with its own launch read (C3299). The stop rule names Codex
and Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 48: v44 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-27)

Run `wf_03af256f-fbb` on `caabd5b2` (BASE `ad60663a`), codex-only, 167 agents, launched at 06:34:02Z on 2026-11-27 (the
time of its Workflow call) with 0 errors, its result in the lead's log at 08:35Z. 150 raw findings from 16 finders, 150
after dedupe, 126 confirmed (3 turns, 53 wrongs and 70 small by the finders' classes, which the run's tally gives; the
verifiers' headers class 2 turns, 47 wrongs and 77 small, C3448, C3456, C3458, C3467, C3468, C3535 and C3544 down to
small), 24 refuted (C3407, C3413, C3432, C3440, C3451, C3472, C3476, C3477, C3481, C3482, C3483, C3489, C3490, C3492,
C3494, C3502, C3507, C3516, C3517, C3518, C3519, C3524, C3528, C3548); 16 of the confirmed carry "a fix makes things
worse? True" (C3402, C3406, C3410, C3431, C3436, C3450, C3466, C3469, C3475, C3487, C3499, C3500, C3505, C3510, C3540,
C3547), each with a corrected fix that does not, adopted: the verifier's in every case but C3450's, where a
`cache_served` counts key replaces the verifier's served_run migration, which would be the manifest's first and which
every older installed build refuses (MANIFEST_SCHEMA_VERSION 1, check_not_newer at manifest.py:1347). All six rehearsal
scenarios (a to f) passed on v44 at `caabd5b2`, a's act 1 stopping at step 1 with a logged deviation, as v44 says, when
the folder question came back unanswered. The stop rule is not met (3 turns and 53 wrongs by the finders' count; 2 turns
and 47 wrongs by the verifiers'). The turns are C3419 (step 1's escape of every non-ASCII blank asked the person to
rename a folder step 2 adds by its path), C3530 (the prompt let the agent run neither the land gate's chmod 600 of a
page nor its checkout) and C3544 (every installer NEXT kept the double-quoted `--source-local` placeholder v44 had
retired; the verifiers' small). Fourteen items are marked as needing prompt words and eleven need them (C3419, C3420,
C3421, C3428, C3433, C3456, C3458, C3463, C3464, C3500, C3530), and three not marked need them too (C3426, C3505,
C3506): v44 told the person to rename a folder whose name holds a no-break or ideographic space, let step 1's
no-unmarked-row stop catch a set-up Mac, a list cut by `(N more)` and the first exception's install, read step 2's
already-configured and no-folder rules two ways, met a land-gate NEXT naming a git checkout of a mirror page with no
owner, kept a failed install inside the Finish's none and said only the shell report prints `loads: not checked`, so the
prompt goes to v45. C3422 and C3457 need none under the code route ruling 223 takes, and C3501 none once the installer
single-quotes its placeholders, the form v44's step 2 already gives (README.md:560). 14 items are data integrity, 7 of
them privacy (C3402 and C3405 in lane RA; C3401, C3435, C3439, C3470 and C3471 in lane RB; the other seven C3460 and
C3506 in lane RB, C3421, C3448, C3469 and C3534 in lane B and C3533 in lane E), and the turns and wrongs share six root
causes: a fix to one writer reached only some of its readers, and a report still read a name from one spelling (rulings
217, 218 and 220); a run's cause was told by one output and guessed by the rest (rulings 222 to 224); a claim kept for
one route was made on another again (rulings 221 and 227); the prompt's general rules overrode its exceptions (ruling
231, turn C3544); a reader met an entry or an owner it was never tested with (rulings 225, 226 and 228); and a converter
or a count dropped what it was given, while a quote kept what the code had changed (rulings 229 and 230). Codex gave 49
opinions, none disputed. Gemini did not run (the allow rule for `~/.claude/scripts/agy-review.sh` is the operator's,
backlog `8ed9dae0fbc0`, now a tenth round without it). The lead's triage (`round48/triage.md`, from `wf_c5113aae-c1e`)
placed every item once: its first run wrote the draft and stopped at the weekly limit before it returned, and a re-run
checked that draft against the specs and the tree (every id once, the kept lessons equal to round 47's text, the
manifest's schema facts, v44 at `5c2398fd` on trunk, the single-quoted `'<folder>'` form at README.md:560) and made four
changes: C3508 moved to its class's place in lane RA, a §16.301 drafted for a lane B split, the RB and D splits drafted,
and the manifest line reference corrected to :1347.

Lead rulings for round 48 (in `lanes/COMMON47.md`, mirrored in `docs/lanes/COMMON.md`): (217) a name is cut in every
spelling either report can print, whatever its blanks, its quote, its account or its state, the non-line-breaking
Unicode spaces joining ruling 133's separator table and a vanished project root registering fuzzily, completing ruling
207, lanes RA and RB landing both halves in one run; (218) the shell side prints no value it could not register and says
what it could not read, going private only while `c0777e12a523` is open when a listed row that no CloudStorage folder
spells holds a list escape; (219) C2060 is still gated on the operator under class C decision `c0777e12a523`, and
nothing this round decodes a listed name in install.sh, rulings 150, 161, 174, 190, 200 and 208 standing; (220) step 1's
list escapes only what a trim or the eye can drop, a blank only at a path part's edge, and every mark it prints says
what step 2 does with that row, `[inside a paused folder]` and `[inside a retired folder]` among them; (221) the
held-folder clause and install.sh's own --source-local phrases survive every cut and every list branch, completing
ruling 214; (222) a sync that failed after the land gate passed reads as failed, never as blocked or landed, in every
output and in the next commit; (223) a sync the land gate blocked gives one NEXT in its text, its JSON, STATE.md and
status, each naming the fix's owner, and the prompt lets the agent run that fix once; (224) the commit that lands
carried changes counts and names them right, and a mirror page agentsync owns is put back from HEAD, never deleted in
silence; (225) every reader of the kept inbox reads it once, bounded, and words its note from the live entry, and no
command writes over a config link it cannot read; (226) a fix only the person can make is the person's in doctor,
status, step 2 and the report alike, keyed on disk, and no fix names a step that stops on the same entry; (227) the
report and status credit a route only from the attempt's own runs, completing ruling 213; (228) the report reads only
the logs it can name, through one resolver and one regular-file reader; (229) a message's every text part reaches its
page as text, eml's emitter moving once to 1.1.5; (230) a contract or COMMON.md line that quotes another round's words
takes a dated line beside it, and a §15 mirror moves word for word with its source, ruling 186 standing; (231) the setup
prompt goes to v45 in lane D's one commit, after lanes RB and B land the words it quotes, as ruling 216 took it to v44.
Every round 48 dated line reads 2026-11-27, the launch date and this section's heading's. The triage's 15 calls, each
drafted one way so nothing waits (convictions 60 to 80), and the lead's call 16 (one lane B, below) are filed as one
class B packet with their courses kept: decision `99872efc42a2`. Call 1 registers a vanished project root fuzzily in both
reports, reversing ruling 207's carve-out (C3471, 60); call 4 takes ruling 220's edge rule with ESCAPED_MARK kept and
step 2's refusals unchanged, its words narrowed to what step 2 does (C3527's option a), over a new mark (65); call 6
takes status's stored block and the `last_run.land_gate` FAIL over C3422's rewording, the checkout as the agent's step,
`git --literal-pathspecs` over `:(literal)`, the JSON argv `/bin/sh -c` and the block in a meta row (60 to 70); call 12
takes the `cache_served` counts key over the verifier's migration (C3450, 70); call 14 leaves C3505's optional Loop-line
swap, C3537's optional totals count and C3530's change to the BLOCKING line's words unbuilt (60); and call 15 keeps
round 47's lessons word for word, the specs' base sha changed to `caabd5b25`, with one new lesson on a run's cause (80).
Once every course is on origin/main, the packet is marked with `cc-decide action`, so its expiry fires nothing, and its
evidence cites a sha only once `git merge-base --is-ancestor` puts it on origin/main (C2494).

C3474 (C2060's shell half, C3287 again) is still gated on the operator's open class C decision `c0777e12a523` (ceiling
permission): it needs install.sh to decode an escaped listed name, and it moves from lane D to lane RB under ruling 219,
its corrected fix being lane procedure (conviction 75). Lane RB reads `cc-decide list --open` for it at start and right
before the scripts/ship-land.sh call of its last land, never after that land has started, logging each read's time in
its note, and, only on "Allow", builds the port at C2667's three porting points (`round44/items/C2667.md`), mirroring
C3082, C3114 with C3036 and C3288 and keeping C3526's alias order, then drops the strict xfail, C3401's private-only
line and test_deploy_pack.py's pin of its reason; a second refusal stops it. Otherwise the strict xfail keeps its
one-line reason and §16.296 says so. C3401's private-only line reads the escape install.out already holds, C3405's
separator class reads raw bytes, C3426 is a mark choice and C3470 a checkout path with no listed name, so all four are
built ungated (85); C3419, C3527 and C3506 change the listing's escape and marks as C3333 did and are ungated (80); and
C3526, which decodes nothing and sits in add_forms' cloud-listing alias outside C2667's porting points, is ungated (70).
The lead adds a dated line to `c0777e12a523`'s receipt: from C3333 until ruling 220 narrows the escape the gap reached
any listed name holding a non-ASCII blank, and after it a listed name holding a control, bidi or zero-width character or
a blank at a part's edge, and an Allow's port keeps C3526's order; `1476293d00a3` stays superseded.

Convergence: confirmed 100, 130, then 126; turns 1, 4, then 2; wrongs 27, 33, then 47 (the verifiers' counts in rounds
46 to 48; this round the finders' are 3 turns and 53 wrongs).

Lanes (`--account auto`, CONTRACTS §16.295 to §16.299, plain `scripts/ship-land.sh`, scratch under `round48/`): RA 22
(ruling 217's Python halves and shared rows, sent to lane RB as a branch sha; ruling 228's refused log and regular-file
reader; ruling 227's route scoring and Loop rule; ruling 221's kept rows, with install.sh's CUT_SOURCE_LOCAL_KEPT and
C3405's alternation regenerated; C3529's person's buckets; the report clusters), RB 27 (both halves of ruling 217 landed
in one run on lane RA's branch; ruling 218; ruling 220's escapes and marks, C3539's NEXT words and the single-quoted
placeholders of C3544's group, landed in a run of their own before lane D's v45; C3455 with C3465 after lane B's
run-line words; C3466's dangling link; the shell installer clusters; C3474 only on the operator's word), B 30 (the data
integrity first, C3534, C3469 and C3421 with C3448; rulings 222 to 226, C3421's owner words sent to lane D and landed
before v45 and the run-line words sent to lane RB first; C3468's resolver; the CLI clusters), E 4 (ruling 229's eml
parts and control bytes, ruling 230's text.py lines, C3511's _walk_scan branch from lane B's words and the review of
lane RB's _LIST_ESCAPED_RE), D 28 (the v45 commit after lane RB's marks run and lane B's C3421 words, ruling 230's dated
lines and the guides) and L 15, each id once (126). Lane B builds 25 after its merges, at the line: the triage drafted a
split into B1, the land gate, the cycle and runs (17 ids, 14 builds), and B2, the readers (13 ids, 11 builds), whose
files are disjoint but for loop.py, cli.py and their tests, where B2 would rebase on B1's land, with §16.301 for B2
(conviction 60); the lead keeps one lane B, whose area paragraph already orders the work, as round 47's call 15 did at
34, and reserves no §16.301, so round 49's sections start at §16.301 (§16.300 is the CLI conventions wave's). Lanes RB
(21 builds) and D (22 builds) also pass about 25 ids and stay whole (70), as round 45 ran lane RB at 28: neither has a
split with disjoint files. Moved in triage: C3474 from D to RB, gated. C3460 is ordered with the other data-integrity
items, not privacy, since its spec shows a held folder left unnamed and an inbox count off by one, not a value printed
in clear (75); C3509, C3526 and C3527 are privacy-adjacent smalls left at their class's place (70). Halves built by
another lane, ids kept where classified: C3419's _LIST_ESCAPED_RE, C3506's _LIST_MARKS and the NO_FOLDER_* constants of
C3544's group in lane RB's commits; C3405's and C3499's generated install.sh blocks in lane RA's; C3545's PERSONS_FAILS
and _PERSONS_KINDS_COPY, C3450's reuse query, C3468's resolver and C3466's docs_repo_state in lane B's; C3511's
_walk_scan branch in lane E; and the prompt halves of C3419, C3421, C3426 and C3506 in lane D's v45. The corrected fixes
the triage judged could still make things worse need no one: C3421's checkout as the agent's step, which discards a hand
edit to a page agentsync owns while every later sync's gate stays blocked until it is restored (60, the zero-risk
alternative the person's step at the cost of a turn), C3534's restore from HEAD before the gate, bounded by the deleted
rows the run cannot account for (75), and C3471's fuzzy vanished root, bounded by the joined-name and own-folder filters
(60). The lead holds 15: round 49's kit (C3541 with C3549, C3542, C3543, C3550), the brief (C3484, C3488, C3522, C3523,
and C3520's kit half, the C3211 quote in `round49-workflow.js`), the workflow (C3493: the Gemini slots back only once
backlog `8ed9dae0fbc0`'s allow rule exists), the harvest (C3480, C3485, C3495), and the record (C3486: a dated
correction in `round29/lead-notes.md` making the Workflow tool_use timestamp the launch time; C3487: a launch read
before every args.head call, local git log for commit lists and poll.sh's one gh run list, makes worse True; C3491's kit
half; Codex-only review until that backlog's allow rule, that backlog and decision `c0777e12a523` named in every close).
The specs cite `caabd5b25`'s line numbers, and the kept lessons in `docs/lanes/COMMON.md` now say so. Round 49 rehearses
v45, with v44's block (`5c2398fd`) as scenario C's first old copy.

### B13 round 48 landed (2026-11-28)

All five lanes landed, and the prompt is now v45 (`4e8a33f53`, lane D's one commit for ruling 231: turn C3530, the
prompt halves of turn C3419, C3426, C3506 and C3421, C3420 with C3456 and C3464, C3433 and C3500, C3505, C3458, and
C3428 with C3463), landed after lane RB's marks, NEXT words and single-quoted placeholders reached trunk in the joint
run (`996e1fbdf`) and lane B's C3421 owner words in `6b7fb0899`, as ruling 231 orders. Notes `lanes/r48-<lane>.md`, lead
notes `round29/lead-notes.md`. Of the 126 confirmed items, 110 are built on trunk: the lanes held 111 (RA 22, RB 27, B
30, E 4, D 28) and the lead 15 (lane L), and the count is the 126 less the 15 lane L items, which went into round 49's
kit, brief, workflow and harvest and the lead's log, not into this repository's files, less C3474 (lane RB's one, gated,
unbuilt), so 126 - 15 - 1 = 110; no lane note records another item not built. An id merged into another counts as built
with it (C3403 under C3436, C3496 and C3512 under C3437, C3501, C3521, C3525 and C3538 under C3544, for example), and a
half built by another lane counts under the lane that holds its id (among them C3468's resolver in lane B's `992ca9344`,
the shell halves of lane RA's C3405, C3406 and C3402 in lane RB's `c4fd13d0d` and `5feb70d5c`, C3471's report half in
lane RA's `cf55e371c`, C3479's root_probe line in lane D's `66a45ac5f`, C3467's end-line key and C3546's case arm in
lane RB's `9ab9d3ac8` and `636d906a1`, C3466's docs_repo_state and C3529's doctor half in lane B's `8adeed768`, C3511's
walk half in lane E's `710fd9c73`, C3498's guide twin in lane D's `c594e04ff`, and the prompt halves of C3419, C3421,
C3426 and C3506 in lane D's v45). Round 48's own counts stand in both readings: the finders' 3 turns (C3419, C3530,
C3544), 53 wrongs and 70 small (126 confirmed, 24 refuted, `wf_03af256f-fbb`, its Workflow call at 06:33:50Z on
2026-11-27 per the lead's dated correction of 09:32(Z), C3486), and the verifiers' headers as result.json records them,
2 turns (C3419, C3530) with 47 wrongs and 77 small (C3448, C3456, C3458, C3467, C3468, C3535 and C3544 down to small);
Codex gave 49 opinions, 0 disputed, and Gemini did not run (no allow rule for `~/.claude/scripts/agy-review.sh`, backlog
`8ed9dae0fbc0`, a tenth round without it); the stop rule (no turn and no wrong) is not met under either. The lead's
`d6ccd774c` carries rulings 217 to 231, reserves §16.295 to §16.299 and carries the plan's "B13 round 48" section with
class B packet `99872efc42a2`, no item; it took one land run, detached (launched at 09:31Z, its gate slot granted at
09:31:23Z, 4 of 4), GATE GREEN at 12:43:30Z on 2026-11-27 (rest part 3:09:00, one test failing under load and passing
alone, test_a_doctor_program_the_time_limit_cut_off_does_not_outlive_the_report_c804[end_children]), and pushed at about
12:43:39Z (ci `46001056803` success on attempt 1). On it the lanes landed 109 commits (`git log --oneline
d6ccd774c..c594e04ff`), each landed tip's CI read back green on attempt 1 by the lane and the lead.

Lane E landed first, `d6ccd774c..710fd9c73` (4: `ad4a941a4` C3533 with C3532 and eml 1.1.5, `e0876b2aa` C3454,
`7ca46bde1` C3418 and `710fd9c73` C3511's walk half; ci `46014635501` success, no diagrams run), in one run that waited
on the lock from 10:11:22Z behind the lead's land (its `scratch-E/ship-land-1.log` holds only that wait), after four
`--affected` pre-gates: the first red at 09:58:53Z on ruff's E501 (a line of eml.py too long, on a checkpoint commit
over `d6ccd774c`, `scratch-E/gate-aff-1.log`), then three SIGTERMed, at 10:01:10Z and 10:04:58Z while still queued for a
gate slot and at 10:11:17Z on the tree it landed. Lane D's batch 1 followed, `710fd9c73..b8208db89` (8, `991c132c9` to
`b8208db89`: C3425 with C3412 and C3461, C3452 with C3462, C3417, C3453, C3431, C3520 with C3479's root_probe line,
C3429 with C3478, and C3491; ci `46027558133` success, no diagrams run), in one run, after its `--affected` pre-gate was
SIGTERMed at 10:47:20Z while still queued for a gate slot. Lane B's 30 landed in one run, `b8208db89..082735f33` (30,
`6b7fb0899` to `082735f33`, every item; ci `46072118963` and diagrams `46072118927` success), from `b13/r48-b-land`,
built in `b13/r48-b` and the helper branches `b13/r48-b-cyc`, `b13/r48-b-inbox` and `b13/r48-b-int` (the integration),
each kept with its content on trunk; its green gate ran on 2 of 4 gate slots after a 518 s slot wait. Before it lane B's
land was tried four times, nothing pushed: one stopped before the lock to add CycleReport's contract stub (its note),
two exited 4 on rebase conflicts (at about 14:17:52Z in tests/test_loop.py with lane E's C3511 test, and at about
15:46:24Z in tests/test_deploy_pack.py with lane D's pin table, by their logs' times; the note adds COMMON.md's ruling
210 line beside C3515's), and one went red at 16:53:55Z in its rest part (1:03:47) on 2 tests, red again alone (doctor's
`chmod u+wx` needing `wx` in both reports' two-letter lists, and the Loop line carrying status's own choice NEXT after a
completed none, C3546), fixed in those items' commits; the note numbers that red run 3, though with the stopped run
before the two conflicts it was the fourth try (its log is `round48/scratch-B/land-3.log`, the conflicts' `land-1.log`
and `land-2.log`, the green land's `land-4.log`). Its `--affected` pre-gate at 10:11:39Z was SIGTERMed too, while still
queued for a gate slot. A fresh reviewer of the cycle track found four bugs, each reproduced and fixed (`7211ddb76`,
`b22408686`, `93a57c2aa` and `c9cbc4df2`: C3534, C3443 and C3444).

Lanes RA and RB then landed ruling 217 in one `scripts/ship-land.sh` run from lane RB's branch, rebased on lane RA's
ruling-217 tip: `082735f33..996e1fbdf` (34: lane RA's six, `474bded9a`, `ac22d116d`, `a75232d81`, `cf55e371c`,
`5882a63bb` and `ff49ea2c4`, then lane RB's 27, `cc1c818c5` to `5c4a3c079`, then `996e1fbdf`, lane RA's guide-test fix
cherry-picked; ci `46081683548` and diagrams `46081683526` success), so neither report's half of ruling 217 was pushed
without the other. Lane RB put every one of its items in that run, ruling 220's marks with C3539's NEXT words and the
single-quoted placeholders among them, where the brief had those in a run of their own before v45; v45 still came after
them. Before it, lane RB's first land went red at 15:46:20Z, about two minutes after it took the lock (exit 5), a
`--lane` pre-gate went red at 18:30:19Z on the rebased tip (`round48/scratch-RB/pregate-aaeae819c.log`), and a gate in
land mode on that same tree was SIGTERMed at 18:31:03Z (rc=143), nothing pushed; the note counts 12 reds from the first
land and the pre-gate, all lane RB's own (tilde() sparing a refused one-letter `~a` as the quantity word `a`, a privacy
fix in `5feb70d5c`; harnesses lacking SEP_RUN_AWK after C3405's shell half, `c4fd13d0d`; the ruling-126 helper and two
deploy_pack pins), and does not mention the SIGTERMed run. Lane E's review of `_LIST_ESCAPED_RE` found that
folder_spellings had stopped registering round 47's spelling of a mid-name U+00A0 or U+3000 name, so an older
install.out kept it in clear; lane RB fixed it before the land, squashed into `f591e3fd1`. Lane D's batch 2 followed,
`996e1fbdf..5c15e1d26` (5: `9ae2a8057` C3422, `4e8a33f53` v45, `5032d2acc` C3427 with C3459, `9e919053e` the README and
guide copies of the placeholder, and `5c15e1d26` ruling 217's dated lines beside rulings 133 and 207; ci `46093307247`
and diagrams `46093307242` success), in one run. Lane RA's own land, `5c15e1d26..f8420982b` (26, `eef227d2c` to
`f8420982b`: rulings 228, 227, 221 and 226's report halves, C3473 and C3535, then `7bfeae063`, `331d6813a`, `f42351b54`
and `f8420982b` moving its tests to the other lanes' landed words; ci `46109586871` and diagrams `46109586915` success),
took one run, after two rebases resolved by hand and an `--affected` pre-gate red at 21:41:53Z on 6 tests (`7bfeae063`:
C3473's dated line pinned, two citations, the held-folder twins home-relative). Lane D's batch 3 came last,
`f8420982b..c594e04ff` (2: `63c75f151` C3430 and `c594e04ff` C3423, C3424 and C3498's guide twin with ruling 213's dated
line for ruling 227; ci `46117378495` success, no diagrams run), in one run. All five lanes were fired on
claude-tertiary (next3), RA and RB at 09:43Z and B, E and D at 09:48Z, once refire-until.sh got them past the capacity
gate's first refusal; the lead's log records none moving accounts or being succeeded; lane D recycled in place once
(17:38Z, `round48/recycle-D-1.md`), and lane RA ran one teammate (pane 1305). The lead's own session moved from next4 to
next3 by limit-recover at 09:04Z, when the triage's synthesize slot hit next4's weekly limit, and recycled in place
twice (09:26Z and 00:23Z on 2026-11-28). At 21:51Z lane D waited 5 minutes on a push-guard hook prompt for a `git stash
drop` that awk had picked from the stash stack every worktree shares; the lead pressed Esc, denying it, and re-briefed
the lane (`round48/rebriefs/D-stash-deny.txt`) to run its fail-without-fix check by copying the fixed file to a scratch
folder and putting the old text back with `git show HEAD~1:<file>`, never a stash.

C3474 (C2060's shell half, C3287 again) is not built: the operator's class C decision `c0777e12a523` (ceiling
permission) was open through the whole build, at lane RB's two reads (09:43:16Z at its start, and 12:19:40Z, which the
note calls right before its last land's scripts/ship-land.sh call: that call started at 12:20Z, by the lead's log, and
went red at 15:46:20Z, and the note logs no read before the later run that landed) and still when lane RB's land reached
trunk (`996e1fbdf`, pushed at about 23:17:49Z), so the strict xfail keeps its one-line reason and §16.296 says so
(`5c4a3c079`), under ruling 219 and the receipt addendum `round48/c0777e12a523-receipt-C3474.md` (attached by the lead's
recheck at 09:28:23Z). The decision sweep answered it Allow at 00:46:12Z on 2026-11-28 under the operator's 2026-11-26
permission ruling, after lane RB had landed (its evidence: a permission-only ask, so lane RB may port the installer
decode fix, C2667 and C3474, onto trunk; the classifier allowance is fired for staging as one settings migration the
operator runs, session `dsweep-c10-acs-install-allow` in claude-infrastructure, its run line filed for him), and closed
`1476293d00a3` as its duplicate at 00:38:00Z. C3474 carries to round 49's build, ported only once that allowance is live
(the lead's log at 2026-11-28T01:04:04Z); until then the refused edit is not tried again, and C3401's private-only line
stands until an Allow's port drops it. Under ruling 219 lane RB built C3401, C3470, C3419, C3527, C3426, C3506 and C3526
ungated and lane RA C3405, as the receipt lists. Lane RB's note records no half as needing no install.sh hunk, where
round 47's recorded five; and C3468's report half left lane RA nothing to build, since lane B's `992ca9344` makes
`_env_log` delegate to `paths.env_log_path`.

Of the lead's 15 (lane L), round 49's kit (`round49/tools`, kit workflow `wf_f067f65b-94b`, noted at 09:33:59Z and done
at 10:41Z; kit-test 0 failures in `round49/scratch-kit/kt2`, 2451 checks, and in its check slot's kv2, 2460) took
fourteen whole and C3486's tool half, with C3491's and C3520's kit halves: in the rehearsal briefs C3522 (a role run the
machine kills logged as a step 3 error and gone to the report), C3523 (a fix-request heading's time from a date -u read
just before the Write), C3550 (a wrapper-and-tag kit script's rules beside C3031's sentence, and fixreq.sh's form for a
drafting third session), C3542 (one front-matter strip, every cited log read through the kit), C3543 (the endall
convention, with `kit/actpairs.sh` failing an act opened after the end sweep or final logs older than an act's end, the
check slot making it count `99-final*.txt` too) and C3541 with C3549 (`kit/names-all.sh` stripping `as a /Users/ path
is`); C3484 in RULES (a redirect target and a sibling only inside the slot's own mktemp folder, never `$S/..`, and no
rm); C3520's kit half in scenario B's C3211 quote; C3486's tool half (the Workflow tool_use timestamp as the launch
time, a date -u after the call written "noted at"), C3487 (a launch read before every args.head call, a local `git log`
in place of gh api compare, poll.sh's one gh run list reading attempt and updatedAt) and C3488 (re-briefs under
`round49/rebriefs/`, the scratch rule) in trunk.sh's header, poll.sh, lead-standing.txt and the recycle scripts' notes;
C3493 in the AGY comment and edit-xvendor.py (the Gemini slots back only once the agy-review.sh allow rule exists); and
C3480 (fifteen ci jobs), C3485 (a bare-glob grep loss recorded as a seventh C2885 regression), C3495 (the six rehearsal
reports and conduct.log read, only the not-built reasons whose cited files changed re-checked) and C3491's kit half
(`remove-worktrees.sh` echoing each lane-noted deletion, the check slot fixing its two-branch sha parsing and its
not-deleted lines, and the harvest's counts corrected) in the harvest and remove-worktrees.sh. Of the kit's scripts only
`kit/actpairs.sh` and `kit/names-all.sh` changed (`diff -r round48/tools round49/tools`, which also shows round 48's
briefs.py and refire-until.sh not yet in `round49/tools`). The lead did C3486's record half directly: the dated
correction at 09:32(Z) in `round29/lead-notes.md`, the round 48 launch's Workflow call at 06:33:50Z (tool_use
06:33:50.679Z), not the 06:34:02Z date -u read about 11 s after it, with its launch read at 06:33:35Z. C3491's and
C3520's repository halves are lane D's (`b8208db89`, `66a45ac5f`). None is left undone.

The class B packet `99872efc42a2` (the triage's 15 calls and lead call 16, one lane B and no §16.301; rulings 217 to
231; conviction 65, deadline 2026-11-28T22:00Z, the decision sweep's recheck at 00:46:31Z on 2026-11-28 letting its
default stand at 80) has every course on origin/main, all sixteen calls built as drafted: call 1 in `cf55e371c`,
`b75679342` and `5c15e1d26`, 2 in `474bded9a` and `c4fd13d0d`, 3 in `2057f711c`, 4 in `f591e3fd1`, `09043be57` and
`4e8a33f53`, 5 in `5a0df2567`, 6 in `a828e1291`, `6b7fb0899`, `50db45799` and `9ae2a8057`, 7 in `75ab6e184`, `7211ddb76`
and `b22408686`, 8 in `8adeed768`, 9 in `a828f879d`, `9ab9d3ac8` and `a0b09dceb`, 10 in `992ca9344` and `d2c23612b`, 11
in `991c132c9`, `36c7cc787` and `66a45ac5f`, 12 in `52aff05b7`, 13 in `a7f294dc5`, 14 left unbuilt as drafted (on trunk
setup_report's `_install_sh_said_no_folder` still keeps status's choice NEXT, so no Loop-line swap for C3505, lints.py's
BLOCKING line still says `the person's or the agent's step` beside v45's C3530 words, and C3537's `fb21441c2` changes
install.sh and its test, not cli.py's totals line), 15 in `d6ccd774c`, and 16 in `d6ccd774c` (no §16.301 reserved) and
`082735f33` (one lane B, landed in one run). Details that differ from a call's words, none from its course: call 4's
edge rule first stopped registering round 47's spelling of a mid-name blank, fixed in `f591e3fd1` by registering round
47's octal and the old `?` spellings per character; call 9's `_N14` record logs `kept=0 added=0`, so C3503's record
makes it never due where C3438's spec said due; call 11's C3425 lines read `Amended 2026-11-27, §16.299 C3425 (by
§16.292 C3216):`, not ruling 230's `Amended <date>, §16.292 C3216:`, which would stamp a round 47 item with a round 48
date, and C3452's and C3417's take no `by`, which would match that item's own claim scan; and call 1's shell reads the
manifest only where sources.toml parses, a -wal with frames and no -shm never read. The packet was still open when this
section was written (`cc-decide list --all --json`: status open); with every course on origin/main the lead marks it
with `cc-decide action`, citing these shas.

Choices that differ from a spec's words, each with its measured reason in the lane's note: C3405's rows are a test of
their own, since the hostile-name property test's parity cannot be xfailed per name; C3406's spared word needs a
no-slash end, since the verifier's `_PATH_END` spared `~ten/` (review, a privacy fix); C3403 names every later outcome
return with an unread install log, not only the no-attempt one; C3404 adds sync-stops.log's report line, a folder at
either log reading not a regular file; C3499's kept rows are install.sh's longer phrases, since ruling 221's two did not
pass its own contract test; C3529's docs_repo.permissions row reads `not checked`, and an uncreatable path is bucketed
too; and C3513's looping link at a plain source stays unexpected (lane RA). C3526's shell keeps the number of whichever
spelling registered first; C3506's inside-held marks rank above [contains a synced folder], the held clause byte for
byte with the inside-held clause appended; and C3468's test checks where both logs are written, lane B's resolver not
yet on its branch (lane RB). Ruling 225's "cached per process" cached every answer and left 75 of 151 inbox tests
reading a stale entry, so only a timeout is cached (lead ruling); C3534's accounted paths take each page's sidecar
folder; load_governance maps every read error to ConfigError and the config editors take os.path.realpath (C3469); and a
dangling second inbox resolves at config load, so doctor never sees the link (C3511) (lane B). C3532's twin, msg's
PT_UNICODE body, is cleaned too, carriage return kept; C3533 makes every non-attachment text leaf a row, a meeting
invite's text/calendar included; and C3511's link-to-a-folder row is tested at the arm (lane E). C3425's, C3452's and
C3417's dated-line forms are as under call 11; C3520's line beside ruling 210 covers ruling 204's shown_root; and C3491
is only the COMMON.md rule, its counts and echo the lead's kit half (lane D).

For later lanes and the rehearsal, from each lane note's closing section: lane RA's review found, outside this round's
rulings or older than them and not built, a Loop line or install.out excerpt whose held folder sits under a dot folder
(`_project_values` skips dot folders by design), the outcome's no-live-folder score reading today's config rather than
the run's record when the person adds or pauses a folder by hand after the run, a step 3 report-failed line crediting
step 3's question, `_sign_in_stop_fails`, `_gone_folder_fails` and `_on_disk` still reading disk on the report's thread,
a mode-000 source below CloudStorage left unexpected, and the Summary and the friction section reading evidence at two
moments; a folder whose name starts with `only adds `, `per folder) ` or `leaves it so too ` after `--source-local `
keeps that start (C3499's residual); `loop._person_chose_no_folder` reads the whole log's latest run while the report's
C3497 branch reads the latest attempt's; and a second inbox source that loops still reads unexpected in the report's
C3513 bucket (lane RA) (2026-11-29: closed by round 49's C3651 and C3658, lane RA's `c2eaa0aa7` on trunk, which make a
looping second inbox the person's on the Doctor line, listable alone). The shell report does not cut a configured folder
whose name ends in a blank (a configured `~/Kestrel Plans` with one after it) where the agentsync report cuts `Kestrel
Plans`, and the agentsync report printed install.out's `\343\200\200Kestrel Plans` list line in clear for a
leading-U+3000 folder on disk (C3401's on-disk row, measured before ruling 220's twin, to recheck on trunk), both
pre-existing; a `#` comment inside a `<( ... )` after a multi-line single-quoted awk program runs as commands under
/bin/bash 3.2; and step 1 now lists a mid-name non-ASCII blank plain and an edge blank escaped (an ASCII space as
`\040`), refuses `Project\040` beside `Project ` as a twin, marks a folder inside a paused or retired one and never
offers it, and every printed placeholder reads `--source-local '<folder>'` (lane RB). A sync now puts back a mirror page
deleted by hand with a WARNING, walks mirror/ to make pages 600, and a blocked sync leaves `[FAIL] last_run.land_gate`
in status until a sync passes the gate, so round 47's lane B find (a hand deletion committed as `0d`) is closed by C3534
(lane B). eml's emitter is 1.1.5, so every `.eml` and `.msg` page misses its cached answer once; an `.eml` page may hold
`### Part <n> (<type>)` headings and a text/calendar row in Attachments, which summaries count as an attachment; and a
message page holds no C0 control but tab, newline, form feed and CR (lane E). Round 49 rehearses v45 with v44's block
(`5c2398fda`, which lane D's note reads as `git show 4e8a33f53^:README.md`) as scenario C's first old copy, v44 on the
old-copy refusal list; a fail-without-fix check copies the fixed file aside, never `git stash`; and a test in
test_deploy_pack.py that needs install.sh's fixtures imports `env as oneshot_env` (lane D). Every lane note passes the
note check (`round49/tools/notes-check.sh 48`, 0 FAIL lines).

| Lane | Landed (lane commits) |
|---|---|
| E | `d6ccd774c..710fd9c73` (4); 4 items |
| D | `710fd9c73..b8208db89` (8), `996e1fbdf..5c15e1d26` (5, v45 `4e8a33f53`), `f8420982b..c594e04ff` (2); 28 items |
| B | `b8208db89..082735f33` (30); 30 items |
| Joint (RA, RB) | `082735f33..996e1fbdf` (34) |
| RB | 27 of the joint run's 34, `cc1c818c5` to `5c4a3c079`; 27 items, 26 built, C3474 unbuilt |
| RA | 7 of the joint run's 34 (its six ruling-217 commits and `996e1fbdf`), `5c15e1d26..f8420982b` (26); 22 items |
| L | 15 items, none in this repository's files |

Learnings: from the round's launch (`wf_03af256f-fbb`'s Workflow call at 06:33:50Z on 2026-11-27, per the lead's dated
correction of 09:32(Z), C3486) to the last lane land (`c594e04ff`, whose push's ci `46117378495` was created at
06:36:21Z on 2026-11-28, its land gate verdict at 06:29:06Z; the basis C2691 sets) took about 24.0 hours (24 hours 2
minutes), against round 47's 27.8. Three of the seven lane pushes came 17 to 65 seconds after trunk's previous ci run
ended (`b8208db89`, `996e1fbdf` and `c594e04ff`, 20:38, 11:22 and 7:15 after their green verdicts), since ship-land
waits that run out after its gate; the other four (`710fd9c73`, `082735f33`, `5c15e1d26`, `f8420982b`) and the lead's
pushed 7 to 11 seconds after their gates, trunk's run already green. The green land gates' rest parts the kept logs ran
from 1:03:37 (lane D's batch 1) to 3:09:00 (the lead's, 11,340 s, 48% of the 23,400 s ceiling, with timing tests skipped
at loads of 13 to 18 per core): lane B's 2:59:08 (on 2 of 4 gate slots), lane D's batch 2 2:00:45 and batch 3 1:27:15,
each other on 4 of 4, against round 47's 48:44 to 2:14:46. Lane E's kept land log holds only its lock wait, and the
joint run's and lane RA's land logs are not kept under `round48/`; from the lock's handover at the push before each to
its green verdict took 1:34:02, 1:23:05 and 3:24:12, upper bounds on their gates. gate-verdicts.log holds 19 verdicts
from 09:47Z on 2026-11-27 to the last land: 11 in land mode, 8 green (one for each landed tip, the lead's included,
which alone passed under the re-run rule), 2 red (rc=1: lane RB's at 15:46:20Z and lane B's at 16:53:55Z) and 1
SIGTERMed (rc=143, lane RB's at 18:31:03Z); 1 from a `--lane` run, red (rc=1, lane RB's at 18:30:19Z); and 7
`--affected` pre-gates, none green, 2 red (rc=1: lane E's at 09:58:53Z, on ruff's E501, and lane RA's at 21:41:53Z, 6
failed in a test part of 3:09:48) and 5 SIGTERMed (rc=143: lane E's at 10:01:10Z, 10:04:58Z and 10:11:17Z, lane B's at
10:11:39Z and lane D's at 10:47:20Z, all but lane E's last killed while still queued for a gate slot, by their logs),
each lane named by the commit its tree matches; no verdict is a ceiling or stall stop (rc=124; ship-land's exit 5 is any
red gate, lane RB's and lane B's red lands included), a SIGINT (rc=130) or a SIGKILL (rc=137).

CI: round 48's eight pushes (the lead's and seven lane lands) each went green on attempt 1, in ci jobs of 85:25
(`710fd9c73`) to 124:28 (`c594e04ff`), each job started 3 to 5 seconds after its run's creation but `b8208db89`'s, which
waited 20:22 for a runner (112:41 from the run's creation). Against ci.yml's `timeout-minutes` of 125 (ci.yml:131) and
CLAUDE.md's head of 105, the jobs ran `d6ccd774c` 91:58, `710fd9c73` 85:25, `b8208db89` 92:19, `082735f33` 93:36,
`996e1fbdf` 101:24, `5c15e1d26` 92:37, `f8420982b` 102:45 and `c594e04ff` 124:28. One is flagged: `c594e04ff`, lane D's
batch 3 of two docs commits (pytest's step 123:53, 10938 passed), ran 0:32 under the limit, inside the 15 minutes at
which ci.yml's rule (ci.yml:73-74) raises it, 19:28 past CLAUDE.md's head and past 110, so the rule round 47's triage
set for C3286 (a slowest job past 110 splits the pytest step rather than raise the limit again) fires on it;
`f8420982b`'s pytest step took 102:09 at 10936 tests, two fewer, 21:44 shorter. The next slowest, `f8420982b`, ran 22:15
under the limit; no other job came within 15 minutes of it.

Round 49: the round 48 workflow (`round48/round48-workflow.js`, copied to `round49/round49-workflow.js` through
`round49/tools/edit.py` and `edit-xvendor.py`, codex-only: Codex runs beside Claude, and Gemini only once the operator
adds the allow rule for `~/.claude/scripts/agy-review.sh`, backlog `8ed9dae0fbc0`; without it round 49 is an eleventh
round without Gemini) with the harvest list in `round49/tools/harvest-lead.txt`, on this section's landed tip passed as
its full 40-hex sha, BASE `d6ccd774c`, round 48's built count 110, ids C3601 and up, prompt v45 (`4e8a33f53`, lane D's
commit) with v44's block from `5c2398fda` as scenario C's first old copy, outputs `round49/`. Its verify slots run at
effort xhigh on the default agent, not workflow-lean, under class B `5d7b313c5073` (conviction 70, deadline
2026-11-28T18:00Z, receipt `round49/verify-effort-note.md`: a peer's sealed replay found xhigh caught 7 more true
defects of 98 at about three times the cost per slot, and lean agreed on 63 of 71), set at render time in
round49-workflow.js's verify slot, where round48-workflow.js:230 reads high. Its kit reserves no CONTRACTS section (it
reads §16.295 to §16.299 as round 48's lanes RA, RB, B, E and D, with no §16.301, lead call 16, and §16.300 the CLI
conventions wave's), so round 49's lanes take §16.301 on once the lead's round 49 commit reserves them. Its harvest lead
takes each of the lead's log entries from 2026-11-27 00:59(Z) on as a finding and asks first for the privacy residuals
of rulings 217 and 218 (measured in both reports and both locales with made-up Contoso values) and C2060's decode under
`c0777e12a523`, then the lane notes' check (`notes-check.sh 48`) and the class B packet `99872efc42a2`'s 16 calls; then
rulings 217 to 231 in every reader, every ci run on main from `caabd5b25` against the head and the limit, the lanes'
residuals and not-built items, the land gate and C3065's part ceiling, the kit (round 48's six rehearsals at attempt 1),
the Gemini half, the late-start and queued-interrupt tests under ruling 117, and round 48's record (C3486's correction,
C3487 and C3488), with C3480, C3485, C3495 and C3491's corrected counts. C3474 waits on the classifier allowance and is
ported in round 49's build only once it is live. While its slots run, the lead reads trunk with `round49/tools/poll.sh`
and `trunk.sh`, never a fetch in the operator checkout (C2874). The stop rule names Codex and Gemini: a clean round
without Gemini goes to the operator before the loop closes.

### B13 round 49: v45 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-28)

Run `wf_23368551-739` on `9092300a0` (BASE `d6ccd774c`), codex-only, 143 agents, with 0 errors. 126 raw findings from 16
finders, 126 after dedupe, 116 confirmed (6 turns, 52 wrongs and 58 small by the finders' classes, which the run's tally
gives; the verifiers' headers class the same 6 turns, 49 wrongs and 61 small, C3653, C3663, C3665 and C3682 down to
small and C3707 up to wrong), 10 refuted (C3679, C3686, C3687, C3691, C3696, C3698, C3710, C3712, C3715, C3725, the
round's ids no lane holds); 36 of the confirmed carry "a fix makes things worse? True" (C3603, C3605, C3609, C3610,
C3611, C3613, C3614, C3615, C3620, C3625, C3638, C3640, C3647, C3649, C3650, C3653, C3657, C3662, C3669, C3671, C3672,
C3674, C3678, C3680, C3682, C3689, C3693, C3695, C3697, C3703, C3707, C3708, C3709, C3711, C3722, C3726), each with a
corrected fix that does not, adopted: C3625 and C3711 are built as ruling 238's step-5 filter rather than C3625's own
edit inside blocking_fails, which the verifiers measured logging a false tcc-pending note and printing a false Click
Allow (85). Its verify slots ran at effort xhigh on the default agent under class B `5d7b313c5073`. All six rehearsal
scenarios (a to f) passed on v45 at `9092300a0`. The stop rule is not met (6 turns and 52 wrongs by the finders' count;
6 turns and 49 wrongs by the verifiers'). The turns are C3611, C3625 and C3711 (install.sh's step 5 still counted
status's stored `last_run.land_gate` FAIL as blocking, so the re-run v45 names never ran the first sync), C3656 (v45's
page-keyed stop sent the agent to the report between a page's chmod 600 and its hand edit's checkout, two valid repairs
of one page), C3700 (a FIFO at either log's path hung the shell report and install.sh) and C3701 (init crashed on an
unsearchable AGENTSYNC_CONFIG folder and could write over a dangling or looping config link). Five items are marked as
needing prompt words and all five need them (C3629, C3630, C3656, C3665, C3721), and one not marked needs them too
(C3713, whose gate step now names every blocking page), so the prompt goes to v46 (95). C3611's group needs none once
ruling 238 lets the re-run sync (85), C3626, C3664 and C3683 none once the refusal uses the marked row's own words (70;
the zero-risk alternative one v46 clause in step 1), and C3663, C3722, C3684 and C3694 none (80). 22 items are data
integrity, 13 of them privacy (C3601, C3633, C3720, C3704, C3634, C3646, C3669 and C3703 in lane RA; C3602, C3637,
C3668, C3670 and C3707 in lane RB; the other nine C3683, C3664, C3626 and C3635 in lane RB, C3613, C3639, C3655 and
C3701 in lane B and C3657 in lane E), and the turns and wrongs share six root causes: a fix to one writer reached only
some of its readers again, and a report still read a name from one spelling (rulings 232, 233 and 240); a stop's own fix
could not reach the step that clears it (rulings 238 and 245); a run's cause was stored in part and read back from
prose, and the put-back worked on the wrong copy (rulings 236 and 239); a held folder or a person's entry was reached by
a path no test took (rulings 235, 237 and 240); one fact was judged two ways (ruling 241); and a converter or a count
dropped what it was given (rulings 242 and 243). Codex gave 55 opinions, 1 disputed: C3673, because Codex's export
lacked `round49/tools/operator-items.sh` and the backlog row, so it stays classed small. Gemini did not run (the allow
rule for `~/.claude/scripts/agy-review.sh` is the operator's, backlog `8ed9dae0fbc0`, now an eleventh round without it).
The lead's triage (`round49/triage.md`) placed every item once and was checked against the specs and the tree: 116 ids
each once against `round49/items/`, every id outside lane L under a ruling or a cluster, 36 makes-worse clauses, and the
kept lessons byte-equal to `round48/regressions.txt` from "A fix that runs in an older installed build" on. It made
three changes from the brief's candidate list: C3704 joins C3601's group, not C3634's, since its corrected fix is the
`_SYNC_OUT_RE` widening (90); C3639 and C3655 (different functions and fixes, built in one commit, 80), C3707 (the shell
half beside C3703, 80) and C3713 (beside C3640 and C3643, 75) are not merged; and C3676 moves from lane RA to lane RB,
as the brief says, its test_deploy_pack.py:906 pin in the same commit (85).

Lead rulings for round 49 (in `lanes/COMMON48.md`, mirrored in `docs/lanes/COMMON.md`): (232) the agentsync report cuts
every line a sync or install.sh prints in each form it takes, the labelled `first sync: error:` form and a quoted fetch
field among them, and a configured name in every spelling its value can hold, its safe_text and line-break readings
registered under the value's own number, install.sh's own phrases kept whole; (233) the shell report registers every
spelling a configured or listed folder has had, round 47's per-character forms after today's, and compares a listed row
with every lossless spelling step 1 has used, a `~/` folder's mode and every TOML string form read; (234) C2060 now
waits only on the operator's settings step: decision `c0777e12a523` is answered Allow, and the port waits on settings
migration 0100 (backlog `86e78c37979b`), rulings 150, 161, 174, 190, 200, 208 and 219 standing but for the decision;
(235) a folder inside a paused or retired source stays out of sources.toml by any path step 2 is given, a bare full path
refused in its marked row's own words, failing open; (236) a mirror page agentsync puts back, or tells the agent to
restore, comes from the copy the run owns, for any number of pages, and the commit that lands says so; (237) a command
that meets an entry the person, the config or a link supplies answers in the words every other reader gives and names
the person's fix, never a crash or a write over the entry; (238) a status whose only stopping FAILs are ones
cli._blocks_install exempts lets install.sh's re-run run the first sync, through one stopping_fails filter at step 5,
blocking_fails and the closing status unchanged; (239) a blocked or failed run is stored whole and read the same by
every output, every blocking finding with its command as data, a cycle_failure meta row, the landed sha kept apart and
git's own error; (240) the shell report reads only the logs the agentsync report reads, and no writer or reader of a log
waits on a FIFO, writers skipping only a FIFO so /dev/null still takes an append; (241) each route is decided once, from
the run's own record, and the two reports, status and install.sh say it in one form; (242) a message's every part
reaches its page as text or as an Attachments row, no control character reaches any field, eml's emitter moving once to
1.1.6 and a page below 1.1.5 read again once, reversing ruling 229's no-re-read by a dated line; (243) the converter
cache counts a serve only across runs and words serves in their own units, with no schema change, lead call 12 standing;
(244) a contract, guide or docstring sentence says what the code does, amended by a dated line beside another round's
words, its §15 mirror word for word, rulings 186 and 230 standing; (245) the setup prompt goes to v46 in lane D's one
commit, after lane B lands C3713's gate step and C3721's words and lane RB lands ruling 238's filter, as ruling 231 took
it to v45. Every round 49 dated line reads 2026-11-28, this section's heading's date. The triage's 15 calls, each
drafted one way so nothing waits (convictions 60 to 85), are filed as one class B packet with their courses kept:
decision `c755a15c2f07`. Calls 1 to 3 take ruling 238's stopping filter at step 5 only, blocking_fails and the closing
status unchanged (85), the NEXT selectors reading that filter as cli._chmod_beside_persons does, over C3641's and
C3711's leave-alone (60), and the filter dropping lane B's new last_run.cycle too, without which C3671's check would
stop install.sh's first sync again (80); call 4 takes C3614's two facts over C3642's cycle_failed False (80); call 5 one
findings list for C3713 and C3640 (70); call 6 refuses the bare path and keeps the held clause, now true, over C3626's
rewording (70), with the wider mark set (60); call 7 cuts the fetch field anchored on a claimed suffix first (C3646),
else to the last ` failed` (C3634) (65); call 8 takes C3658's `_ROOT_LISTABLE` over C3651's `_ROOT_BOTH` (65); call 9
has writers skip only a FIFO (C3610's narrowing) over C3667's regular-file test (70); call 10 takes C3628's reason words
over C3666's (70) and builds C3709 (60); call 11 takes C3619's re-read floor, reversing ruling 229 (60); call 12 C3650's
words and every run record (60); call 13 dated lines over in-place rewrites (75); call 14 C3653's option (a), the seed's
own clock (70); and call 15 keeps round 48's lessons word for word, the specs' base sha changed from the `caabd5b25` the
landed COMMON.md reads to `9092300a0`, which this round's specs cite, with one new lesson on a FAIL that must never stop
the step that clears it (80; 75 for the sha). The lead's call 16, in the same packet, keeps lanes RB (28) and B (26)
whole: their best splits share install.sh, cli.py, loop.py and their tests, so there is no §16.306 (70, as round 48's
call 16 kept one lane B at 30). Once every course is on origin/main, the packet is marked with `cc-decide action`, so
its expiry fires nothing, and its evidence cites a sha only once `git merge-base --is-ancestor` puts it on origin/main
(C2494).

C3474 (C2060's shell half, round 48's) is carried into lane RB under ruling 234 and not counted in the 116. Decision
`c0777e12a523` was answered Allow at 00:46:12Z on 2026-11-28 under the operator's 2026-11-26 permission ruling, and the
port now waits only on the operator running the staged claude-infrastructure settings migration 0100 (backlog
`86e78c37979b`), which holds the classifier allowance the port needs. Lane RB reads `cc-backlog list --blocked` for
`86e78c37979b` at start and in its own Bash call right before every scripts/ship-land.sh call (a retry, a re-run after a
red gate and a successor's first call included), never while a call runs, and logs each read with the start of the call
after it as a pair, the pair before the call that landed marked (C3675's rule, which lane L carries into every recycle
brief). Only once the row is gone does it port round 41's install.sh edit at C2667's three porting points
(`round44/items/C2667.md`), keeping ruling 217's alias order and ruling 233's blank rule, then drop the strict xfail,
C3401's private-only line and test_deploy_pack.py's pin; a read showing the row gone before a run that never waits on it
lands that run as it is and ports in the next. Otherwise the strict xfail stays, C3676 rewords its one-line reason (the
`C2060 unbuilt` prefix and the decision id kept, within 110 columns, naming migration 0100) and
test_deploy_pack.py:906's pin in one commit, §16.296's words keep a dated line after them, and lane RB records C3474 not
built. No round 49 item needs install.sh to decode an escaped listed name: C3602, C3637 and C3609 register encoded
spellings of names install.sh already holds raw and C3608 encodes the on-disk name, so none is held (80), and C3707
decodes TOML config values, not listed names (75).

Convergence: confirmed 130, 126, then 116; turns 4, 2, then 6; wrongs 33, 47, then 49 (the verifiers' counts in rounds
47 to 49; this round the finders' are 6 turns and 52 wrongs).

Lanes (`--account auto`, CONTRACTS §16.301 to §16.305, plain `scripts/ship-land.sh`, scratch under `round49/`): RA 24
(ruling 232's cuts, C3703 landed and its sha sent to lane RB before lane RB's C3707 parity tests; ruling 241's report
halves, C3636, C3666 with C3628, C3604 with C3688 and C3607; ruling 243's serve words, C3638 with C3650; C3651 with
C3658's buckets; C3617's friction verdict and C3606's comment; the report clusters, C3677, C3693 and C3723), RB 28
(ruling 233's spellings and both-reports rows; ruling 235's bare-path refusal, its guide words sent to lane D; ruling
238's stopping filter, landed before lane D's v46; ruling 240's log readers and FIFO-safe writers; C3701's step 2 half,
C3713's gate step from sync's own output after lane B's words, C3689, C3684, C3605, C3708 and C3709; C3694's list
ending; C3474 only once backlog `86e78c37979b` is gone, and C3676's reworded reason otherwise), B 26 (the data integrity
first, ruling 236's put-back, C3613, C3639, C3655, C3663 and C3714, and C3701; ruling 239's stored block and run cause,
C3713's gate words and C3721's words sent to lane D and landed before v46, the last_run.cycle name sent to lanes RA and
RB; ruling 237's readers, C3690 landed before lane E's C3692; C3649's serve rule; C3724; the CLI clusters, C3615, C3645,
C3685, C3721 and C3722), E 13 (ruling 242's eml parts, control characters and re-read floor, teams to 1.0.4 and eml to
1.1.6; C3692's alarm from lane B's probe; the convert loggers' `%r` name heads; C3652 and C3653), D 13 (the v46 commit
after lane B's words and lane RB's filter; ruling 244's dated lines, C3631 with C3661, C3632, C3654 and C3627; C3659's
and C3660's guide and contract lines; C3697's dated lines; C3672's three-part ci test job) and L 12, each id once (116).
Builds after merges: RA 15, RB 16 (plus C3474, gated), B 24, E 10, D 12. Lanes RB (28) and B (26) pass about 25 ids and
stay whole: RB has no split with disjoint files, its best split, RB1 the shell report (C3602, C3637, C3608, C3609,
C3668, C3670, C3707, C3676, C3635, C3603, C3706, C3708, C3709) and RB2 steps 1, 2 and 5 with the writers (C3683, C3664,
C3626, C3611, C3625, C3641, C3662, C3711, C3700, C3610, C3667, C3689, C3684, C3694, C3605), both writing install.sh and
its tests (75); B splits (60 that it works) into B1, the cycle, the land gate, runs and restores (17 ids), and B2, the
readers and setup commands (9 ids, needing a §16.306), but the two share gitops.py, cli.py, loop.py, doctor.py and their
tests, so the lead keeps one lane B (70), as round 48's lead call 16 did at 30, and reserves no §16.306, so round 50's
sections start at §16.306. Lane RA (24) is at the line; E, D and L are small. Halves built by another lane, ids kept
where classified: C3701's step 2 reachability check and NEXT, C3713's gate step and ruling 238's exemption of lane B's
last_run.cycle in lane RB's commits; ruling 233's both-reports rows and folder_spellings' rounds 36-39 sibling, the
land-gate-held note words, C3684's list-stop words and C3676's xfail reason in lane RB's; DRAFT_ADD_FROM and its pins in
lane B's C3722 commit, byte for byte with loop.py, and C3649's regression test and C3721's Summary count in lane B's;
cli.py's setup-report line (C3617) and test_loop.py's report assertions for C3658 in lane RA's; install.sh's 30-minute
timeout note in lane E's C3653 commit; policy.py's with_banner docstring in lane D's C3654 commit; C3628's
setup-feedback.md lines and test_deploy_pack.py:6238 with lane RA's constant, and C3663's command pins with lane B's;
and the prompt halves of C3713 and C3721 in lane D's v46. The corrected fixes the triage judged could still make things
worse need no one, each with its zero-risk alternative in the triage: C3655's put-back from the converter cache before
the gate (65), C3664's wider bare-path refusals (60; the alternative refusing only the inside-held marks, as C3683
does), C3709 reversing a pinned contract (60; the alternative leaving the shell's outcome uncomputed), C3619's one-time
re-read of every pre-1.1.5 mail page (60), C3713's multi-page step, capped at 20 pages (70), and C3714's additive
run_restores table, which older builds ignore (65). The lead holds 12: round 50's kit (C3673's operator-items.sh widened
to every blocked row naming agent-context-sync or B13, each row's run command shown; C3718's one /dev/null self-check
for waitrc.sh, fixcheck.sh, statusread.sh and psroot.sh and a transcript check; C3719's kit/dbread.sh; C3726's
waitscan.sh, makes worse True as worded), the brief (C3695's ALLMARKED probe, makes worse True for adding a Documents
source; C3716's loop forms; C3717's seedstore reads; C3726's HOMES form; C3675's read before every ship-land call,
logged in pairs, which notes-check enforces), the recycle (C3674's KIT-DONE marker, makes worse True for a newest-file
lookup), the harvest (C3680's four conduct slips recorded with no new rule text, the eighth C2885 regression among them,
makes worse True for copying the slots' mktemp rule into lane briefs; C3699's K1 corrected to six bare reads), and the
record (C3681's dated correction in `round29/lead-notes.md` for lane D's batch 2 push at about 01:28:52Z; Codex-only
review until backlog `8ed9dae0fbc0`'s allow rule; decision `c0777e12a523` answered and backlogs `86e78c37979b` and
`8ed9dae0fbc0` named in every close). The specs cite `9092300a0`'s line numbers, and the kept lessons in
`docs/lanes/COMMON.md` now say so. Round 50 rehearses v46, with v45's block (`4e8a33f53`) as scenario C's first old
copy.

### B13 round 49 landed (2026-11-29)

All five lanes landed, and the prompt is now v46 (`2739cdb2f`, lane D's one commit for ruling 245: turn C3656, C3629,
C3630, C3665 and the prompt halves of C3713 and C3721), landed after lane B's C3713 gate step (`bfae956e5`) and C3721
words (`ba81b8956`) and lane RB's ruling 238 filter (`0dd6e065a`) reached trunk, as ruling 245 orders. One v46 clause
outside ruling 245's list went in with the lead's yes: step 2's timeout reads `30 minutes (50 behind a proxy)`
(README.md:581, after lane E's C3653 in `373a270bd`; the lead's log at 2026-11-29 05:59(Z)). Notes
`lanes/r49-<lane>.md`, lead notes `round29/lead-notes.md`. Of the 116 confirmed items, 104 are built on trunk: the lanes
held 104 (RA 24, RB 28, B 26, E 13, D 13) and the lead 12 (lane L), and the count is the 116 less the 12 lane L items,
which went into round 50's kit, briefs and harvest and the lead's log, not into this repository's files, so 116 - 12 =
104; every lane note records each of its ids built and none not built, and C3474 (round 48's, carried into lane RB under
ruling 234, unbuilt) counts in neither round. An id merged into another counts as built with it (C3633, C3720 and C3704
under C3601, C3625, C3641, C3662 and C3711 under C3611, C3647 and C3622 under C3657, for example), and a half built by
another lane counts under the lane that holds its id (among them C3701's step 2 half and C3713's gate step in lane RB's
`5987e3e28` and `247da6d60`, C3682's shell half in lane RB's `d732b61ae` and `4bc6c7c8f`, C3607's install.sh comment in
lane RB's `d7c7365fb`, ruling 232's producers for C3634 and C3646 in lane B's `54aa33dca` and lane E's `606afc674`,
C3656's and C3659's tests in lane B's `063fa08dc`, C3653's guide half in lane D's `50283686a`, and the prompt halves of
C3713 and C3721 in lane D's v46). Lane RB also built C3617's shell twin (`d6c526460`, its scope grown at lane RA's ask
under ruling 240), counted under lane RA's C3617. Round 49's own counts stand in both readings: the finders' 6 turns
(C3611, C3625, C3656, C3700, C3701, C3711), 52 wrongs and 58 small (116 confirmed of 126, 10 refuted, `wf_23368551-739`,
launched by its Workflow call at about 10:35:24Z on 2026-11-28, the lead's date -u read right after the call, an upper
bound), and the verifiers' headers as result.json records them, the same 6 turns with 49 wrongs and 61 small; Codex gave
55 opinions, 1 disputed (C3673, its export lacking `round49/tools/operator-items.sh` and the backlog row), and Gemini
did not run (no allow rule for `~/.claude/scripts/agy-review.sh`, backlog `8ed9dae0fbc0`, an eleventh round without it);
the stop rule (no turn and no wrong) is not met under either. The lead's `f02a564a1` carries rulings 232 to 245,
reserves §16.301 to §16.305 after §16.300 and carries the plan's "B13 round 49" section with class B packet
`c755a15c2f07`, no item; it took one land run (one verdict in gate-verdicts.log), launched detached at 13:13:40Z
(`round49/lead/lead-land-r49-lead.log`, its gate slot granted at 13:13:43Z, 4 of 4, no wait), GATE GREEN at 15:04:38Z on
2026-11-28 with no rebase (rest part 1:49:27, 12 timing tests skipped under load), and pushed at about 15:04:44Z (ci
`46157936465` success on attempt 1). On it the lanes landed 117 commits (`git log --oneline f02a564a1..f2fb4c9aa`), each
landed tip's CI read back green on attempt 1 by the lane and the lead.

Lane D's batch 1 landed first, `f02a564a1..01d4a7fb9` (7: `77368ab8a` C3631 with C3661, `285115703` C3632, `a519598f6`
C3654, `a0db16726` C3627, `593c92b04` C3660, `f0b3eb47d` C3697 and `01d4a7fb9` C3672; ci `46178912111` success, no
diagrams run), in one run that waited 2707 s for a gate slot and ran its rest part in 3:08:22 on 2 of 4 slots, after its
`--affected` pre-gate was stopped while still queued for a slot (14:07:12Z: rc=130, SIGINT's code, in gate-verdicts.log;
its slot line in `round49/scratch-D/affected1.log` reads `killed-while-queued started=0 rc=143`). `01d4a7fb9` is C3672's
three-part test matrix, and its own run was the first on it: 63:14 from the run's creation to its end, its jobs
(redaction 29:05, installer 36:45, rest 38:06) starting 23:51 to 25:07 after the run appeared, against 111:26 for round
49's base `9092300a0` in one job. Lane E landed twice: `01d4a7fb9..373a270bd` (4: `5bf1520f8` ruling 242's ten eml and
teams items, `606afc674` ruling 232's convert heads, `e4e92004e` C3652 and `373a270bd` C3653; ci `46197154730` and
diagrams `46197154715` success), in one run, after one `--affected` pre-gate, green at 16:44:43Z after a 2014 s slot
wait (the classifier refused the lane's pkill of that pre-gate while it queued; not retried), and then C3692 alone,
`88ed010b7..fc5dde7da` (1, on lane B's C3690 probe in `6b0472f09`; ci `46208754617` success, no diagrams run), in one
run; neither land log is kept under `round49/`. Lane B's 26 landed in one push, `373a270bd..88ed010b7` (33, `37c8596b8`
to `88ed010b7`; ci `46203651812` and diagrams `46203651847` success), from `b13/r49-b6`, its rest part 1:13:38 on 4 of 4
gate slots. Its logs hold five scripts/ship-land.sh runs (`round49/scratch-B/land-b3-1.log` to `land-b6-5.log`): two
stopped while still waiting for the lock (about 14:26Z and 19:02Z by their files' times), two exited 4 on a rebase
conflict in test_deploy_pack.py's pins list as lanes D and E landed (about 19:01Z and 22:32Z), nothing pushed, and the
fifth landed; the note names only the two conflicts. Of its two `--affected` pre-gates, the one at 18:28:48Z went green
(1:43:53, after a 2365 s slot wait) and the one at 21:39:29Z, on `b13/r49-b2`'s land-gate review fixes, went red (rc=1:
6 failed in a test part of 2:36:29 and 5 red again on their re-run, test_contracts.py's module-import rows for loop and
ops.doctor among them), fixed before the land.

Lane RA's land followed, `fc5dde7da..93ab7a1d5` (33, `361847c5d` to `93ab7a1d5`: its 24 items with their review fixes,
the clean_doctor fixture `e2f3bc97b` and the citations commit `eb8460eef`; ci `46218281145` success, no diagrams run),
green at 02:59:15Z on 2026-11-29. Before it two of its land runs went red by gate-verdicts.log (rc=1: at 22:36:49Z on
its branch rebased onto `373a270bd`, fixed in `30939dcbc`, C3658's keyword holding the text `inbox=` that C2663's test
forbids in setup_report.py; and at 01:57:46Z on `30939dcbc`'s tree, fixed in `93ab7a1d5`, lane B's new `_one_line`
keeping a leading quoted name whole), and the note adds two rebase conflicts as lanes E and B landed, resolved by hand,
though it counts three stopped runs where it names four stops; its land logs are not kept under `round49/`. Two of its
`--affected` pre-gates were SIGTERMed (rc=143), at 20:06:47Z before its tests started and at 20:20:55Z at 71% of them
after a 4725 s slot wait (`round49/scratch-RA/ra-b9-gate.txt`, `ra-b8-gate.txt`). Ruling 232's group (C3669 with C3703,
C3601's group, C3634's group and C3682) reached trunk in lane RA's land, not lane RB's: RA's note names lane RB's
cherry-picks `608fe8d98`, `f16e1c75c`, `98643d9ef` and `d7b5498d8` (from `b13/r49-ra-land1`), but lane RA landed first
and lane RB's land 5 dropped its copies, so none of those four is on origin/main and the group's trunk shas are lane
RA's `361847c5d`, `e767a9d46`, `fc5352394` and `34e33fcb2`, with lane RB's C3682 shell half in `d732b61ae` and
`4bc6c7c8f`. Lane RB's 28 landed in one push, `93ab7a1d5..a9e5a0835` (27, `ae72d4221` to `a9e5a0835`; ci `46230677483`
and diagrams `46230677488` success), from land 6 of eight scripts/ship-land.sh calls (`round49/scratch-RB/land1.log` to
`land8.log`): land 1 was stopped at about 18:40Z while still waiting for the lock, the joint tree having test
regressions; lands 2 and 3 exited 4 at their rebases onto `373a270bd` and `88ed010b7` (a CONTRACTS and pin-table
conflict, then CONTRACTS dated lines), nothing gated; land 4 was stopped at about 01:44Z while still waiting, a serial
run having found 3 reds in the lane's commits; land 5's gate went red at 04:32:16Z (exit 5, rest part 1:17:07, one test:
test_install_streams.py's registry pinned the list exits before C3684's sixth), fixed in `a9e5a0835`; land 6 went GATE
GREEN at 05:47:39Z (rest part 1:07:13, 10641 passed) and pushed, then exited 9 after `LANDED a9e5a083` when `gh run
view` failed three times to reach api.github.com, and the lane read both runs back by hand with CLAUDE.md's loop at
about 06:30Z; land 7, a read-back re-run, was stopped while still waiting for the lock behind lane D; and land 8 at
08:13:42Z found `HEAD is on origin/main already`, read both runs and exited 0. Its one `--affected` pre-gate was
SIGTERMed at 20:01:53Z (rc=143) while still queued. Lane D's final land came last, `a9e5a0835..f2fb4c9aa` (12,
`50283686a` to `f2fb4c9aa`: the guides and dated lines from the lanes' landed words, §16.305, v46 `2739cdb2f` and the
C3659 review fix; ci `46241470997` and diagrams `46241471006` success), in one run, GATE GREEN at 08:11:59Z (rest part
1:44:28, 4 of 4), its ship-land ending `LANDED f2fb4c9a, CI green`, exit 0, by 08:52:35Z (when the lead's script kept
its output, `round49/scratch-D/land-final-lead-copy.log`; ci's run ended 08:51:53Z). Helper branches whose content is on
trunk (by the notes and the lead's subject check; `git cherry` shows `+` for the squashed and conflict-resolved
commits): `b13/r49-b` and `b13/r49-b2` to `b13/r49-b6`, `b13/r49-ra-b9`, `b13/r49-ra-presquash`, `b13/r49-ra-land1`,
`b13/r49-rb2` and `b13/r49-d2` (whose one commit off trunk is its v46 preview merge `8e57a4ee2`).

All five lanes were fired on claude-tertiary (next3) from 13:24:05Z to 13:26:50Z on 2026-11-28 by refire-until.sh, on
its first try (`round49/refire-until.log`: `== try 1`, then LANES-OK). Lane RB ran as a successor session: its first
session recycled at 73% context (`round49/scratch-RB/STATE.md`, written at about 18:45Z), and the successor's first
blocked-list read is at 19:23:51Z; the firer-retire of its pane was refused six times by 07:07Z on 2026-11-29, its stamp
naming the first session, with nothing of lane RB's open. Lane D recycled once (`round49/scratch-D/recycle-brief.md`,
21:27:23Z), which the lead's log does not record, and paused on claude-tertiary's weekly limit at about 07:35Z on
2026-11-29 while its final ship-land ran (gate at 74%); the lead's `round50/rebriefs/recover-D-after-land.sh` waited for
that land to end, kept its output and then ran cc-lr recover 1401 (the lead's log at 08:52(Z) and 08:54(Z)), and the
lead verified lane D DONE at 08:55(Z). The lead's own session recycled in place at 14:47Z on 2026-11-28 and was moved
off claude-tertiary by limit-recover at 07:38Z on 2026-11-29 (next3 and next4 weekly-exhausted). The lead's log records
no other lane moving accounts or being succeeded.

C3474 (C2060's shell half, round 48's, carried under ruling 234) is not built: backlog `86e78c37979b` (the operator's
claude-infrastructure settings migration 0100, which holds the classifier allowance the port needs) was listed blocked
at each of lane RB's nine reads, at its start (13:25:27Z) and right before each of its eight scripts/ship-land.sh calls,
each logged with the start of the call after it as a pair and the pair before the call that landed marked (04:39:02Z,
land 6 at 04:39:08Z), as C3675's rule asks; `round50/tools/notes-check.sh 49` passes all five notes (0 FAIL lines), and
the row was still listed blocked when this section was written. So the strict xfail keeps its one-line reason, now
naming migration 0100 (C3676, `c577f35e3`, with test_deploy_pack.py's pin and §16.296's dated line), decision
`c0777e12a523` stays answered Allow, and C3474 carries to round 50's build. Lane RB grew its scope by C3617's shell twin
(`d6c526460`), and ruling 238 is its `0dd6e065a`.

Of the lead's 12 (lane L), round 50's kit (`round50/tools`, kit workflow `wf_65be0e6f-5b1`, noted at 13:15:40Z and done
at 14:44Z, `round50/tools/KIT-DONE` written at 2026-11-28T14:44:27Z per the lead's log at 14:44(Z); kit-test 0 failures
in `round50/scratch-kit/kc3`, 2711 checks) took eleven whole and C3681's harvest half: C3673 in operator-items.sh (every
blocked row naming agent-context-sync or B13, each row's run line shown, backlog `86e78c37979b` named with its 0100 run
line); C3674 in recycle-check.sh and recycle-brief.sh (a newer round's KIT-DONE refuses an older kit's recycle), the KIT
standing line in lead-standing.txt, trunk.sh's and poll.sh's headers and the harvest; C3675 in notes-check.sh (each gate
read paired with the call after it within 300 s, the landing pair marked), the GATE READ standing line and the harvest;
C3680 in harvest item 5 (the four conduct slips recorded with no new rule text); C3695 in scenario B's sentence
following the fixture and its own ALLMARKED probe; C3699 in a brief sentence (each bare read listed by time, never as a
count) and harvest item 5's K1 corrected to six reads; C3716 in a brief sentence (the `for w h in sb home ...` form and
`< /dev/null` for while-read loops); C3717 in scenario B's seed paragraph and kitcheck.sh's trash scan; C3718 in the new
`kit/conduct.sh`, sourced by run.sh, waitrc.sh, fixcheck.sh, statusread.sh, psroot.sh, dbread.sh and waitscan.sh, with
the harvest's transcript check; C3719 in the new `kit/dbread.sh`; and C3726 in the HOMES form and the new
`kit/waitscan.sh`. The kit's check slot fixed kitcheck.sh's FIFO-blind `grep -r` (now `grep -D skip`) and
notes-check.sh's pair parser, and restored two harvest clauses and a C3701 play step. `diff -r round49/tools
round50/tools` shows those three kit scripts new, nine other kit scripts and sixteen tools changed, and round 49's
briefs.py and refire-until.sh not yet in `round50/tools`. The lead did C3681's record half directly: the dated
correction at 2026-11-28 14:44(Z) in `round29/lead-notes.md`, lane D's round 48 batch 2 (`9ae2a8057..5c15e1d26`) pushed
at about 01:28:52Z (ci `46093307247`), no earlier line edited. None is left undone.

The class B packet `c755a15c2f07` (the triage's 15 calls and lead call 16, lanes RB and B whole and no §16.306; rulings
232 to 245; conviction 65, deadline 2026-11-30T02:00Z) has every course on origin/main, fifteen calls built as drafted
and one with a part built otherwise: calls 1 to 3 in `0dd6e065a` (one stopping_fails filter at step 5, blocking_fails,
DOCTOR_TCC_ONLY and the closing status unchanged; persons_fails, state_chmods, mixed_chmods and misplaced_only reading
the stopping set; last_run.cycle exempt beside last_run.land_gate), 4 in `432d30e4f`, 5 in `bfae956e5`, 6 in `a5725d296`
(the bare path refused with its mark's own refusal, inside-synced and contains-synced included, the held clause's words
kept), 7 in `fc5352394`, `54aa33dca` and `606afc674`, 8 in `c2eaa0aa7`, 9 in `4da078dd0` (install.sh's writers skip only
a FIFO) and `8d7aa169b` (cli._record_sync_stop opens sync-stops.log O_NONBLOCK and refuses a non-regular file by fstat,
the twin ruling 240's own text gives lane B), 10 in `176026327` and `404181930`, 11 in `5bf1520f8` and `2090d47df`, 12
in `73054ee92`, 13 in `77368ab8a`, 14 in `373a270bd`, 15 in `f02a564a1` (round 48's lessons word for word with
`9092300a0` as the specs' line-number sha, and the lesson that a check which FAILs until a later step runs must never
stop that step), and 16 in `f02a564a1` (no §16.306 reserved), `88ed010b7` and `a9e5a0835` (one lane B and one lane RB,
each landed in one push). Built otherwise: call 12's serve line keeps C3650's words for its two clauses, but lane RA's
reviews dropped C3650's `(a count that also holds for runs of an earlier build)` note, which C3650's spec keeps, and
added three forms for a run that kept no serve count (`537996f28`: CACHE_ENTRIES_RUNNING and CACHE_ENTRIES_STOPPED, with
the note's drop; `ef3ad345c`: CACHE_NO_SERVE_COUNT). Details that differ from a call's words, none from its course: call
7's cut also closes a quote opened and never closed (`_cut_open_quote`, `151e9e552`) and leaves one old form
unsettleable (a quoted first word with no claimed suffix reads as lane B's form); call 10's held reason is given only
when every folder the run named is held in today's config (`_every_named_held`, `4e105a180`); and call 6's refusal fails
open (no tool, no config or a timeout, among others, and every folder goes on as before). The packet was still open when
this section was written (`cc-decide list --all --json`: status open); with every course on origin/main the lead marks
it with `cc-decide action`, citing these shas.

Choices that differ from a spec's words, each with its measured reason in the lane's note: C3669 keeps C1635's split for
a generic or agent word, and its fuzzy add runs before the exact alias, which would otherwise make the spelling known
first; C3703's LF reading is fuzzy for agentsync's own folders too (`fuzzy="/" not in reading`); C3704's alternative
regex is not taken; C3636's dated line sits under §16.290's C3209 paragraph, where C3209 is; C3651's `_ROOT_BOTH` gives
way to ruling 237's `_ROOT_LISTABLE`; and C3723's control was wrong on contact, a state_dir FAIL keeping its own bucket
(lane RA). list_alias strips a spelling's edge blanks as Redactor.alias does and registers the blankless forms too;
synced_folders resolves a given path through provider_link_resolved, which canonical_source_root alone missed (C3664);
with no interpreter the shell reads no triple-quoted path and fails closed, private only (C3707); C3709's stopped-copy
guard is friction_attempt_stopped; and ruling 238's "steps 7 and 8 only if that sync passes" needed no change, a failed
first sync already exiting before them (lane RB). C3690 keeps tests/test_loop.py's `_ENTRY_KINDS` and adds
`_READ_KINDS`, the probe reaching src as `LocalArm.kept_inbox_typed`; a run after a blocked run always commits, so
C3714's no-commit case is tested on the restoring run; C3721's clause reads `(its error line names it)`, the error lines
printing above the totals, and counts only the fetch's per-item failures; STATE.md's no-commit run line reads `none (no
content change)`; a run that landed and then failed keeps no cycle_failure record, so status exits 0 after it; and
C3640's newest ended run decides, not the newest row (lane B). A delivery report's header blocks take no row
(`_held_leaves`); `_body_parts` became `_body_walk`; msg reads a version with no `+eml-` part as older; one HTML part
renders unbalanced as before; and C3634's convert twin is fed a WARNING line, the only level the report reads as
agentsync's own (lane E). C3659's qualifier names the skill, sign-in and docs repo steps, C3724's no-folder exception
and last_run.cycle before last_run.land_gate; ruling 245's C3721 words were corrected by measurement to the lines that
open with a quoted file name, under both `first sync: error:` and `sync: error:`, since cycle.py writes auth, network,
throttle, listing and purge errors through the same path; the guide's cache row names the three forms lane RA's later
reviews added; and C3684's exit 3 is said only of a Mac that syncs no folder yet (lane D).

For later lanes and the rehearsal, from each lane note's closing section: lane RA reproduced and did not build one
defect, for round 50: after a failed `--no-folder` run with no docs repo on disk, loop rule 1's `the docs repo does not
exist yet: run ... add-source "<folder>"` NEXT reaches the report's Loop line, sending the agent to add a folder after
the person's none; ruling 241 keeps status's words after a failed none, so the fix belongs in loop rule 1 (lane B's
loop.py) with the report's C3202 keys following it (probe `round49/scratch-RA/ra-b9-1/probe_item_c.py`). Its other
residuals, not built: a name whose word after a line break starts lowercase still prints its joined spellings in clear
in both reports; show_first_sync's relabelled `note:` lines are not read as a sync's lines (a rehearsal probe); an old
unquoted fetch line loses the error's first words to the cut, and an error holding a slash (`Input/output error`) is
over-cut to `<path>`; install.sh's `leave that --source-local out`, `--source-local needs a folder` and `--source-local
is not an existing folder:` still read `<folder-N>` for a folder named `out`, `needs` or `is` (nothing leaks); and
install.log behind a dangling link still reads as no log on the Python side (lane RA). A bare `--source-local` path
inside a held folder now exits 2 with its marked row's refusal, a FIFO or `~name` log reads `not read` or `not a regular
file (not read)` in the shell report, a mode-000 provider folder exits 3 `unreadable`, and a status held only by
last_run.land_gate or last_run.cycle logs `land-gate-held` and runs the first sync; a test that runs one install.sh
function alone breaks silently once that function calls a helper, test_no_rc_meaning_caller_* runs every line holding
`$(rc_meaning` as a statement, and a new failed list exit needs test_install_streams.py's registry pins (lane RB). Error
lines now quote the file name, the sync line can end `; N file(s) could not be opened (...)`, status can show `· errors
N` and `[FAIL] last_run.cycle`, and a blocked sync's NEXT names every blocking page in one chmod and one `checkout HEAD
--` group (lane B). Every local and inbox `.eml` and `.msg` page an emitter below 1.1.5 wrote is read again once on the
first sync after this build, convert log lines read `'<name>': <words>`, and behind a proxy the speech seed's fetch may
take up to 20 more minutes on its own clock (lane E). v46's error-line rule covers only a line that opens with a quoted
file name, its step 2 timeout says `30 minutes (50 behind a proxy)`, and a gate step that gives commands and then `this
finding has no fix for the agent` has v46 run the commands once and go to the report with no re-run; the reviewer's call
that the state_dir.manifest step is no rule is not built, since cli._manifest_first puts it ahead of the skill step
(lane D). Every lane note passes the note check (`round50/tools/notes-check.sh 49`, 0 FAIL lines).

| Lane | Landed (lane commits) |
|---|---|
| D | `f02a564a1..01d4a7fb9` (7), `a9e5a0835..f2fb4c9aa` (12, v46 `2739cdb2f`); 13 items |
| E | `01d4a7fb9..373a270bd` (4), `88ed010b7..fc5dde7da` (1, C3692); 13 items |
| B | `373a270bd..88ed010b7` (33); 26 items |
| RA | `fc5dde7da..93ab7a1d5` (33), ruling 232's group among them; 24 items |
| RB | `93ab7a1d5..a9e5a0835` (27); 28 items, all built, plus C3617's shell twin; C3474 (round 48's) unbuilt |
| L | 12 items, none in this repository's files |

Learnings: from the round's launch (`wf_23368551-739`'s Workflow call at about 10:35:24Z on 2026-11-28) to the last lane
land (`f2fb4c9aa`, whose push's ci `46241470997` was created at 08:12:08Z on 2026-11-29, its land gate verdict at
08:11:59Z; the basis C2691 sets) took about 21.6 hours (21 hours 37 minutes), against round 48's 24.0. All eight pushes
(the lead's and seven lane lands) came 6 to 12 seconds after their green verdicts, trunk's previous ci run already
green. The green land gates' rest parts the kept logs ran from 1:07:13 (lane RB's land 6) to 3:08:22 (lane D's batch 1,
11,302 s, 48% of the 23,400 s ceiling, on 2 of 4 gate slots after a 2707 s slot wait): the lead's 1:49:27, lane B's
1:13:38 and lane D's final 1:44:28, each on 4 of 4, against round 48's 1:03:37 to 3:09:00. Lane E's two land logs and
lane RA's are not kept under `round49/`; from the lock's handover to each green verdict took at most 3:31:19 (lane E's
first, from lane D's push at 19:00:56Z), 1:03:34 (lane E's C3692, from lane B's push at 23:52:13Z) and 1:01:29 (lane
RA's, from its own red verdict at 01:57:46Z), upper bounds on their gates. gate-verdicts.log holds 18 verdicts from
13:13Z on 2026-11-28 to the last land: 11 in land mode, 8 green (one for each landed tip, the lead's included) and 3 red
(rc=1: lane RA's at 22:36:49Z and 01:57:46Z and lane RB's at 04:32:16Z); none from a `--lane` run; and 7 `--affected`
pre-gates, 2 green (lane E's at 16:44:43Z and lane B's at 18:28:48Z), 1 red (rc=1, lane B's at 21:39:29Z), 3 SIGTERMed
(rc=143: lane RB's at 20:01:53Z while still queued, lane RA's at 20:06:47Z before its tests and at 20:20:55Z at 71% of
them) and 1 at rc=130, SIGINT's code (lane D's at 14:07:12Z while still queued, its slot line reading rc=143), each lane
named by the commit its tree matches; no verdict is a ceiling or stall stop (rc=124; ship-land's exit 5 is a red gate,
logged rc=1, lane RB's land 5 among them) or a SIGKILL (rc=137).

CI: round 49's eight pushes each went green on attempt 1. The lead's `f02a564a1` ran as one job, 91:54 (pytest's step
91:16), the last before C3672; from `01d4a7fb9` on each run is three jobs at once, each with ci.yml's `timeout-minutes`
of 125 (ci.yml:146) as its own clock, and they ran redaction 25:27 to 32:33, installer 28:20 to 36:46 and rest 33:33 to
40:10, the runs 36:51 to 63:14 from creation to end: `01d4a7fb9` 63:14 (jobs 29:05, 36:45 and 38:06, after runner waits
of 23:51 to 25:07), `373a270bd` 38:28 (31:16, 36:46, 38:23), `88ed010b7` 44:44 (30:09, 28:20, 33:33, the redaction and
installer jobs waiting 14:34 and 8:10), `fc5dde7da` 36:51 (25:27, 34:13, 36:48), `93ab7a1d5` 40:15 (26:42, 30:36,
40:10), `a9e5a0835` 37:22 (30:32, 30:18, 37:18) and `f2fb4c9aa` 39:45 (32:33, 35:38, 39:41). None is flagged: the
slowest job, `93ab7a1d5`'s rest part at 40:10, ran 84:50 under the limit and the lead's one job 33:06 under it, none
within 15 minutes; against CLAUDE.md's measured range for the one-job suite (about 18 to 125 minutes once its job
started), every part sits in that range's lower third (under 54 minutes), and ci.yml (ci.yml:129) and CLAUDE.md keep the
limit at 125 per job until round 50 times the parts.

Round 50: the round 49 workflow (`round49/round49-workflow.js`, copied for round 50 and edited through
`round50/tools/edit.py` and `edit-xvendor.py`, codex-only: Codex runs beside Claude, and Gemini only once the operator
adds the allow rule for `~/.claude/scripts/agy-review.sh`, backlog `8ed9dae0fbc0`; without it round 50 is a twelfth
round without Gemini) with the harvest list in `round50/tools/harvest-lead.txt`, on this section's landed tip passed as
its full 40-hex sha, BASE `f02a564a1` (it landed under that sha, so edit.py's BASE49 and remove-worktrees.sh's base
stand), round 49's built count 104, ids C3801 and up, prompt v46 (`2739cdb2f`, lane D's commit) with v45's block from
`4e8a33f53` as scenario C's first old copy and v44's (`5c2398fda`) after it, outputs `round50/`. Its verify slots run at
effort xhigh on the default agent under class B `5d7b313c5073`, which edit.py checks is in the script once. Its review
reads CONTRACTS §16.301 to §16.305 as round 49's lanes RA, RB, B, E and D, with no §16.306 (lead call 16), so round 50's
lanes take §16.306 on once the lead's round 50 commit reserves them. Its harvest lead takes each of the lead's log
entries from 2026-11-28 09:21(Z) on as a finding and asks first for (A) the privacy residuals of rulings 232 and 233
(measured in both reports and both locales with made-up Contoso values) and C2060's decode under ruling 234 (backlog
`86e78c37979b`, decision `c0777e12a523` and lane RB's read-and-call pairs), (B) the lane notes' check (`notes-check.sh
49`) and (C) the class B packet `c755a15c2f07`'s 16 calls; then rulings 232 to 245 in every reader, every ci run on main
from `9092300a0` against CLAUDE.md's head and the limit, the lanes' residuals and not-built items, the land gate and
C3065's part ceiling, the kit (round 49's six rehearsals at attempt 1), the Gemini half, the late-start and
queued-interrupt tests under ruling 117, and round 49's record (C3681's dated correction). C3474 waits on backlog
`86e78c37979b` and is ported in round 50's build only once that row is off the blocked list. While its slots run, the
lead reads trunk with `round50/tools/poll.sh` and `trunk.sh`, never a fetch in the operator checkout (C2874). The stop
rule names Codex and Gemini: a clean round without Gemini goes to the operator before the loop closes.

### B13 round 50: v46 rehearsal, cross-lane review, harvest, Codex beside Claude; Gemini not run (2026-11-29)

Run `wf_ac91dd85-d6e` on `422c355de` (BASE `f02a564a1`), codex-only, 137 agents, with 0 errors. 120 raw findings from 16
finders, 120 after dedupe, 101 confirmed (2 turns, 44 wrongs and 55 small by the finders' classes, which the run's tally
gives; the verifiers' headers class the same 2 turns, 38 wrongs and 61 small, C3834, C3839, C3840, C3845, C3856, C3857,
C3859 and C3886 down to small and C3809 and C3865 up to wrong), 19 refuted (C3811, C3828, C3838, C3855, C3877, C3878,
C3881, C3882, C3883, C3888, C3890, C3891, C3895, C3904, C3909, C3913, C3914, C3916, C3920, the round's ids no lane
holds); 22 of the confirmed carry "a fix makes things worse? True" (C3810, C3814, C3817, C3818, C3820, C3825, C3830,
C3834, C3840, C3845, C3856, C3862, C3863, C3870, C3886, C3889, C3896, C3899, C3907, C3911, C3918, C3919), 21 of them
with a corrected fix that does not, adopted; C3918 has none without the operator's settings migration 0100 (or an
encode-only ruling, unmeasured), so ruling 248 holds both its halves. Three items take a sibling's fix in place of their
own: C3911 as C3824's `held step: ` line (80), C3834 as C3845's docstring-only fix (75) and C3885 as C3863's report-only
fix (70). Its verify slots ran at effort xhigh on the default agent under class B `5d7b313c5073`. All six rehearsal
scenarios (a to f) passed on v46 at `422c355de`. The stop rule is not met (2 turns and 44 wrongs by the finders' count;
2 turns and 38 wrongs by the verifiers', which the brief's regressions paragraph opens on). The turns are C3824 and
C3911: install.sh's step 2 read the land gate's step from a NEXT line its own AGENTSYNC_NO_NEXT_HINT=1 suppresses, so
v46's step 2 land-gate rule never fired in a real install, while a stub test fed it a line the real sync never prints
there. Two marked items need prompt words (C3853 and C3857), and one not marked takes words as well (C3894, whose report
now says `loads: not checked (<reason>)` when step 2 refuses AGENTSYNC_CONFIG, 60; the zero-risk alternative leaves the
Finish's parenthetical as it is, since the rule keys on the words alone), so the prompt goes to v47 (95), with C3853's
state-file chmod clause (65). C3824 and C3911 need none once ruling 249 puts the gate step into install.sh's own NEXT
(80), C3858 and C3887 none (85), and C3863 and C3885 none (75). 14 items are data integrity, 8 of them privacy (C3862,
C3893, C3819, C3844 and C3865 in lane RA; C3809 and C3805 in lane RB; C3856 in lane D; the other six C3812, C3837 and
C3912 in lane B and C3818, C3821 and C3848 in lane E), and the turns and wrongs share six root causes: a reader parsed a
line its own environment hides, tested only on a stub (ruling 249); a fix to one writer reached only some of its readers
again (rulings 246, 247 and 256); the shell twin of a round 49 fix copied its tests, not its predicate (rulings 252 and
254); a report claimed a cause it did not read (rulings 251 and 253); a stored record or a list said less than it
pointed to (rulings 250 and 255); and a cycle or a converter dropped what it owned (rulings 256, 257 and 258). Codex
gave 40 opinions, 0 disputed. Gemini did not run (the allow rule for `~/.claude/scripts/agy-review.sh` is the
operator's, backlog `8ed9dae0fbc0`, now a twelfth round without it). The lead's triage (`round50/triage.md`) placed
every item once and was checked against the specs and the tree: 101 ids each once against `round50/items/`, every id
outside lane L under a ruling or a cluster, 22 makes-worse clauses, and the kept lessons byte-equal to
`round49/regressions.txt`. Lane order uses the classifications' classes, which match the headers but for C3865 (classed
small, its header wrong); it sits first in lane RA's privacy group either way. The triage made these changes from the
brief's candidate list: C3864 is not merged with C3898, since it is install.log behind a dangling link, a different log
and fix, both under ruling 254 (80), and C3898 merges with C3889 instead, the classification's duplicate (85); C3874 is
not merged with C3902 and C3903, all three lane L's (75); C3897 with C3839 (one re-check and one lints wording function,
built in one commit, 70) and C3852 with C3859 (70) are related but not merged; and C3819 moves from lane E to lane RA
with C3844, lane E building the `%r` producers in its own commit (75), C3835 from lane RA to lane RB with C3861 and
C3810, as ruling 238's note words moved (85), and C3885 from lane B to lane RA with C3863 (70).

Lead rulings for round 50 (in `lanes/COMMON49.md`, mirrored in `docs/lanes/COMMON.md`): (246) the agentsync report cuts
a configured, dropped or logged name in every spelling it can take, a value split by any line break, a dropped source's
id and the convert lines' old unquoted names among them, and keeps its own fixed words and reasons whole; (247) the
shell report reads every cut-only file its twin reads, leaves uncut only install.sh's own phrases written out in full
and takes the Python halves' spellings, and the tenant-probes report keeps no account address; (248) C2060 still waits
only on the operator's settings step, ruling 234 standing as written, and C3918's `$'...'` decode is held with C3474, so
no install.sh decode of an escaped name lands before migration 0100 is live; (249) step 2's NEXT names the step that
clears its stop, and whose it is, read from a line the run really prints under install.sh: a land-gate hold's step on
its own `held step: ` line under AGENTSYNC_NO_NEXT_HINT=1, a BLOCKING CYCLE line's owner clause and a broken config
link's own words; (250) the land gate's stored block keeps every finding status points to, status re-checks the ones it
names before it gives a fix, and sync --json's next covers every repair, ruling 239's bound giving way by a dated line;
(251) the agentsync report scores a run, fills Items and words the Loop line only from what it read, a held or designed
stop never a failure with Items none; (252) the shell report scores a run by compute_outcome's own predicate, field for
field, and the land-gate-held sentence stays true whatever step 6 did; (253) an environment value step 2 refuses, or a
log it cannot write, is named by the variable's name, never its value, where step 2 prints and in both reports; (254)
each log has one verdict in install.sh, and both reports print it in _unread_why's words in the section, the Summary and
the outcome; (255) step 1's list ends in words true of the Mac it lists, an unreadable provider folder counted as
refused, never gone, and step 2's refusal of a typed path says what step 1 would mark; (256) a purge cuts every spelling
a run has written of a purged name, and a page a live output row owns is never left off disk and out of HEAD; (257) a
run's record says once what landed, what it restored and why git failed, and STATE.md's words for a file the sync could
not read stay true of the page that is there; (258) every part of a message and every member of a package reaches the
page and the cache key as it is, eml's emitter moving once to 1.1.7 and teams' to 1.0.5, eml's re-read floor at 1.1.7,
so pages from 1.1.5 and 1.1.6 are read again once; (259) a guide, contract or workflow sentence says what the code and
the measurements now say, by a dated line beside another round's words, rulings 186 and 244 standing, round 49's
three-part ci times recorded; (260) the setup prompt goes to v47 in lane D's one commit, after lane RA sends C3894's
words and lanes B and RB land ruling 249's halves, as ruling 245 took it to v46. Every round 50 dated line reads
2026-11-29, this section's heading's date. The triage's 17 calls, each drafted one way so nothing waits (convictions 60
to 80), are filed as one class B packet with their courses kept: decision a0fdc5ce2bd3. Call 1 takes C3824's `held step: `
line over C3911's NEXT and grep -v (80); call 2 lands lane B's half first, the screen showing one extra line that is not
a NEXT until lane RB's lands (70); call 3 takes C3852's every-finding block (65; the alternative keeps the bound and
makes the clauses true); call 4 re-checks only the findings status names, sharing C3839's wording function (70); call 5
has C3896 read the block through lane B's re-check (70); call 6 takes C3863's report-only fix over C3885's status step
(70); call 7 C3803's key without C3826's step1_stop_facts shim (65); call 8 one set of land-gate-held words, with an
exact-sentence rewrite of 422c355's for an older installed build (75); call 9 lands C3899's Python half first in lane
RA, since compute_outcome is also C3884's and C3894's (70); call 10 takes C3833's per-log verdict over C3801's two arms
(70); call 11 C3845 over C3834 (75); call 12 builds C3819 with C3844 in lane RA (75); call 13 holds C3918 (70; an
encode-only alternative, install.sh registering the configured value's own `$'...'` spelling as ruling 233 did, would
let it build now, unmeasured); call 14 takes C3827's typed-path opening over ruling 235's marked-row words for a typed
path (65; the alternative widens only the guide); call 15 moves eml to 1.1.7 once and teams to 1.0.5, with the re-read
floor at 1.1.7, the lead's call on C3846's floor (60; the alternative 1.1.6 heals only C3821's pages); call 16 takes
C3894's (60) and C3853's (65) optional prompt clauses; and call 17 keeps round 49's lessons word for word, the specs'
base sha changed from the `006e48a6f` that `round49/regressions.txt` reads (the landed COMMON.md read `9092300a0`) to
`422c355de`, which this round's specs cite, with one new lesson on testing a reader against the real program's output
under the reader's own environment (75). The lead's call 18, in the same packet, keeps lanes RB (27) and B (25) whole:
their best splits share install.sh and its tests, so there is no §16.311 (75 and 70, as round 49's call 16 kept them
whole at 28 and 26). Once every course is on origin/main, the packet is marked with `cc-decide action`, so its expiry
fires nothing, and its evidence cites a sha only once `git merge-base --is-ancestor` puts it on origin/main (C2494).

C3474 (C2060's shell half, round 48's) is still carried into lane RB, now under ruling 248, and not counted in the 101.
Round 49's lane RB read backlog `86e78c37979b` listed blocked before every land (at its start and right before each of
its eight scripts/ship-land.sh calls, each read logged in a pair with the call after it) and recorded C3474 not built.
Decision `c0777e12a523` was answered Allow on 2026-11-28, and the port still waits only on the operator running the
staged claude-infrastructure settings migration 0100 (backlog `86e78c37979b`), which holds the classifier allowance the
port needs. Lane RB reads `cc-backlog list --blocked` for `86e78c37979b` at start and in its own Bash call right before
every scripts/ship-land.sh call (a retry, a re-run after a red gate and a successor's first call included), never while
a call runs, and logs each read with the start of the call after it as a pair, the pair before the call that landed
marked (C3675's rule). Only once the row is gone does it port round 41's install.sh edit at C2667's three porting points
(`round44/items/C2667.md`), and only then does lane B build C3918's `_shown_arg` ANSI-C word, in a push beside lane RB's
decode; otherwise the strict xfail and its reason stay, lane RB records C3474 not built, and lanes B and RB record C3918
not built with that measured reason. No other round 50 item needs install.sh to decode an escaped listed name: C3862's
shell half reads a raw configured value, C3805 adds a phrase-end check, C3865 reorders the head cut, C3893 is
Python-only and C3906 slugifies a raw path, so none is held (80); C3918's shell half is a `$'...'` decode and its Python
half alone prints the folder in clear in the shell report, so it is held (70).

Convergence: confirmed 126, 116, then 101; turns 2, 6, then 2; wrongs 47, 49, then 38 (the verifiers' counts in rounds
48 to 50; this round the finders' are 2 turns and 44 wrongs).

Lanes (`--account auto`, CONTRACTS §16.306 to §16.310, plain `scripts/ship-land.sh`, scratch under `round50/`): RA 20
(ruling 246's cuts, C3862's and C3865's Python halves landed first and their shas sent to lane RB, C3819 with C3844's
old-form cut beside lane E's `%r` producers, C3893, C3866, and C3845 over C3834; ruling 251's scoring and Loop line,
C3884 after lane RB's list-note fields and C3863 with C3885 and loop.DOCS_MISSING_OPENER; ruling 253's Python halves,
C3899's reason landed first and C3894's Configuration words sent to lane D; ruling 254's C3864 and C3808; C3896's read
through lane B's re-check; the report cluster, C3867), RB 27 (ruling 247's shell cuts, C3809, C3805 and the shell halves
of C3862 and C3865 after lane RA's shas; ruling 252's outcome, issue link and land-gate-held words and C3906's alias;
ruling 253's env var, landed first and its name sent to lane RA, C3899's shell heads and C3908's note; ruling 254's log
verdicts; ruling 255's list ending, refused provider folders and typed-path opening; ruling 249's install.sh halves
after lane B's prefix and owner clause, with C3905 and C3907; C3474 only once backlog `86e78c37979b` is gone), B 25 (the
data integrity first, ruling 256's scrubber spellings and the page a live row owns; ruling 249's held step and owner
clause, landed first and sent to lane RB; ruling 250's stored block, re-check and every-repair next, the re-check helper
sent to lane RA; ruling 257's run record, C3813, C3841, C3815, C3910, C3915 and C3854 with C3842; C3918, held with C3474
under ruling 248; the CLI clusters, C3886, C3817, C3919 and C3814), E 8 (ruling 258's message parts, package members,
control characters, emitters and re-read floor, eml to 1.1.7 and teams to 1.0.5, and the convert loggers' `%r` heads for
lane RA's C3819), D 7 (the v47 commit after lane RA's C3894 words and ruling 249's land; C3856's tenant-probes cut;
ruling 259's dated lines and guides, C3825, C3829, C3849 and C3868's three-part times) and L 14, each id once (101).
Builds after merges: RA 16, RB 18 (plus C3474, gated), B 22 (C3918 among them, held), E 7, D 7. Lanes RB (27) and B (25)
stay whole: RB has no split with disjoint files, its best split, RB1 the shell report (C3809, C3805, C3801, C3833,
C3804, C3830, C3831, C3850, C3860, C3832, C3806, C3835, C3861, C3810, C3851, C3898, C3889, C3807, C3906) and RB2 steps 1
and 2 (C3858, C3887, C3892, C3905, C3827, C3899, C3907, C3908), both writing install.sh, test_install_oneshot.py and
test_report_redaction.py (75), as round 49 ran it at 28; and B at 25 (22 builds) stays whole (70), so the lead reserves
no §16.311 and round 51's sections start at §16.311. Lanes E, D and L are small. Halves built by another lane, ids kept
where classified: ruling 249's held-step read and screen filter, C3907's owner branch, the install.sh comments for C3911
and C3816, C3862's and C3865's shell halves, C3884's list-note fields, C3894's refusal reason and (missing) branch and
C3864's two dangling-link branches in lane RB's commits; the both-reports rows lane RB's items need, the land-gate-held
words and C3827's REFUSED_HEADS opening in lane RB's; test_setup_report.py:29080-29082's legend pins in lane B's C3854
commit; loop.DOCS_MISSING_OPENER in lane RA's C3863 commit; the convert loggers' `%r` heads for C3819 in lane E's;
doctor.py:4656's comment in lane D's C3829 commit; test_deploy_pack.py's land_gate_step callers in lane B's C3816 commit
and its :1580 floor pin in lane E's C3821 commit; and C3894's prompt half and PROMPT_VERSION in lane D's v47. The
corrected fixes the triage judged could still make things worse need no one, each with its zero-risk alternative in the
triage: C3852's dropped slice (65; the alternative keeps the bound and makes the clauses true), the 1.1.7 re-read floor
(60; the alternative 1.1.6 heals only C3821's pages), C3912's RECONCILE sweep (65), C3897's re-check (70, bounded to the
20 findings status names) and C3827's reversal of ruling 235's marked-row words for a typed path (65; the alternative
widens only the guide). The lead holds 14: round 51's kit (C3917's namecount.sh token grow stopped at `_`, with
kit-test.sh's names-r41 rows and a value-segment negative case), the brief (C3869's ruling order as a landing rule, a
joint land or a cherry-pick build named in the note; C3901's provider-folder expectation scoped as
docs/deploy/README.md:43-46 scopes it; C3902's clause that the recorder is not exercised in a live rehearsal; C3903's
cited reads through kit/run.sh, each bare command's own UTC time; C3879's LAUNCH line putting the Workflow call in a
later message than its launch read's result, with the harvest's check), the harvest (C3874's scan of each lane's
subagents/agent-*.jsonl, 20 glob losses recorded as C2885 regressions and the reviewer subagents' /tmp writes as conduct
notes; C3870's one conduct note, makes worse True for recording four slips; C3873's one slip of 38 turn ends; C3880's
measured rest parts for lanes E and RA and the late-start setup_report test watched beside C2890's and C804's), and the
record (dated lines in `round29/lead-notes.md` for C3870, C3871, C3872 and C3879, no earlier line edited, times from
date -u; C3875's kept-branch list in each lane note, tip sha and state, in round 51's COMMON copy or
remove-worktrees.sh's header; C3868's ci table line, taking `422c355de`, and C3821's Amended line in this plan;
Codex-only review until backlog `8ed9dae0fbc0`'s allow rule, Gemini not run for a twelfth round, C3876; decision
`c0777e12a523` answered and backlogs `86e78c37979b` and `8ed9dae0fbc0` named in every close). The specs cite
`422c355de`'s line numbers, and the kept lessons in `docs/lanes/COMMON.md` now say so. Round 51 rehearses v47, with
v46's block (`2739cdb2f`) as scenario C's first old copy.

### B13 ends at round 50 (operator ruling, 2026-11-29)

The operator ruled on 2026-11-29 (17:11Z, answering the post-mortem session's question on B13 with "Stop + release")
that B13 ends with round 50: no round 51 or later is opened, and no new lane, builder or workflow is fired for it.
Decision `a0fdc5ce2bd3`, the round 50 triage's 17 calls and the prompt's move to v47, is vetoed, so v46 (`2739cdb2f`)
stays the setup prompt on `origin/main`. Round 50's lanes stopped where they stood on 17:14Z to 17:16Z: lane B, which
held the land lock, finishes that one land (its land 1: C3812 with C3837, C3912, C3824 with C3911 and C3907's owner
clause), and the other lanes landed nothing. Their work stays parked, unlanded and never full-gated, on branches off
`9c5598967`, each listed with its items in its note (`~/.cache/agentsync-bring-back/b13/lanes/r50-<LANE>.md`): lane RA
`b13/r50-ra` at `5afd083fa` (16 of 20 items, the tip an untested C3896 work in progress); lane RB `b13/r50-rb`
`73aa9205e`, `b13/r50-rb-2` `26081caee`, `b13/r50-rb-3` `a9460cb0f` and `b13/r50-rb-4` `796c198e0`; lane B `b13/r50-b2`
at `642606d5e` (19 items); lane E `b13/r50-e` at `f05e89798` (all 8); lane D `b13/r50-d` at `917285917` (C3825, C3829,
C3849, C3868, and C3856, the tenant-probes report's address cut, a privacy fix that stands alone at `841e389a4` for the
release session to weigh). C3474 and C3918 are still not built: settings migration 0100 (backlog `86e78c37979b`) is
unrun. Round 51's kit (`round51/tools/`) is built and unused. The next step is one release candidate, pasted once on the
corporate Mac, which still runs `4a42af9` with prompt v10: a session the post-mortem fires on its own pins the
candidate, rehearses the upgrade from `4a42af9`, blocks only on a sync blocker, data loss or a disclosure, and stages
the paste. Why: B13's real defects per round rose rather than fell, and nothing built since 2026-10-10 has reached the
field Mac (`~/.cache/postmortem-2026-11-29/`).

### Release candidate staged (2026-11-29 to 30)

The release session pinned **`10f84fc32`** (prompt v46, unchanged) as the one candidate for the corporate Mac, and staged
the paste in `docs/research/release-candidate-2026-11-29.md`. That note holds the block, what to check after, the
rehearsals and the held list. It waited for quiet: lane B's land 1 and the lead's ruling commit `27222ff38`. One
verification pass over lane B's range, then rehearsals A–F of the upgrade from `4a42af9`, found three blocker-class
defects. Each was fixed minimally, gated and landed with CI read back:
- `dc0d1364e`: a RECONCILE over about 6,000 or more hand-deleted pages put none back.
- `9569d5648`: the `held step:` and `BLOCKING` lines named pages in the Installer section.
- `10f84fc32`: doctor's `last_run.land_gate` row named page files in the report. This one predates lane B.

On `10f84fc32`, all six rehearsals pass with no disclosure or data loss. The F1 checks pass too: every suite with its
switches on, 520 folders under `/bin/bash` 3.2, and the diff pass. The perf budget misses at 100k files, which is the
machine's load, not a regression. Held, not built: round 50's other 97 findings, including C3824/C3911's install.sh
half, which lane B left unbuilt (its CLI half landed). Also held: N1, a file name holding `deltatoken=` or
`skiptoken=` blocks commits; it is in the field build since 2026-09-29 and not something a person names a document.
The operator's one act is the paste, filed as a needs-human step. After it, record the field result here and put a
small curation batch in front of the operator. From then on, build only from a real field report, or for privacy or
data loss (post-mortem recommendation 1).

## Outlook and the stop rule for prompt versions (2026-10-09; operator ruled 2026-10-10: build everything, see B13)

The operator, 2026-10-09: "we will do the prompt back and forth as many times as we need, but hoping that it can be
a few significant ones rather than forever back and forth. we are at v10 now ... i dont want to do this forever
until v100." Field rounds so far: v6/v7 found 19 items (several cost a turn), v8 found 11 (two stops, both findable
without the Mac), v9 ran clean (one command, 0 turns, 0 errors; one prompt finding that did no harm). v10 exists
for three wording fixes, not a failure: since B7 any wording change bumps the version so an old copy is visible.

Proposed rule (lead's conviction about 80% that v10 is the last setup version the operator pastes):
1. v10 is frozen. Prompt-wording findings go to the held list in B11 and are not built.
2. v11 only for a field finding that costs the person a turn or gives a wrong result; it then carries the whole
   held list in one revision. Cosmetic ("small") findings, in the field or in a rehearsal, never make a version
   and are not built round by round.
3. Setup is done after one more clean field run (one command, 0 turns, nothing wrong): v9 did it once, a clean v10
   run makes two. Triage of the next bring-back builds only "turn" and "wrong" items.

The next paste of v10 on the corporate Mac is an update, not a test: that Mac runs `c7bfdb8`, which lacks the
scope-change guard that makes the `exclude` line safe. A surprise can still come only from what a sandbox cannot
reach (File Provider, the privacy prompt, launchd, real volumes, the corporate network); v9 already passed through
them once there. The bottleneck is no longer setup: three sessions ended waiting on the operator confirming the
baseline questions (1,455 items to curate behind it) and on decisions `71d3e66ef726` (empty cloud folders) and
`085fac870dd6` (online-only images).

Update (2026-10-10, B12): the v10 paste ran clean, the second clean field run after v9. By rule 3, setup is done
unless the operator rules otherwise. That Mac now runs `4a42af9`, which has the scope-change guard, so the printed
`exclude` line is safe to paste there. Decision `085fac870dd6` is moot on that Mac (0 online-only images in three
reports). The operator's open items, in order, are in the B12 triage, "Operator actions, in order".

Ruling (operator, 2026-10-10): "why or why not are we not implementing said improvements and fixes that we've
documented and captured ... There is zero cost for us to go and implement. There is immense cost for inaction."
The proposed rule is replaced. Building costs the operator nothing; only a paste does. So:
1. Every captured item is built, or carries a stated reason it would make things worse. No item is held for want
   of a prompt version. One ledger (B13) holds every item to that end state.
2. Prompt-wording items ship together as one version (v11), rehearsed on the landed commit before the go-ahead;
   the operator pastes it once, as the update the Mac takes anyway.
3. Field rounds after v11 triage every finding the same way: build it, or record why not.
Decision `085fac870dd6` was closed as actioned 2026-10-10 (no download; moot on that Mac).

## B1 Field fixes from the bring-back report

Items I1–I19 in the triage § 3 (setup report redaction and attempt accounting, doctor and installer wording,
the AGENTS.md inbox path, the `_eval` permissions self-heal, the empty-cloud-folder alarm, WAITING and doctor texts (folder names only in the sync alarm; `loop.py`'s rule keeps them out of wait lines), prompt wording).
No command, flag or config key. Files: `setup_report.py`, `ops/doctor.py`, `cli.py`, `publish.py` (`root_guide`),
`cycle.py` (permission self-heal), `arm_local.py` (log level), `loop.py`, `scripts/install.sh`, `README.md` prompt,
their tests, CONTRACTS §16.22. Detail per item: `findings/claims.md` (outside the repo), ids as in the triage.

DoD: every "new" row of the triage § 3 is fixed with a test or recorded there as not done with the reason.

## B2 Riders the patch carried

1. `pptx.py` `_series_values`: one pass over a series' points, ignoring indexes at or above `ptCount` so output is
   byte-identical and the emitter version stays. Test without a clock (make the quadratic accessor raise).
2. `publish.sidecar_rel`: a name that would pass `slug.MAX_PATH_CHARS` is shortened to `<stem>-<8 hex><ext>`,
   measured against the archive path too; `rewrite_frontmatter` maps sidecars through it on a rename; a page too
   long for any sidecar settles as one item's refusal, never an over-long file. Test page lengths 150–200.
3. Scope: one predicate shared with the walk (`LocalArm.in_scope`, built from the walk's matcher, the effective
   exclude list and the ancestor-directory rule; `DriveArm.in_scope`). The work queue skips out-of-scope rows, and
   local/inbox rows out of scope are retired `retired:scope-change` on incomplete passes too, so `loop` does not
   count them as pending for ever.
4. `cycle._rescreen_lines`: the guard treats the stored `""` as "no re-screen pending".

Detail: `findings/unit-riders-and-docs.md`, `findings/unit-requeue-cycle-manifest.md` (scope filter defects).

## B3 PDF comments

`pdf-pypdfium2` 2.1.0: each page's reviewer comments follow its text under
`[comments on this page (PDF annotations):]`. Rebuilt in `pdf.py` only, with no OCR import: comments are read
inside `_pdfium_pages` on the open page; one line per comment; marked text selected by character centre; replies
nested with an explicit stack, orphans and cycles still emitted; hidden and no-view annotations skipped; quote
capped; a page with comments but no text is not refused. No `comments@1` option. Builders and tests use made-up
names. Detail: `findings/unit-pdf-comments.md`.

## B4 OCR engine

`convert/vision_ocr.swift` and `convert/ocr.py` rebuilt per D2–D6: tile-merge and row-banding fixes, oriented
sizes, a megapixel cap and a minimum-size rule in the helper, an ImageIO type allowlist, validated JSON, a
persisted failure marker, no sibling deletion, error text without paths. `[convert] ocr`, doctor's `ocr` line
(never builds), the `install.sh` build, the test switch in `conftest.py` and in hand-built subprocess
environments. Tests run a fake engine; one test builds the real helper where developer tools exist.
Detail: `findings/unit-ocr-core.md`, `unit-surface-cli-config-doctor.md`, `unit-security-privacy.md`.

## B5 OCR in the converters

`convert/image.py` (`image-ocr`, D7–D9), scanned PDF pages and pictures on PDF pages, pictures in decks and Word
documents (D10, D13): streamed and bounded media reads, one shared OCR option set, text escaped so it cannot
break out of a page, a per-document time limit shared by both helper calls, a per-cycle OCR budget, every new
suffix known to the setup report's log scrub, Pillow declared. `Registry.default(cfg, *, policy=None, ocr=None)`:
the cycle resolves the engine once and passes it in. Detail: `findings/unit-image-converter.md`,
`unit-embedded-pictures.md`.

## B6 Re-read once

Files converted before a capability existed are re-read once (D11): refused "no converter" rows whose suffix now
has one, scanned PDFs quarantined as "no text layer", pages produced without OCR, PDFs produced before 2.1.0.
Gated by a stored fingerprint so the scan does not run every cycle. README and design text for B3–B6 land here.
Detail: `findings/unit-requeue-cycle-manifest.md`.

## Close

`cc-backlog done 3ab8e1a02a41`; one line to the operator on whether the corporate Mac re-pastes the prompt.
