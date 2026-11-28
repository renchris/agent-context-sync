#!/bin/bash
# agentsync installer: install agentsync with no admin rights, safe to re-run.
#
# Usage: scripts/install.sh [--source-local <DIR>]... [--confirm-install-agent
#                           [--launcher <PATH>]] [--timeout <DURATION>]
#                           [--cwd <DIR>] [--debug] [--non-interactive]
#        scripts/install.sh --no-folder [--timeout <DURATION>] [--cwd <DIR>]
#                           [--debug] [--non-interactive]
#        scripts/install.sh --list-folders [-a | -n <NUMBER>] [--json]
#        scripts/install.sh --report-only
#        scripts/install.sh --version [--json]
#        scripts/install.sh --log-start <AGENT>
#        scripts/install.sh --log <STEP> <KIND> <WHAT> <FIX>
#        scripts/install.sh [--help] [help]
#
# Options:
#   -a, --all                 with --list-folders: list every folder
#   --confirm-install-agent   also set up background sync, the operator's choice
#                             (a coding agent running the setup prompt never
#                             passes it): build the signed launcher, sync once,
#                             install and start the two LaunchAgents
#   --cwd <DIR>               change to <DIR> before any relative path is read
#   --debug                   also print the run's settings on stderr, each
#                             line starting "debug: "
#   -h, --help                print this help and exit 0; the word help does
#                             the same
#   --json                    with --list-folders or --version: print JSON
#                             instead of text
#   --launcher <PATH>         with --confirm-install-agent: use this prebuilt,
#                             signed AgentSyncLauncher.app, not a new build
#   -n, --limit <NUMBER>      with --list-folders: list at most <NUMBER>
#                             folders (default: 200)
#   --list-folders            list the folders this Mac syncs, as candidates
#                             for --source-local; installs nothing
#   --log <STEP> <KIND> <WHAT> <FIX>
#                             append one event to the friction log
#   --log-start <AGENT>       start an attempt in the friction log
#   --no-folder               the person chose no folder: set agentsync up
#                             with none and exit 0; not with --source-local
#   --non-interactive         accepted and ignored: the installer never asks
#   --report-only             only write the setup report, then exit
#   --source-local <DIR>      sync <DIR> as a local source; repeatable
#   --timeout <DURATION>      one limit for the first sync and both waits:
#                             30s, 5m or a number of seconds
#                             (default: 3600 s, 180 s and 120 s)
#   --version                 print this checkout's commit, then the setup
#                             prompt version it reads
#
# Examples:
#   scripts/install.sh --list-folders
#   scripts/install.sh --source-local <DIR>
#   AGENTSYNC_INSTALL_DRY_RUN=1 scripts/install.sh --source-local <DIR>
#
# Notes:
#   AGENTSYNC_INSTALL_DRY_RUN=1 prints every step that would change something
#   and changes nothing. AGENTSYNC_REBUILD_LAUNCHER=1 rebuilds the launcher
#   even when it is up to date (a developer variable). Without --timeout,
#   AGENTSYNC_WAIT_SECONDS (default: 180) and AGENTSYNC_REINSTALL_WAIT_SECONDS
#   (default: 120) set the two waits. AGENTSYNC_SETUP_LOG and
#   AGENTSYNC_FRICTION_LOG move the setup log and the friction log.
#   An option's value may follow =, as --source-local=<DIR>: a folder named
#   like an option needs that form or ./ before its name. -- ends the options.
#   --log-start takes 'prompt vN, TOOL': N is the version in the first line of
#   the prompt, TOOL the coding agent's tool and model id. --log takes four
#   arguments, each in single quotes; <KIND> is question, click, approval,
#   deviation, error or prompt. Each of the two is the first argument and
#   takes no other option.
#   Exit status: 0 every step ran; 1 a step failed; 2 a usage error, or a new
#   config with no folder to sync; 3 the wait for the first background run
#   ran out; 129, 130 or 143 stopped by a signal. --list-folders: 0 listed,
#   3 nothing to list, 4 this terminal was denied access. --log-start and
#   --log: 0 logged, 1 not written, 2 a usage error.
#
# Terms (all of them, and the agentsync nouns: docs/design/glossary.md):
#   folder          a folder on this Mac, as --source-local names it and
#                   --list-folders lists it
#   source          one entry of the config that agentsync reads from; a
#                   folder becomes a local source when it is added, and the
#                   mail, Teams and Graph drive kinds are sources that are
#                   no folder
#   LaunchAgent     one of the two macOS background jobs that agentsync
#                   install-agent installs and starts
#   background sync the runs those LaunchAgents start, the operator's choice
#   coding agent    the tool that runs the setup prompt for the person
#   agent step      the step, logged step=agent, that installs the
#                   LaunchAgents: agent there is the LaunchAgent, and "not a
#                   step for the agent" means the coding agent
#
# The config is $AGENTSYNC_CONFIG, else ~/agent-context/sources.toml.
# The full notes (each option in detail, the steps, the logs, every exit
# status) are this file's comment header, below this help.
# -- end of help --
# agentsync installer for a managed Mac: no admin rights, no interactive prompts, safe to re-run.
#
# Usage: scripts/install.sh [--source-local FOLDER ...] [--confirm-install-agent [--launcher PATH]]
#                           [--timeout DURATION] [--cwd DIR] [--debug] [--non-interactive]
#                           [--version] [--help] [help]
#        scripts/install.sh --no-folder [--timeout DURATION] [--cwd DIR] [--debug] [--non-interactive]
#        scripts/install.sh --report-only
#        scripts/install.sh --list-folders
#        scripts/install.sh --log-start AGENT | --log STEP KIND WHAT FIX
#
#   --source-local FOLDER   sync this folder (e.g. one inside ~/Library/CloudStorage/OneDrive-<Org>) as a live
#                           local source; repeatable, and already-configured folders are left as they are
#   --confirm-install-agent optional background sync, the operator's choice (a coding agent running the setup
#                           prompt never passes it):
#                           also build the signed launcher, sync once, install and start the two LaunchAgents
#                           (agentsync install-agent) and wait for the first background run (steps 3, 6-8)
#   --launcher PATH         with --confirm-install-agent: use this prebuilt, signed AgentSyncLauncher.app
#                           instead of building one; given twice, the last one wins
#   --timeout DURATION      one limit for the first sync (default 3600 s), the wait for the first background run
#                           (default 180 s) and step 2's wait for a running sync (default 120 s): 30s, 5m or a
#                           whole number of seconds, 1 or more; given twice, the last one wins. It beats
#                           AGENTSYNC_WAIT_SECONDS and AGENTSYNC_REINSTALL_WAIT_SECONDS, which set those two
#                           waits alone without it; the uv installer keeps its own limits
#   --cwd DIR               change to DIR before anything else is read, so a relative path (a checkout, a
#                           wheel, a --source-local folder) is read from DIR; an install run refuses a relative
#                           $AGENTSYNC_CONFIG, which a later agentsync run from another folder reads as another
#                           file, and names its absolute path to export (--report-only and --list-folders read
#                           it from DIR)
#   --debug                 also print the run's settings (the folder it runs in, what it installs, the config
#                           and the limits) on stderr, each line starting "debug: ", the home written as ~
#   --no-folder             the person answered the folder question with none: step 2's work with no folder (the
#                           config, the inbox and the status), logged as args=--no-folder on install.log's start
#                           line, exit 0, and a NEXT that names their choice and never says "no folder is synced
#                           yet" or "no folder to sync yet"; a failed step or status still ends on its own NEXT,
#                           exit 1; a usage error beside --source-local or --confirm-install-agent (B13 round 44
#                           ruling 178, C2658; round 45 ruling 191, C2909)
#   --non-interactive       accepted and ignored: the installer never asks a question
#   --source-local=FOLDER, --launcher=PATH, --timeout=DURATION, --cwd=DIR
#                           the same options; a folder named like an option needs this form or ./ before its name
#   A NEXT: line's re-run leaves out --timeout, --cwd, --debug and --non-interactive; after --cwd it names a
#   relative checkout, wheel, launcher or folder as the absolute path read from DIR. --log-start, --log and
#   --list-folders take none of the four (R061's carve-out: those three take no other option).
#   --                      ends the options: the next word is not read as one
#   --report-only          only write the setup report (step 9), then exit; installs and logs nothing, except
#                           that it closes the friction log's current attempt ("<time> | end | finished") when
#                           that attempt has no end line yet, and that it leaves the setup folder's contents
#                           owner-only, as every run does (see "Setup log"). When --log-start stopped that
#                           attempt (a copy of the prompt that is not this installer's), its NEXT: says not
#                           to bring this report back and what to do instead (the fix that stop logged), and
#                           the run writes no bring-back.md and prints no "bring back:" or issue link line
#   --version               print the commit of this checkout ("source commit: <sha> dirty <fingerprint>" when it
#                           has local changes; see the setup log), then "setup-prompt-compat N" as the last line
#                           (the line step 1 of the setup prompt checks: R086's named exception, as README step 1
#                           reads that line last); with --json, instead one JSON line with version (the commit, or
#                           null), sourceCommit (as shown above, or null) and setupPromptCompat; with -h or --help,
#                           in either order, the help
#   --list-folders          only list the folders this Mac syncs, as candidates for --source-local: every
#                           folder 1 or 2 levels inside each ~/Library/CloudStorage/<provider> (names only: no
#                           file is opened; no dot folders), sorted, one full path per line, at most 200 then
#                           "(N more)", except that every folder 1 level inside (each top folder and SharePoint
#                           library) is listed, past 200 too, so "(N more)" leaves out only subfolders; installs
#                           nothing and writes no report; it does create the setup folder if missing, append
#                           its start, list-folders and end lines to the setup log, copy its output to
#                           install.out, and leave the setup folder's contents owner-only, as every
#                           run does (see "Setup log"); under AGENTSYNC_INSTALL_DRY_RUN=1 it writes none of
#                           these. Exit 0 listed; 3 none (OneDrive not signed in, or nothing synced yet),
#                           or a folder this Mac already syncs under ~/Library/CloudStorage is not on disk and
#                           its app is signed out (its provider folder gone with no other folder of that app,
#                           or there and empty), even when other folders were listed; 4 this terminal app was
#                           denied access (macOS "Operation not permitted"), or macOS is still asking; its
#                           NEXT: line says which and names the click. On a Mac whose
#                           config already syncs folders (see "Folders already synced" below) the list starts
#                           with "already synced on this Mac: 1 folder ..." (or N folders) and each has
#                           "[synced] " before its path (one the list does not reach is printed first, as
#                           the config names it); a listed folder inside one of them has "[inside a
#                           synced folder] " there, and one that holds one "[contains a synced folder] "; its
#                           NEXT: names the command that keeps them. A folder the config holds paused or
#                           retired has "[paused] " or "[retired] " before its path (one the list does not
#                           reach printed after the unlisted [synced] ones), is counted as synced nowhere, and
#                           the NEXT says --source-local leaves it so, setting it live being the person's edit
#                           of sources.toml; on a Mac that syncs no folder too. A list that exits 4 has that line and
#                           the marks too, for what it could list, and still ends on the click. With nothing
#                           to list, such a Mac gets that line, its synced folders and exit 0, not 3, as
#                           long as no synced folder's app is signed out: then the list still prints the
#                           [synced] lines but exits 3, and its NEXT: asks for that app's sign-in, listed or
#                           not. A synced folder gone while its app is signed in (renamed, moved or deleted
#                           there, or not synced on this Mac), or in a SharePoint library not synced on this Mac beside its
#                           organization's OneDrive folder, keeps exit 0, and the NEXT: names it: step 2's
#                           status names its fix. A folder whose name holds a control character, a bidi
#                           control or a zero-width character is shown escaped (\n, \t, \r, else \ooo per byte) after
#                           "[name holds a hidden or control character: rename it to sync it] " ("[name holds
#                           a hidden or control character] " before a synced one), and a folder whose name
#                           reads as such a row's after "[name reads as another folder there: rename one of
#                           them to sync it] "; --source-local refuses each such row, and a folder it cannot
#                           show apart from another, until the folder is renamed
#   -a, --all               with --list-folders: list every folder, with no "(N more)" line (the time limits
#                           and the depth of 2 still hold)
#   -n, --limit NUMBER      with --list-folders: list at most NUMBER folders (1 or more; with no --limit, 200
#                           and every top folder, above), those 1 level inside first, then "(N more)"; when some
#                           are not listed, its NEXT: ends with the --all command
#   --json                  with --list-folders (and --version, above): stdout is one JSON document in place of
#                           the list, every folder unless --limit is given: {"folders":[{"path","state"[,"mark"]}],
#                           "total","pagination","next"}, state listed, synced, inside_synced, contains_synced,
#                           paused or retired, and mark, only on a marked row, its first mark (escaped, kept or
#                           twin); on exit 3 or 4 stdout is empty and stderr is one JSON line,
#                           {"status":"action_required","reason","message","next","data":{"folders"}},
#                           reason denied, tcc_pending, not_signed_in or
#                           no_folders, and any other error is one JSON line there too. install.out and the setup
#                           log are as they are without it. With an install run, --report-only or --help it is a
#                           usage error
#   --log-start AGENT       the setup prompt's friction log (see "Friction log" below): start an attempt;
#                           AGENT starts with the pasted prompt's version, and a copy of the prompt that is
#                           not this installer's is told to stop
#   --log STEP KIND WHAT FIX
#                           append one event to it; KIND is question, click, approval, deviation, error or prompt
#
# Terms (all of them, and the agentsync nouns: docs/design/glossary.md):
#   folder          a folder on this Mac, as --source-local names it and --list-folders lists it
#   source          one entry of the config that agentsync reads from; a folder becomes a local source when it is
#                   added, and the mail, Teams and Graph drive kinds are sources that are no folder
#   LaunchAgent     one of the two macOS background jobs that agentsync install-agent installs and starts
#   background sync the runs those LaunchAgents start, the operator's choice
#   coding agent    the tool that runs the setup prompt for the person
#   agent step      the step, logged step=agent, that installs the LaunchAgents: agent there is the LaunchAgent, and
#                   "not a step for the agent" means the coding agent
#
# The config is $AGENTSYNC_CONFIG, else ~/agent-context/sources.toml. As agentsync reads it, the six ASCII
# blanks around the value (space, tab, LF, CR, VT, FF: paths.CONFIG_BLANKS, in any locale) are trimmed (a blank
# value is the default) and a leading ~ or ~/ is the home.
#
# Folders already synced: a re-run on a Mac that is set up asks for no folder. The person chose them once, and
# they are in the config: the folder of each live local source (the inbox is agentsync's own folder and is
# not one of them). The installed agentsync reads them, with its own rule for a folder reached through a
# link (config.canonical_source_root), so --list-folders marks exactly the folders a sync reads: each of
# them, and every listed folder inside one (a sync reads the whole tree under a source; an exclude list is
# not read here). A listed folder that holds one has a mark of its own: adding it would read that tree twice.
# So an unmarked folder is one no sync reads, in whole or in part. A synced folder the list does not reach
# is printed first, so each one is named, also when nothing else is listed (OneDrive signed out) or a
# provider waits for a click. Without a
# config, or with one that holds no such source, --list-folders prints what it always did. A config the
# installed agentsync cannot read (or no installed agentsync) is a warning, and no folder is marked; the folder
# question NEXT, or either sign-in one, then adds that the config is there and that a run with no --source-local keeps whatever it
# syncs, with no count, and, when the reader ran out of time, that a re-run of the list can mark them (B13
# round 8 J17). A run with no --source-local over such a config keeps every source, updates agentsync, and runs status and a sync
# (steps 4 to 6); --source-local adds to them. Step 4 says which it was, in counts: one line, "folders: kept
# the N already synced (none added)", "folders: M added to the N already synced" or "folders: M added (none
# was synced before)", and its log line carries kept=N added=M (then inbox=not-added when the inbox could not be
# added, or inbox=not-read when this account could not read it).
#
# Friction log: --log-start and --log only append to $AGENTSYNC_FRICTION_LOG (default
# ~/agent-context/setup/friction.md; the directory is made 0700 and the file 0600, under umask 077, and
# whatever else is in that default directory is made owner-only: see "Setup log"), which
# `agentsync setup-report` reads. Each must be the first argument and takes no other option; they need no uv
# and no agentsync, write no install.log line, no install.out and no report, and print one confirmation line.
#   --log-start AGENT  AGENT is 'prompt vN, TOOL': N is the version in the first line of the prompt the
#                      agent was given, TOOL its tool and model id. Appends "Attempt: <UTC>", "Prompt: vN"
#                      and "Agent: TOOL" lines. The version leads the value; its letters may be capitals,
#                      and a space, colon, semicolon or dash may stand where the comma does ("Prompt v8:
#                      TOOL" is read as the prompt writes it). When N is not this installer's
#                      SETUP_PROMPT_COMPAT the pasted copy is not the README's: it also appends a "step 1
#                      | error" line and the attempt's "end | finished" line, prints what to do (stop; the
#                      person copies the prompt again from README.md on the main branch, or, for a copy
#                      newer than this checkout that does not follow that branch, points the checkout at
#                      it: git, read-only, tells the two apart) and exits 2, so
#                      step 1's command stops before --list-folders. An AGENT that does not start with a
#                      version is a copy from before v8 and is logged as "Prompt: v7 or older". The
#                      message names no value that passes; its last sentence is for a current copy whose
#                      agent changed the value (run step 1's command again as the prompt writes it)
#   --log STEP KIND WHAT FIX
#                      appends "<UTC> | step STEP | KIND | WHAT | FIX" ("step 2" as STEP is read as 2; a STEP
#                      that is not a number, or "-", leaves the step column out and moves a non-number into
#                      WHAT). A KIND outside the six, or a count other than four, exits 2 and still appends
#                      an "error" line that names it and keeps what was given
# --report-only closes the attempt: it appends "<UTC> | end | finished" before writing the report, only when the
# last "Attempt:" has no such line (so running it twice adds one, and none after an attempt --log-start
# stopped and closed), and prints one confirmation line.
# Arguments are written as given (printf '%s'): nothing in them is expanded or run, so a backtick, $( ) or a
# typographic ’ is logged as text; a line break inside one becomes a space (one event per line).
#
# Steps, each skipped when already done:
#   1. uv in ~/.local/bin (the official installer, without touching shell profiles) unless one is on PATH; its
#      download gives up after 2 minutes an attempt and 5 minutes in all, and the installer after 15 minutes
#   2. uv tool install agentsync from the checkout holding this script (a uv-managed Python 3.11; the system
#      trust store for TLS; UV_TOOL_BIN_DIR pinned to ~/.local/bin, so the binary sits where the guides say;
#      the dependencies at the versions of the checkout's uv.lock when uv can export it); skipped when the last
#      install came from this same clean checkout commit and the tool environment's bundled pandoc is the file
#      pypandoc_binary installed (doctor's fix for that pandoc is this re-run). With --force, uv rebuilds the
#      tool environment the background sync runs from: the package, its interpreter and the bundled pandoc
#      are missing for a moment, and a cycle already running meets a new build. So the reinstall holds that
#      sync's single-writer lock: <state_dir>/agentsync.lock of the config, read by the tool being replaced,
#      held with /usr/bin/lockf, which writes nothing in it.
#      It holds the lock of this run's config and of the config each LaunchAgent's plist names after --config
#      (they can differ).
#      It waits for a running sync, at most $AGENTSYNC_REINSTALL_WAIT_SECONDS (default 120 s, for all its locks
#      together; 0 never waits), with "agentsync: reinstalling after the other sync ends, still running, <N>s" lines
#      naming who started the sync when its holder sidecar (agentsync.lock.json, B13 round 10 L73 on) says so for
#      the lock body's own pid, else "the background job, or a sync started another way" (B13 round 11 M43, M60).
#      A background sync that starts meanwhile and reaches its lock is skipped (exit 75); a launchd tick that
#      starts while the environment is being recreated ends in the launcher's SPAWN_FAILED (exit 71) or an
#      import error instead, and uv itself may fail on the half-removed environment, so a failed locked
#      install whose interpreter is gone runs once more. launchd starts the next sync at its interval. A sync
#      still running after the wait, or a lock lockf cannot take, leaves the reinstall as it was: not waited
#      for. A run killed with SIGKILL during the wait leaves lockf to run the reinstall once the lock frees,
#      still under the lock. A SIGTERM to install.sh's own pid alone during the wait does the same: bash runs
#      the trap only when the foreground command ends, so the reinstall still runs under the lock once it
#      frees, and only then does the run stop (rc 143, with its report and NEXT:). That report can meet a
#      re-run's rebuild (setup-report exit 127, a shell-fallback report); the re-run rewrites it. A signal to
#      the whole process group ends the wait at once (B13 round 35 C926).
#      install.log's step=agentsync line notes what the script saw:
#      waited-for-another-sync (a recorded holder, whoever started it: B13 round 45 C2829; an older run wrote
#      waited-for-a-background-sync), wait-ran-out-after-<N>s or lock-not-taken-rc<N> (a sync that starts
#      after the probe is waited for too, with no note); a lock with an empty body, which no sync need hold,
#      notes waited-for-an-unrecorded-holder or lock-wait-ran-out-after-<N>s instead (B13 round 20 X43); a
#      SIGTERM acted on after the reinstall ended 0 notes stopped-after-install, the step done (B13 round 36 C1119)
#   3. with --confirm-install-agent only: the signed launcher at ~/Applications/AgentSyncLauncher.app, built
#      with launcher/build.sh when developer tools exist (SIGN_IDENTITY passes through for a Developer ID
#      build), or copied from --launcher PATH; else a valid installed one is kept. An up-to-date one is never
#      rebuilt, because an ad-hoc rebuild is a new TCC identity and macOS would ask again (the developer
#      variable AGENTSYNC_REBUILD_LAUNCHER=1 rebuilds it anyway)
#      Then, with or without that option, a step of its own, logged `helpers` (done when the modules ran,
#      note not-built-<names> such as not-built-speech or not-built-ocr+speech when a build exited non-zero;
#      skipped, note no-devtools, without developer tools; skipped, note config-unreadable, when the config
#      cannot be read: the media and speech lines then say so, unrun). When developer tools exist: the
#      on-device OCR helper (python -I -m agentsync.convert.ocr with the tool's interpreter; nothing else ever
#      compiles it).
#      It prints one "OCR helper: ..." line; [convert] ocr = false builds nothing, and a helper that does not
#      build is that line and one warning on stderr naming every helper that did not build, never a failed
#      run. Without developer tools nothing is tried, and the line says so.
#      The media helper that reads recordings follows the same way (python -I -m agentsync.convert.media, one
#      "media helper: ..." line; [convert] recordings = false builds nothing), then the speech helper (python
#      -I -m agentsync.convert.speech, one "speech: ..." line; it fetches FluidAudio from github.com (or the
#      SwiftPM mirror the Mac uses) and the 87 MB library FluidAudio links from
#      release-assets.githubusercontent.com, and may take up to 20 minutes, behind a proxy up to 20 more for
#      that library's fetch first; the model folders are placed by hand, see the README)
#   4. agentsync add-source for each --source-local folder, else agentsync init with no option: each creates
#      whatever is missing (sources.toml, the docs repo and its scaffold, the inbox, the state dir) and is
#      idempotent; opening the manifest migrates it (an upgrade may bring a newer schema). Each also makes
#      agentsync's own paths owner-only, as every sync does (what a coding agent wrote into the docs repo
#      under its own umask, the cache, the logs), so step 5 does not stop on a docs_repo.permissions [FAIL]
#      that step 6's sync would have cleared (field 2026-10-07: that run ended on a chmod no agent may run).
#      With several folders the two lines every add-source call ends on are printed once: "docs repo ..."
#      from the first call, printed beside "sources: ..." from the last, with the inbox line ("added inbox
#      source ...") the first call prints. After the folders line, when there is one, the step prints `docs
#      repo: <path>` and then `inbox: <path>`, the config's own docs repo and its inbox folder in list_name's
#      spelling; the setup prompt's step 2 reads these two lines. Only when no live inbox source sits on that
#      folder, an `inbox state: <words>` line follows, the words agentsync status prints (B13 round 43 C2410);
#      a state read that raised, timed out or printed none reads `inbox state: not checked (<why>)`, so the
#      line is absent only for a read live state (B13 round 45 ruling 194, C2948).
#      A step 2 that agentsync refuses (config_failed) prints the same lines with no folders line, after
#      agentsync's error and before the step's own failure line, since init and add-source make the inbox
#      before they refuse (B13 round 43 ruling 170, C2463; round 44 C2643). None of them is printed in a dry run or when the installed agentsync cannot load the config within 10 s
#      (config_folder_lines). These colon-form lines are apart from add-source's own `docs repo <path> (...)`
#      line (B13 round 43 C2439)
#   5. status: first the pandoc that status checks ([convert] pandoc_path, else the operator's native
#      arm64 copy when there is one, else the one bundled with the tool: the one the converters run) is
#      started once, as "pandoc --version", outside that check's 60 s. The bundled one is an Intel
#      program: on Apple silicon macOS prepares each new copy at its first start (10 to 67 s measured, under
#      1 s after), and step 2 writes a new copy at every update, so the check ran out of time there and the
#      run exited 1 (rehearsal 2026-10-07). A slow start prints "pandoc: still running, <N>s (...)" lines,
#      then "pandoc: started after <N>s"; a quick one prints nothing; one with no answer in 300 s is stopped
#      and left to status. Then agentsync status (its TCC probe may raise the one-time "wants to access
#      files managed by" prompt). Any [FAIL] line stops steps 6-8 and the run exits 1, except the launcher's
#      own TCC_PENDING (a "tcc.<source>" line, with --confirm-install-agent or LaunchAgents an earlier run
#      installed), which the wait (step 8) asks the Allow for when this run installs them. A listing macOS holds for an Allow click in this terminal is a
#      source.<id>.listable [FAIL]: it stops them. Every [FAIL] line names its fix; for a check that ran out
#      of time the fix is this same command again, then what to do if the same line comes back. When every
#      [FAIL] that stops them is the person's (a folder or file to put back or sync, a [[source]] path or
#      sentinel, a [[source]] block to put back, a [policy] or [governance] value, a docs-repo remote to
#      remove or allow, a docs-repo path that is not a folder or cannot be created, a state file that is
#      damaged, missing after earlier syncs, another account's or not
#      a file, a hold the hold list lost, a purge queue or suppression list that lost a purge the audit trail
#      or purge-record.json records, a state folder that is not a folder, or a state file or folder that an ACL, a privacy setting,
#      a folder above it or a read-only volume refuses, a sign-in, a [convert] pandoc_path, Rosetta to install
#      or a native pandoc copy), the NEXT says so and sends the agent on to the report (B13 round 13 O11, O30;
#      round 16 T5, T9; round 17 lane E; round 18 V53; round 22 Z65; round 23 ruling 6; round 24 ruling 7;
#      round 29 ruling 27; round 30 ruling 40; round 48 ruling 226)
#   6. first-sync, whenever the config has a folder to sync (a [[source]] other than the inbox) and step 5 has
#      no [FAIL] that stops it: agentsync sync --once --materialise-budget 0 (a non-zero exit fails the run;
#      75, a cycle already running, skips): no downloads, so the files already on this Mac are converted now,
#      no online-only file is downloaded here and this step's time does not grow with the folders' size; each
#      later sync downloads and converts the online-only files it deferred, within its per-run budget. Its
#      output is shown as its "converted N, deferred M online-only[, read again R | , first read R]" line(s), each prefixed
#      "first sync: " (and logged as the step's note converted-N-deferred-M, with -reread-R when R > 0, then
#      -first-F when F of the R were first reads, and
#      -waited-for-the-lock when another sync held the config's lock as it started, or
#      -waited-for-an-unrecorded-holder when the lock it waited on held an empty body), else as all it printed. The option is passed unconditionally: sync --help hides it, and the agentsync
#      installed here always has it. When another sync holds the config's lock as it starts, a line before
#      the sync says it waits for that one to end, at most 10 minutes; one still running then skips it (75)
#   With --confirm-install-agent and a first sync that ran:
#   7. agent: agentsync install-agent
#   8. wait: launchctl kickstart gui/<uid>/com.agentsync.poll, then launchctl print every 3 s for up to
#      $AGENTSYNC_WAIT_SECONDS (default 180 s, 3 minutes) until the first background run is past the macOS
#      access check or has exited 0 (the runs count before and after, never a fixed sleep). Past the check:
#      the job is running and its launcher (the job's pid) has logged, since step 7 began, a CANARY_OK line
#      for every --canary path in the job's arguments and no TCC_PENDING or TCC_DENIED line; it then prints
#      "background sync: running (...)" and leaves that run converting in the background. A job without
#      canaries waits for an exit 0. While macOS waits for Allow (TCC_PENDING in the launcher log, or exit
#      79) it prints one "ACTION:" line and starts the job again after each attempt.
#   Step 2's reinstall under a background sync's lock, the helper builds (step 3: "helpers: building the
#   <OCR|media|speech> helper, still running, <N>s"), step 4 ("config: reading and updating <config>, still
#   running, <N>s"), steps 5, 6 and 8 and the closing status (see NEXT below)
#   print a progress line at least every 15 s, so a coding tool that stops a command which has printed nothing
#   for a while does not stop this one. Step 5's two waits keep one clock for that: a start of pandoc too
#   quick to print a line is counted in the first interval of status, which follows it (the one part with no
#   line of its own is reading the config for the pandoc path, 0.1 s as a rule and stopped at 20 s). A whole
#   run with --confirm-install-agent takes the first sync's time plus at most the 3-minute wait: give it a
#   10-minute command timeout (30 minutes while the speech helper is not built: its build alone can take up to
#   20 minutes, and behind a proxy its fetch of the library FluidAudio links up to 20 more before that, on a
#   clock of its own, so 50 minutes there). A re-run may spend up to 2 minutes of the first sync's time in
#   step 2, waiting for a background sync the first sync would otherwise wait for. The run sets its own
#   limits too, so that a child
#   that hangs cannot hold a run left in the background for ever: the first sync stops after 60 minutes (an
#   estimate, not a measure: well above its 10-minute lock wait plus the conversion) and each status after 15,
#   with "<step>: stopped at its limit of <N>s" on stderr and the step's note timeout; the first sync's and
#   step 5's then fail the run, and the closing status's keeps the exit as a signal's stop of it does. Your
#   tool's own command timeout may still end the run first. A stopped run (SIGTERM, SIGINT, SIGHUP) still logs
#   its end (rc 143, 130, 129), writes the report and prints NEXT:. A stop of the whole process group during
#   step 3 also stops the helper builds' compilers within seconds.
#   9. report, at every exit after the arguments are read (failures and usage errors too; an unknown option or a
#      path that is no agentsync checkout or wheel stops before that and writes nothing) except in a dry run
#      or a --list-folders run: agentsync setup-report --out $AGENTSYNC_SETUP_REPORT (default
#      ~/agent-context/setup-report.md); when agentsync is missing or that fails, a shell report with the
#      same headings (machine facts, install.log, this run's doctor output, friction.md; the home path,
#      login name, full name, the organisation after a CloudStorage folder's app name (OneDrive-<org>) and the
#      --source-local folder names redacted, a $'...' word as <path>); when the report ends with its issue link
#      (https://github.com/renchris/agent-context-sync/issues/new?template=...), one line "issue link (review
#      the report first): <link>" follows, the last line before NEXT: (not for the --report-only of an
#      attempt --log-start stopped, see --report-only)
# and finally one line starting "NEXT:" with the single next step and, in brackets, the report path. A run
# that ends with a folder to sync and nothing failed ends on the loop's NEXT (KISS K02): install.sh runs
# `agentsync status` once more with its NEXT line on, prints none of its output and lifts its first "NEXT:"
# line ("run ~/.local/bin/agentsync sync and follow its NEXT line" when it prints none; when a signal stopped
# that status, a line "note: the closing status was stopped by SIGKILL (signal 9) before it finished, so its
# NEXT line may be missing here: ~/.local/bin/agentsync status prints it again" comes first, the exit is kept,
# and install.log's step=report line adds closing_status=<rc>; B13 round 27 P14); with
# --confirm-install-agent the line starts "background sync: running; " (or "ok; "). A [FAIL] line in that
# status is printed and the NEXT says to fix it, or, as step 5's, whose fix it is; a listing macOS held for an Allow click in this terminal is
# the NEXT and the run exits 1. A run without a folder over an existing config ends on that status's NEXT
# too (its "no folder is synced yet" step; where that status names the missing agentsync-docs skill first,
# which no sync without a folder writes, the NEXT is "no folder is synced yet:" with the --source-local re-run,
# exit 0 kept: B13 round 43 ruling 163, C2401; after --no-folder the NEXT is the person's choice instead,
# B13 round 44 C2658, on status's own "no folder is synced yet" too, whatever folders the config holds paused or
# retired, never over a failed step or status: B13 round 45 ruling 191, C2910, C2909). Nothing
# else it prints is an instruction: agentsync is always called by its full path (~/.local/bin/agentsync), so
# nothing needs adding to PATH or to a shell profile; uv's "not on your PATH ... update-shell" hint is
# filtered out of its output; every other agentsync call is told to print no "next:" hints of its own (the
# first sync also leaves its lock-wait line to this script, which prints that line and a ticker), and with
# --confirm-install-agent step 5's launchd.* lines say the agent step below installs the LaunchAgents instead
# of naming a command. Step 9's setup-report is told this run's id: the run's NEXT: line comes after the
# report, which counts it as still to come.
#
# Setup prompt: SETUP_PROMPT_COMPAT (below) is the N of "setup prompt vN" in README.md ("Set up on a new Mac:
# one prompt"), whose step 1 requires `install.sh --version` to print exactly that number and hands it to
# --log-start. Bump both on ANY change to the prompt's text, a reworded sentence included, so that a copy
# is always known by its version: a saved copy that is no longer the README's stops at step 1 (--log-start
# above) instead of running old wording against a new installer, and the setup report says which version
# an attempt used. A prompt that starts to depend on new behaviour of this installer or of agentsync is
# such a change too. tests/test_install_oneshot.py checks that the two numbers match, and
# tests/test_deploy_pack.py holds the prompt's text to its version (a changed text with the old number
# fails there).
#
# Setup log: every real run (never a dry run or --report-only) appends to $AGENTSYNC_SETUP_LOG (default
# ~/agent-context/setup/install.log, directory 0700) one "start" line (compat, install.sh commit when the source
# is a checkout: "commit=<sha>" or, with local changes, "commit=<sha>-dirty tree=<fingerprint>", the
# fingerprint being the first 12 hex digits of the SHA-256 of `git diff HEAD` in the source, which reproduces
# it; the source, launchd=simulated under the test seam, the arguments), one line per step (UTC start, step, seconds,
# exit status, done / skipped / failed: uv, agentsync, launcher, helpers, config, status, first-sync, agent,
# wait; or list-folders alone, whose line ends with synced=N when it read the config: the folders already
# synced, 0 included, or "synced=unreadable marks=<why>" when a config is there and it could not be read (why: no-tool, timeout,
# older:<the name the installed agentsync lacks>, failed or failed:<the class of its error>); the config line ends with kept=N added=M when agentsync could count them: the folders
# synced before the step and the ones it added, then inbox=not-added when init or add-source printed `inbox: not
# added` or another kind's `inbox: <path> is source ..., not an inbox source` (alone when the counts are
# unknown; a refused or failed config step keeps it too, after note=added-then-refused and its counts, or
# after note=failed: B13 round 44 C2701)), then the report step's line, then one "end" line (exit status, total seconds, the report
# included). The report is written while a provisional end line is the log's last line, so it reads a
# finished run; that line is then replaced by the report step's line and the final end line (when another
# line followed it meanwhile, the report step's line is appended instead). `agentsync setup-report` reads it
# and redacts it. git runs read-only (GIT_OPTIONAL_LOCKS=0: not even the index's stat
# cache is rewritten). Every log write also sets the setup directory to 0700 and install.log, friction.md
# and install.out in it to 0600 (files made earlier with a looser mode included). The coding agent writes
# into that directory too, under its own umask: fix-request.md, and local-work/ with the patch of step 1's
# keep command. So as its last act every run but a dry run, --list-folders and --report-only included,
# clears group and other access on every file and folder in the default ~/agent-context/setup, and so do
# --log-start and --log (tighten_setup_tree: this user's regular files and folders only, no symlink
# followed; a directory $AGENTSYNC_SETUP_LOG names elsewhere is not walked).
#
# Output copy: the same runs also copy everything they print (stdout and stderr, as the agent saw it) to
# install.out next to install.log (0600): one "# run=<id> <UTC> install.sh <arguments>" line, then the output.
# Only its last 2000 lines are kept. `agentsync setup-report` may embed its (redacted) tail.
#
# Exit status: 0 when every step ran, 2 on a usage error (one the argument parsing stops at, such as a path that is
# no agentsync checkout or wheel, leaves no report and no "NEXT:" line, but for a relative or ~user
# AGENTSYNC_CONFIG, whose one NEXT: line says changing it is the person's: B13 round 44 C2728) and when a run
# created the config and has no folder to sync (its NEXT names --list-folders; a run over an existing config, and a --no-folder run, exit 0), 1 when a step failed (a
# status [FAIL] that stops step 6, a listing held for an Allow click, a network/proxy/TLS failure
# of uv, a failed first sync, a background run that exited 80, and --confirm-install-agent that did not
# install the LaunchAgents), 3 when the wait ran out before a background run exited 0 (exit 79 then: macOS
# still waits for Allow), 143 / 130 / 129 when stopped by a signal; --list-folders: see above. Every exit
# after argument parsing ends with one "NEXT:" line; for a background exit 80 (an earlier "Don't Allow") or
# a 79 at the timeout it names the click: turn on agentsync-launcher in System Settings > Privacy & Security
# > Files and Folders. agentsync exit codes named in messages: 0 ok, 75 lock busy, 77 sign-in required, 78
# configuration invalid, 79 TCC pending (macOS waits for Allow), 80 TCC denied, and for a background run
# 64: the launcher refused the job (its program is not the one the launcher starts). --log-start and --log:
# 0 logged, 2 a usage error (a bad KIND or argument count, or a --log-start from a copy of the prompt
# that is not this installer's: see "Friction log"), 1 the friction log could not be written; neither
# prints a NEXT: line.
#
# Dry run: AGENTSYNC_INSTALL_DRY_RUN=1 prints every step that would change something and changes nothing (no
# log, no install.out, no report, no friction-log line); its NEXT: line says to re-run without it. With
# --log-start or --log it prints one "dry run:" line instead, and exits 0.
SETUP_PROMPT_COMPAT=45 # the README prompt's "setup prompt vN": bump both on any change to its text (see the header)
set -euo pipefail

# ------------------------------------------------------------------------------------------------ friction log
# --log-start / --log (see "Friction log" in the header), handled before anything else: no uv, no
# git, no install.log, no install.out, no report. Every argument is written with printf '%s', never evaluated.
# The setup prompt's friction log (the path `agentsync setup-report` reads too).
# B13 round 48 ruling 228 (C3468): the log a variable names, as paths.env_log_path reads AGENTSYNC_SETUP_LOG and
# AGENTSYNC_FRICTION_LOG for the report and the loop: the six ASCII blanks of paths.CONFIG_BLANKS trimmed at both
# ends (never [[:space:]] nor str.strip's table), an empty value the default, `~` and `~/` the home; a ~name value
# (another account's home), which the resolver refuses, as written, and no writer appends to it (log_refused).
env_log_path() { # VALUE DEFAULT
	local b=$' \t\n\r\v\f' v="$1"
	v="${v#"${v%%[!"$b"]*}"}"
	v="${v%"${v##*[!"$b"]}"}"
	[ -n "$v" ] || v="$2"
	case "$v" in
	\~) v="$HOME" ;;
	\~/*) v="$HOME/${v#\~/}" ;;
	esac
	printf '%s' "$v"
}
log_refused() { case "$1" in \~*) return 0 ;; esac; return 1; } # PATH: a ~name value env_log_path kept as written
# B13 round 49 ruling 240 (C3635 with C3603 and C3706; C3700 with C3610 and C3667): the shell report reads only the
# logs the agentsync report reads. setup_log_read is true for a setup log it reads, never a refused ~name one (the
# writers write none, so `./~name/...` under the working folder is someone else's file) and only a regular file
# (a FIFO blocked every reader); friction_read_path prints the friction log's path on the same rule, else
# nothing. Every reader that prints a fact or decides from either log goes through them, sync-stops.log beside
# the setup log, the proxy-hosts read beside the friction log and the install.out excerpt included; redaction_pairs'
# cut-only reads stay ungated, as setup_report's C3436 keeps its own (makes worse True for gating them: a folder
# named only in such a log printed whole). A writer skips only a FIFO (`[ -p ]`), so /dev/null still takes one.
setup_log_read() { ! log_refused "$SETUP_LOG" && [ -f "$SETUP_LOG" ]; }
friction_read_path() {
	local f
	f="$(friction_file)"
	if ! log_refused "$f" && [ -f "$f" ]; then printf '%s' "$f"; fi # 0 either way: callers run under set -e
}
LOG_REFUSED_WHY="names another account's home; export it as an absolute path (not read)" # setup_report._env_log_refusal
NOT_A_REGULAR_FILE="not a regular file (not read)" # install_log.NOT_A_REGULAR_FILE
friction_file() {
	env_log_path "${AGENTSYNC_FRICTION_LOG:-}" "$HOME/agent-context/setup/friction.md"
}
FRICTION_KINDS="question, click, approval, deviation, error or prompt"
PROMPT_UNSTATED=7 # the last setup prompt whose --log-start named no version: a copy that names none is that or older
CANON_REPO="https://github.com/renchris/agent-context-sync"
PROMPT_SOURCE="README.md on the main branch of $CANON_REPO"
PROMPT_STOPPED="install.sh --log-start: the pasted setup prompt is" # how the error line of a stopped attempt starts
# The default setup folder 0700 and everything in it owner-only: DIR is touched only when it is
# ~/agent-context/setup, a real folder (not a symlink) that this user owns. The coding agent writes there
# under its own umask (fix-request.md with its file tool, local-work/ and its patch with step 1's git
# command), so those were readable by group and other inside a folder that was not (field 2026-10-07). Only
# group and other bits are cleared, on regular files and folders this user owns: no mode is widened, and a
# symlink is neither changed nor followed, so nothing outside the folder is reached. A setup log somewhere
# else ($AGENTSYNC_SETUP_LOG) is in a folder agentsync did not make: that one is not walked.
tighten_setup_tree() { # DIR
	[ "$1" = "$HOME/agent-context/setup" ] && [ -d "$1" ] && [ ! -L "$1" ] && [ -O "$1" ] || return 0
	chmod 700 "$1" 2>/dev/null || true
	/usr/bin/find "$1" -mindepth 1 \( -type f -o -type d \) -user "$EUID" -perm +077 \
		-exec chmod go-rwx {} + 2>/dev/null || true
}
# tighten_setup_tree ignores every error, so nothing else says when the owner-only promise was not kept. The end
# of a run reads the folder again and warns once, only for what is still open: a re-read, not find's exit code,
# so a file removed during the walk raises nothing. It cannot fail a run. The logging calls stay silent.
warn_setup_tree_open() { # DIR
	[ "$1" = "$HOME/agent-context/setup" ] && [ -d "$1" ] && [ ! -L "$1" ] && [ -O "$1" ] || return 0
	[ -n "$(/usr/bin/find "$1" \( -type f -o -type d \) -user "$EUID" -perm +077 -print -quit 2>/dev/null)" ] || return 0
	warn "some of $1 could not be made owner-only; group or other can still reach it"
}
# Append TEXT (whole lines) to the friction log: its directory 0700 when this creates it (or it is the default
# ~/agent-context/setup, whose contents are then made owner-only too), the file 0600; a file that does not
# end in a newline gets one first.
friction_append() {
	local f d
	f="$(friction_file)"
	! log_refused "$f" || return 1 # never a folder named ~name below the current one (C3468)
	# B13 round 49 ruling 240 (C3610, C3667): a FIFO there blocked the append forever; nothing is written and
	# the run says why and where to go, exit 1 kept (FRICTION_NOT_FILE stops the caller's second line)
	if [ -p "$f" ]; then
		printf 'error: the friction log %s is not a regular file, so nothing was written; go on to step 3\047s report\n' "$f" >&2
		FRICTION_NOT_FILE=1
		return 1
	fi
	d="${f%/*}"
	[ "$d" != "$f" ] || d="."
	umask 077
	if [ ! -d "$d" ]; then
		mkdir -p "$d" || return 1
	else
		tighten_setup_tree "$d"
	fi
	if [ -s "$f" ] && [ -n "$(tail -c 1 "$f" 2>/dev/null)" ]; then
		printf '\n' >>"$f" || return 1
	fi
	printf '%s' "$1" >>"$f" || return 1
	if [ -f "$f" ] && [ ! -L "$f" ] && [ -O "$f" ]; then chmod 600 "$f" 2>/dev/null || true; fi
}
# The proxy values in the config files git reads, one a line: the files setup_report._git_proxy_urls reads,
# the global ones and the repository config of two checkouts (checkout_git_configs, a linked worktree too):
# the one holding this script, which agentsync is installed from, and the one the prompt clones. Read as files: the logged git error names git's proxy, and step 1 may have stopped
# with no git. An empty "proxy =" (git's off switch) prints nothing. A key on its section's header line
# ("[http] proxy = ..."), which git applies, is read after the header (B13 round 21 Y64, as round 20 X8), a
# quoted subsection holding an escaped quote too (round 22 Z75: BSD sed has no \|, so a nested group, never
# an alternation, which would read no header line at all).
git_proxy_values() {
	local g
	git_config_files | while IFS= read -r g; do
		# An unreadable file is skipped: under set -e a failed sed would end the caller's whole list (the
		# LaunchAgent's proxies after it went unread).
		[ ! -f "$g" ] ||
			LC_ALL=C sed -n 's/^[[:space:]]*\(\[[[:space:]]*[A-Za-z0-9.-]\{1,\}\([[:space:]]\{1,\}"\([^"\\]*\\.\)*[^"\\]*"\)\{0,1\}[[:space:]]*\][[:space:]]*\)\{0,1\}[Pp][Rr][Oo][Xx][Yy][[:space:]]*=[[:space:]]*"\{0,1\}\([^"[:space:];#][^"[:space:];#]*\).*/\4/p' "$g" ||
			true
	done 2>/dev/null
}
# The config files git reads that the report reads too, one a line (setup_report._git_config_names).
git_config_files() {
	printf '%s\n' "$HOME/.gitconfig" "${XDG_CONFIG_HOME:-$HOME/.config}/git/config" /etc/gitconfig
	[ -z "${repo:-}" ] || checkout_git_configs "$repo"
	checkout_git_configs "$HOME/src/agent-context-sync"
}
# The bases of git's URL rewrites ([url "<base>"] with an insteadOf key), one a line, from the same files, as
# setup_report._git_rewrite_bases reads them (B13 round 7 H20): v15's git stop names a rewrite as a cause, and
# git's error then names its host. As files, with no git process; pushInsteadOf is left out.
git_rewrite_bases() {
	local g
	git_config_files | while IFS= read -r g; do
		[ ! -f "$g" ] || LC_ALL=C awk '
			function unq(h,    o, c, i) { # the base of a matched [url "<base>"] header, its escapes undone as git does
				sub(/^[^"]*"/, "", h); sub(/"[ \t]*\]$/, "", h)
				o = ""
				for (i = 1; i <= length(h); i++) { c = substr(h, i, 1); if (c == "\\") { i++; c = substr(h, i, 1) } o = o c }
				return o
			}
			/^[ \t]*\[/ {
				base = ""
				# a quoted base may hold an escaped quote or backslash, which git writes as \" and \\ (B13 round
				# 23 A82: "[^"]+" stopped at the escaped quote, the section was skipped and its host printed)
				if (match($0, /^[ \t]*\[[ \t]*[Uu][Rr][Ll][ \t]+"(\\.|[^"\\])+"[ \t]*\]/)) {
					base = unq(substr($0, RSTART, RLENGTH))
					# [url "<base>"] insteadOf = <url> on one line, which git applies (B13 round 20 X8): the rest
					# is cut after the matched header, so a base holding "]" (an IPv6 host) keeps its key
					rest = substr($0, RSTART + RLENGTH)
					if (tolower(rest) ~ /^[ \t]*insteadof[ \t]*(=|$)/) print base
				}
				next
			}
			base != "" && tolower($0) ~ /^[ \t]*insteadof[ \t]*(=|$)/ { print base }
		' "$g" || true
	done 2>/dev/null | LC_ALL=C awk '!seen[$0]++'
}
# Each URL rewrite as "<insteadOf value> TAB <base>", one a line, from the same files: a [url "<base>"] section
# can hold several insteadOf lines. fallback_install_source_line applies them as `git remote get-url` does,
# with no git process (B13 round 19 W7, W23); pushInsteadOf is left out.
git_rewrite_pairs() { # [CHECKOUT]
	# the files `git -C ~/src/agent-context-sync` reads: not the clone running this script, unless CHECKOUT names
	# it (the install source line of a home with no ~/src/agent-context-sync checkout, B13 round 47 C3208)
	local g repo="${1:-}"
	git_config_files | while IFS= read -r g; do
		[ ! -f "$g" ] || LC_ALL=C awk '
			function pair(line,    v) { # an insteadOf key: its value after an "x", so an empty one (every URL) survives read
				if (base == "" || tolower(line) !~ /^[ \t]*insteadof[ \t]*=/) return
				v = line; sub(/^[^=]*=[ \t]*/, "", v); sub(/[ \t]+[#;].*$/, "", v); sub(/[ \t\r]*$/, "", v)
				gsub(/^"|"$/, "", v)
				print "x" v "\t" base
			}
			function unq(h,    o, c, i) { # the base of a matched [url "<base>"] header, its escapes undone as git does
				sub(/^[^"]*"/, "", h); sub(/"[ \t]*\]$/, "", h)
				o = ""
				for (i = 1; i <= length(h); i++) { c = substr(h, i, 1); if (c == "\\") { i++; c = substr(h, i, 1) } o = o c }
				return o
			}
			/^[ \t]*\[/ {
				base = ""
				if (match($0, /^[ \t]*\[[ \t]*[Uu][Rr][Ll][ \t]+"(\\.|[^"\\])+"[ \t]*\]/)) { # its escapes as above (A82)
					base = unq(substr($0, RSTART, RLENGTH))
					# [url "<base>"] insteadOf = <value> on one line, cut after the matched header (B13 round 20 X8)
					pair(substr($0, RSTART + RLENGTH))
				}
				next
			}
			{ pair($0) }
		' "$g" || true
	done 2>/dev/null
}
# The hosts of the git remotes' URLs ([remote "<name>"] with a url key), one a line, from the same files, as
# setup_report._git_remotes reads them (B13 round 16 T88): a 403 or a TLS error names the host of a
# hand-set origin, and step 1 tells the agent to log it. Only a URL with "://" (not file://) or git's
# [user@]host:path form, a host with a dot and none of PUBLIC_HOSTS or GitHub's: a local remote ("../x", a bare
# word, an absolute path) is no host, and "<proxy-N>" in place of ".." or "agent-context-sync" broke paths.
git_remote_entries() { # [DOCS]: host TAB url, one a line; git_remote_hosts and git_remote_urls read them
	local g
	# the docs repo's own config last, as setup_report reads it, so no number moves (B13 round 17 U93): DOCS,
	# the configured docs repo redaction_pairs reads, in place of the default (B13 round 46 ruling 199, C3054)
	{
		git_config_files
		checkout_git_configs "${1:-$HOME/agent-context/docs}"
	} | while IFS= read -r g; do
		[ ! -f "$g" ] || PUBLIC="$PUBLIC_HOSTS" LC_ALL=C awk '
			function entry(line,    u, h, c, l) { # a url key of a remote section
				if (tolower(line) !~ /^[ \t]*url[ \t]*=/) return
				u = line; sub(/^[^=]*=[ \t]*/, "", u); sub(/[ \t\r]*$/, "", u); gsub(/^"|"$/, "", u)
				if (u ~ /:\/\//) {
					if (tolower(u) ~ /^file:\/\//) return
					h = u; sub(/^[^:]*:\/\//, "", h); sub(/[\/?#].*$/, "", h); sub(/^.*@/, "", h); sub(/:.*$/, "", h)
				} else {
					c = index(u, ":")
					if (c == 0) return
					h = substr(u, 1, c - 1)
					if (h ~ /\//) return
					sub(/^.*@/, "", h)
				}
				l = tolower(h)
				if (h !~ /^[A-Za-z0-9._-]+$/ || h !~ /\./ || l == "github.com" || l ~ /\.github(usercontent)?\.com$/) return
				if (index(" " ENVIRON["PUBLIC"] " ", " " l " ")) return
				print h "\t" u
			}
			/^[ \t]*\[/ {
				remote = 0
				# a quoted name may hold an escaped quote, [remote "co\"x"] (B13 round 22 Z75), and git still
				# applies the older dotted [remote.<name>] (Z76), as setup_report._git_remotes reads both
				if (match($0, /^[ \t]*\[[ \t]*[Rr][Ee][Mm][Oo][Tt][Ee]([ \t]+"(\\.|[^"\\])*"|\.[A-Za-z0-9.-]+([ \t]+"(\\.|[^"\\])*")?)[ \t]*\]/)) {
					remote = 1
					# [remote "<name>"] url = <url> on one line, which git applies: the rest after the matched
					# header (B13 round 21 Y64, as round 20 X8 for insteadOf)
					entry(substr($0, RSTART + RLENGTH))
				}
				next
			}
			remote { entry($0) }
		' "$g" || true
	done 2>/dev/null | LC_ALL=C awk -F '\t' '!seen[tolower($1)]++'
}
git_remote_hosts() { git_remote_entries | LC_ALL=C cut -f 1; }
# The first URL of each host, as setup_report._git_remotes gives it: the redaction pairs take it as a rewrite
# base, so a path with a company word in it is a <proxy-N> too (B13 round 17 U15).
git_remote_urls() { git_remote_entries "$@" | LC_ALL=C cut -f 2-; }
# The repository config files git reads for checkout DIR, one a line, as setup_report._checkout_git_configs
# reads them: <common dir>/config and <git dir>/config.worktree, where .git is the git dir or a file naming it
# ("gitdir: <path>", a linked worktree's or a submodule's; relative to DIR) and the git dir's commondir file
# names the common dir (relative to the git dir). No git process: step 1 may have stopped without the tools.
checkout_git_configs() { # DIR
	local dirs
	dirs="$(checkout_git_dirs "$1")"
	[ -n "$dirs" ] || return 0
	printf '%s\n' "${dirs#*$'\n'}/config" "${dirs%%$'\n'*}/config.worktree"
}
# The git dir and the common dir of checkout DIR, one a line, as setup_report._checkout_git_dirs reads them;
# nothing when DIR has no .git, or a .git file that does not start "gitdir:". The common dir holds the
# branches, packed-refs and reflogs of a linked worktree or a --separate-git-dir clone (B13 round 11 M49, M70).
checkout_git_dirs() { # DIR
	local dot="$1/.git" gd c=""
	if [ -d "$dot" ]; then
		gd="$dot"
	elif [ -f "$dot" ]; then
		# trailing white space (a CRLF line) dropped, as Python's strip() drops it
		gd="$(LC_ALL=C sed -n '1s/^gitdir:[[:space:]]*//p' "$dot" 2>/dev/null | LC_ALL=C sed 's/[[:space:]]*$//')"
		[ -n "$gd" ] || return 0
		case "$gd" in /*) ;; *) gd="$1/$gd" ;; esac
	else
		return 0
	fi
	[ ! -f "$gd/commondir" ] || c="$(LC_ALL=C sed -n '1{s/^[[:space:]]*//;s/[[:space:]]*$//;p;}' "$gd/commondir" 2>/dev/null)"
	case "$c" in "") c="$gd" ;; /*) ;; *) c="$gd/$c" ;; esac
	printf '%s\n' "$gd" "$c"
}
# The public hosts the installer reaches, which a resolver message may name and which stay readable:
# setup_report._PUBLIC_HOSTS (a test keeps them equal; scripts/download_hosts.py lists where they come from).
PUBLIC_HOSTS="github.com api.github.com objects.githubusercontent.com release-assets.githubusercontent.com"
PUBLIC_HOSTS="$PUBLIC_HOSTS astral.sh pypi.org files.pythonhosted.org"
# The proxy and rewrite hosts in force when the agent logs a line, kept in the friction log's folder as
# proxy-hosts (one host a line, no userinfo or port, 0600), so a report written after the person unset a stale
# proxy (the git stop asks them to) still redacts the host an earlier line quotes: both readers register them
# last (B13 round 11 M29). Lower case, then as written where that differs (B13 round 12 N42), as
# friction_proxy_hosts gives them; both readers now match a proxy value in any ASCII case (B13 round 13 O2,
# O67), so the second line only takes the lower-case key's number, as before. github.com, which every rewrite
# of this repository names, is left out.
record_proxy_hosts() {
	# repo: the checkout holding this script, whose config git_config_files reads too; --log-start and --log
	# run before the script sets it
	local f d u h w x out="" repo
	repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." 2>/dev/null && pwd)" || repo=""
	f="$(friction_file)"
	d="${f%/*}"
	[ "$d" != "$f" ] || d="."
	[ -d "$d" ] && [ ! -L "$d/proxy-hosts" ] || return 0
	while IFS= read -r u; do
		h="${u#*://}"
		h="${h%%[/?#]*}"
		h="${h##*@}"
		w="${h%%:*}"
		h="$(printf '%s' "$w" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
		case "$h" in "" | github.com | direct | none | off | *[!a-z0-9._-]*) continue ;; esac
		for x in "$h" "$w"; do
			case $'\n'"$out" in *$'\n'"$x"$'\n'*) continue ;; esac
			[ ! -f "$d/proxy-hosts" ] || ! LC_ALL=C grep -qxF -- "$x" "$d/proxy-hosts" 2>/dev/null || continue
			out+="$x"$'\n'
		done
	done < <(
		printf '%s\n' "${HTTPS_PROXY:-}" "${https_proxy:-}" "${ALL_PROXY:-}" "${all_proxy:-}" "${HTTP_PROXY:-}" \
			"${http_proxy:-}"
		git_proxy_values
		git_rewrite_bases
		git_remote_hosts # B13 round 16 T88
	)
	[ -n "$out" ] || return 0
	(
		umask 077
		printf '%s' "$out" >>"$d/proxy-hosts"
	) 2>/dev/null || return 0
	if [ -O "$d/proxy-hosts" ]; then chmod 600 "$d/proxy-hosts" 2>/dev/null || true; fi
}
# The hosts a resolver message in the friction log names ("Could not resolve proxy: <host>", "Could not resolve
# host: <host>", "Failed to connect to <host> port <n>"), in log order, lower case, less a trailing dot or
# hyphen, and none of PUBLIC_HOSTS: a proxy the report's shell no longer has set is still named there (B13 round
# 11 M29). setup_report._resolver_hosts reads the same.
friction_proxy_hosts() {
	local f h w
	f="$(friction_file)"
	[ -f "$f" ] || return 0
	LC_ALL=C grep -oE "Could not resolve (proxy|host): [A-Za-z0-9._-]+|Failed to connect to [A-Za-z0-9._-]+ port [0-9]+" "$f" 2>/dev/null |
		LC_ALL=C sed -E -e 's/^Could not resolve (proxy|host): //' -e 's/^Failed to connect to //' -e 's/ port [0-9]+$//' \
			-e 's/[.-]+$//' | while IFS= read -r w; do
		h="$(printf '%s' "$w" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
		# and a public host without its ".com", as a paraphrase writes it ("GitHub"; B13 round 12 N43)
		case " $PUBLIC_HOSTS " in *" $h "* | *" $h.com "*) continue ;; esac
		# lower case first, the number's key; then as written where that differs, which takes the same number:
		# both readers now match a proxy pair in any ASCII case (B13 round 13 O2, O67), so it adds no match
		[ -z "$h" ] || printf '%s\n' "$h"
		[ "$w" = "$h" ] || printf '%s\n' "$w"
	done
}
# What to tell the person when the pasted copy is newer than this installer (B13 round 5 F17): step 1's
# git pull --ff-only has just run, so the checkout did not update to the README's version. Either the copy
# came from another branch or a fork, and copying it again from the README fixes it, or the checkout does not
# follow main of CANON_REPO (a fork or a stale mirror, another branch), and a fresh copy stops here again. This
# script's own checkout says which: its upstream branch and that remote's URL (origin's when there is no
# upstream), read with git, read-only, only with the developer tools (else /usr/bin/git offers to install
# them). Sets TELL, a clause that ends the sentence "Tell the person to ...", for stderr, and FIX, the same
# without the checkout's path or remote URL, for the friction line's fix column and the stopped NEXT, which
# reach the report (a fork owner's login or a company mirror's host is nothing the redaction knows). No "|"
# in either. Mutates nothing.
# With no upstream, git's own config says why (B13 round 6 G21): a branch with no merge setting follows no
# upstream branch and a detached HEAD is on no branch, while a merge setting whose remote ref git cannot read
# (a narrowed fetch refspec) is a branch git could not name.
newer_copy_fix() {
	local src shown url="" u="" r=origin d canon=0 follows b="" m="" how="git could not say which branch it follows"
	src="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." 2>/dev/null && pwd)" || src=""
	shown="$src"
	# shellcheck disable=SC2088 # the ~ is printed
	case "$shown" in "$HOME"/*) shown='~/'"${shown#"$HOME"/}" ;; esac
	d="$(/usr/bin/xcode-select -p 2>/dev/null || true)"
	if [ -n "$src" ] && [ -n "$d" ] && [ -d "$d" ]; then
		git_ro_resolve
		u="$(git_ro -C "$src" rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || true)"
		[ -z "$u" ] || r="${u%%/*}"
		# the configured URL, not `remote get-url`, which a URL rewrite (insteadOf) changes: a rewrite alone
		# read as a checkout that follows another remote (B13 round 18 V70)
		url="$(git_ro -C "$src" config --get "remote.$r.url" 2>/dev/null || true)"
		b="$(git_ro -C "$src" symbolic-ref -q --short HEAD 2>/dev/null || true)"
		[ -z "$b" ] || m="$(git_ro -C "$src" config --get "branch.$b.merge" 2>/dev/null || true)"
	fi
	if [ -n "$url" ] && [ -z "$u" ]; then
		if [ -z "$b" ]; then how="it is on no branch"; elif [ -z "$m" ]; then how="it follows no upstream branch"; fi
	fi
	url="$(printf '%s' "$url" | LC_ALL=C sed -E 's#^([A-Za-z+]+://)[^/@]*@#\1#')" # no user or token
	case "$(printf '%s' "${url%/}" | LC_ALL=C tr '[:upper:]' '[:lower:]')" in
	"${CANON_REPO#https://}" | "$CANON_REPO" | "$CANON_REPO.git" | git@github.com:renchris/agent-context-sync | \
		git@github.com:renchris/agent-context-sync.git | ssh://git@github.com/renchris/agent-context-sync | \
		ssh://git@github.com/renchris/agent-context-sync.git) canon=1 ;;
	esac
	if [ "$canon" -eq 1 ] && [ -n "$u" ] && [ "${u#*/}" = main ]; then
		TELL="copy the prompt again from $PROMPT_SOURCE (\"Set up on a new Mac: one prompt\") and paste it into a new session: this Mac's checkout follows that branch, so a copy newer than it came from another branch or a fork"
		FIX="$TELL"
	elif [ -n "$url" ] && { [ "$canon" -eq 0 ] || [ -n "$u" ]; }; then
		# a remote that is not the repository, or a branch of it that is not main: the checkout is the cause
		follows="${how#it follows }"
		if [ -n "$u" ]; then follows="$u of $url"; else follows="$url (${follows#it is })"; fi
		FIX="point this Mac's checkout at main of $CANON_REPO (it follows another remote or branch, so a fresh copy of the prompt would stop here again), or move the checkout aside so step 1 clones it, then paste the same prompt into a new session"
		TELL="point this Mac's checkout ($shown) at main of $CANON_REPO (it follows $follows, so a fresh copy of the prompt would stop here again), or move the checkout aside so step 1 clones it, then paste the same prompt into a new session"
	else
		follows="does not follow main of $CANON_REPO ($how): point it there, or move it aside so step 1 clones it, then paste the prompt again"
		FIX="copy the prompt again from $PROMPT_SOURCE (\"Set up on a new Mac: one prompt\") and paste it into a new session; if that copy stops here too, this Mac's checkout $follows"
		TELL="copy the prompt again from $PROMPT_SOURCE (\"Set up on a new Mac: one prompt\") and paste it into a new session; if that copy stops here too, this Mac's checkout ($shown) $follows"
	fi
}
# git, read-only: GIT_OPTIONAL_LOCKS=0 keeps even `git diff` from rewriting the index's stat cache. Every
# caller reads a checkout (-C DIR): git looks no higher than DIR, so a .git it cannot read (one holding only
# HEAD) is not read past into a repository around it, such as a home that is one (B13 round 11 M51). The
# ceiling is DIR's physical parent; git ignores a relative entry, and a ":" would split the list. Defined
# here, before the friction-log commands, whose newer_copy_fix reads the checkout too.
git_ro() {
	local p=""
	[ "${1-}" != -C ] || p="$(cd -P "$2" 2>/dev/null && cd -P .. && pwd -P)" || p=""
	case "$p" in *:*) p="" ;; esac
	if [ -n "$p" ]; then
		GIT_CEILING_DIRECTORIES="$p" GIT_OPTIONAL_LOCKS=0 "${GIT_RO_BIN:-/usr/bin/git}" "$@"
	else
		GIT_OPTIONAL_LOCKS=0 "${GIT_RO_BIN:-/usr/bin/git}" "$@"
	fi
}
# The git /usr/bin/git runs, found once: /usr/bin/git is an xcrun shim that looks it up again at every exec
# (load root cause 2026-10-17 X3). Called in the parent shell before the reads, never inside $( ), where the
# value would be lost; only a found git is kept, so a failed lookup leaves /usr/bin/git. Its own developer
# tools test, not have_devtools, which is not yet defined when the friction-log commands run.
GIT_RO_BIN=""
git_ro_resolve() {
	local d g
	[ -z "$GIT_RO_BIN" ] || return 0
	case "${OSTYPE-}" in darwin*) ;; *) return 0 ;; esac
	d="$(/usr/bin/xcode-select -p 2>/dev/null || true)"
	[ -n "$d" ] && [ -d "$d" ] || return 0
	g="$(/usr/bin/xcrun --find git 2>/dev/null || true)"
	case "$g" in /*/git) [ ! -x "$g" ] || GIT_RO_BIN="$g" ;; esac
	return 0
}
friction_cmd() { # OPTION ARGS...: the friction-log options; their exit status
	local op="$1" now line step kind what fix note="" v w a p rest said rc=0 TELL FIX
	shift
	now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
	case "$op" in
	--log-start)
		if [ $# -ne 1 ]; then
			printf "usage error: --log-start takes one argument, 'prompt vN, <your tool and model id>', and no other option (see --help)\n" >&2
			return 2
		fi
		v="${1//$'\r'/ }"
		v="${v//$'\n'/ }"
		p=""
		case "$v" in
		[Pp][Rr][Oo][Mm][Pp][Tt]\ [Vv][0-9]*)
			# 'prompt vN, TOOL': the version of the copy of the prompt the agent was given. The version
			# leads. An agent that wrote "Prompt v8: TOOL" or "prompt v8 - TOOL" gave it all the same.
			rest="${v:8}"
			p="${rest%%[!0-9]*}"
			rest="${rest#"$p"}"
			case "$rest" in
			'' | [\ ,:\;-]*) ;; # the number ends the value, or a separator follows it
			*) p="" ;;           # "prompt v8x": no version
			esac
			[ "${#p}" -le 3 ] || p="" # four digits: no version
			if [ -n "$p" ]; then
				while :; do
					case "$rest" in
					[\ ,:\;-]*) rest="${rest#?}" ;;
					*) break ;;
					esac
				done
				v="$rest"
			fi
			;;
		esac
		if [ "$p" = "$SETUP_PROMPT_COMPAT" ]; then
			friction_append "Attempt: $now"$'\n'"Prompt: v$SETUP_PROMPT_COMPAT"$'\n'"Agent: ${v:-unknown}"$'\n' || rc=1
			[ "$rc" -ne 0 ] || printf 'friction log: attempt started in %s\n' "$(friction_file)"
		else
			# Not this installer's prompt. The attempt is logged with the version the copy gave, so the
			# setup report says so, and the exit status stops step 1's command before it lists the folders.
			said="v${p:-$PROMPT_UNSTATED or older}"
			what="the pasted copy is not the current one"
			[ -z "$p" ] || [ "$p" -lt "$SETUP_PROMPT_COMPAT" ] || what="this checkout is older than the prompt"
			what="$said and this installer is for setup prompt v$SETUP_PROMPT_COMPAT: $what"
			fix="copy the prompt again from $PROMPT_SOURCE"
			TELL="$fix (\"Set up on a new Mac: one prompt\") and paste it into a new session"
			if [ -n "$p" ] && [ "$p" -gt "$SETUP_PROMPT_COMPAT" ]; then
				newer_copy_fix
				fix="$FIX"
			fi
			# The fix column names the second reading's remedy too, after the first's, where
			# setup_report._prompt_copy_note still finds that one (B13 round 9 K18). It names the remedy without
			# its cause: the error column just before it already says the --log-start value may have changed,
			# and the stop line said it twice (B13 round 10 L20).
			fix="$fix; or, if the first line of the prompt says \"setup prompt v$SETUP_PROMPT_COMPAT\": run step 1's command again once, exactly as the prompt writes it"
			# The line names both readings, as the message below does: a current copy whose agent changed the
			# value is stopped the same way, and only this line reaches the report (B13 round 8 J9). The words
			# come after the reason, where setup_report._PROMPT_STOP_RE still reads the line.
			# The attempt is closed here: the agent is told to run no other step, so an agent that obeys runs
			# no --report-only (an older copy's step 3 may still run one, and that report reads this closed
			# attempt), and a later session's line must not join an attempt left open.
			friction_append "Attempt: $now"$'\n'"Prompt: $said"$'\n'"Agent: ${v:-unknown}"$'\n'"$now | step 1 | error | $PROMPT_STOPPED $what, or the --log-start value was changed; setup stopped (exit 2) | $fix"$'\n'"$now | end | finished"$'\n' || true
			# The last sentence is for a current copy whose agent changed the value. It names no value that
			# passes: an old copy's agent that read one here used it, and ran its old wording after all.
			printf 'error: the pasted setup prompt is %s. Stop here and run no other step of that prompt. Tell the person to %s. If the first line of your prompt says "setup prompt v%s", the --log-start value was changed: run step 1'\''s command again once, exactly as the prompt writes it.\n' "$what" "$TELL" "$SETUP_PROMPT_COMPAT" >&2
			rc=2
		fi
		;;
	--log)
		if [ $# -ne 4 ]; then
			v=""
			for a in "$@"; do v="${v:+$v / }$a"; done
			v="${v//$'\r'/ }"
			v="${v//$'\n'/ }"
			if [ $# -eq 1 ]; then w="1 argument"; else w="$# arguments"; fi
			friction_append "$now | error | install.sh --log got $w, not 4 (STEP KIND WHAT FIX, each in single quotes): ${v:--} | -"$'\n' || true
			printf 'usage error: --log takes four arguments, STEP KIND WHAT FIX, each in single quotes (see --help); logged as an error line\n' >&2
			return 2
		fi
		step="${1//$'\r'/ }"
		step="${step//$'\n'/ }"
		kind="${2//$'\r'/ }"
		kind="${kind//$'\n'/ }"
		what="${3//$'\r'/ }"
		what="${what//$'\n'/ }"
		fix="${4//$'\r'/ }"
		fix="${fix//$'\n'/ }"
		case "$step" in
		[Ss]tep\ *) step="${step#[Ss]tep }" ;;
		esac
		case "$step" in
		'' | *[!0-9]*)
			[ "$step" = "-" ] || [ -z "$step" ] || what="(step $step) $what"
			step=""
			;;
		esac
		line="$now |${step:+ step $step |}"
		case "$kind" in
		question | click | approval | deviation | error | prompt)
			line="$line $kind | $what | $fix"
			;;
		*)
			line="$line error | install.sh --log: unknown kind '$kind' (not $FRICTION_KINDS); the event was: $what | $fix"
			note="usage error: --log kind '$kind' is not $FRICTION_KINDS; logged as an error line"
			rc=2
			;;
		esac
		if ! friction_append "$line"$'\n'; then
			rc=1
		elif [ "$rc" -eq 0 ]; then
			printf 'friction log: %s logged in %s\n' "$kind" "$(friction_file)"
		fi
		[ -z "$note" ] || printf '%s (see --help)\n' "$note" >&2
		;;
	--log-end) # hidden, left out of --help: step 3 of a saved v6 prompt runs "--log-end && --report-only"
		if [ $# -ne 0 ]; then
			printf 'usage error: --log-end takes no argument and no other option (see --help)\n' >&2
			return 2
		fi
		printf 'warning: --log-end is deprecated: --report-only closes the attempt; drop --log-end\n' >&2
		friction_close_attempt # the same idempotent close as --report-only, so the pair adds one end line
		;;
	esac
	[ "$rc" -ne 1 ] || [ "${FRICTION_NOT_FILE:-0}" -eq 1 ] || printf 'error: could not write the friction log %s\n' "$(friction_file)" >&2
	[ "$op" = --log-end ] || record_proxy_hosts
	return "$rc"
}
# Whether the attempt the setup report judges is one --log-start stopped (a copy of the prompt that is not
# this installer's): the friction log's last attempt holds that error line. The attempt ends where
# `agentsync setup-report` ends it (parse_friction), so this NEXT and the report's Summary are of the same
# attempt: a step 1 error dated more than NEW_SESSION_GAP seconds after its end line is another session's,
# whose step 1 stopped before --log-start, and that one is not a stopped copy; so, at any gap, is a step 1
# error that starts with "prompt vN, <agent>:", since that prefix is written only before --log-start and a
# stopped attempt has a header (B13 round 5 F23, track()). Any other line after the end line is a late line
# of the stopped session (an old copy logs the failed command, then writes its report).
# When it is, it prints the fix that stop logged (its line's last column), for the NEXT (B13 round 5 F17).
NEW_SESSION_GAP=600 # setup_report._NEW_SESSION_GAP, in seconds
# awk: secs(T), "2026-10-06T16:42:00Z" as seconds on a day count (to subtract two of them), and the start of
# a step 1 error line, which after an end line may open a header-less attempt (parse_friction). track(LINE),
# called on every line first, keeps whether the open attempt has a header (HD) or stated words (W; only that
# they were seen, since B13 round 14 Q28 compares no version or agent: round 15 S38), and is 1 for a step 1
# error that states "prompt vN, <agent>:" words another session's: after any header line parse_friction keeps
# (Prompt, Agent, Outcome, Run: HD, which an Attempt: line clears), and after a header-less attempt that
# already has stated words, always, at any gap: a session writes the prefix once, only before --log-start (so
# after a header it is another session's, B13 round 5 F23), at the Xcode or git stop, then goes to its
# report, so a second stated line is another session's too (B13 round 14 Q28).
# restate(LINE) gives an attempt a step 1 error opened the words that line states; an attempt with no header and
# no words takes them from its first step 1 error that states them, wherever it sits (B13 round 10 L26).
# A second Prompt: line in one attempt opens another, as in parse_friction, for any log version (B13 round 6
# G81): track() then reads it as a time-less Attempt: line (PS: a Prompt: line seen in this attempt) and sets
# NH, which each reader takes right after track() as it takes an Attempt: line, and clears.
# shellcheck disable=SC2016 # the backticks are text: a stamp a markdown list may quote
FRICTION_AWK='
		function secs(t,    y, m) { # "2026-10-06T16:42:00Z": seconds on a day count, to subtract two of them
			y = substr(t, 1, 4) + 0; m = substr(t, 6, 2) + 0
			if (m <= 2) { y--; m += 12 }
			return (365 * y + int(y / 4) - int(y / 100) + int(y / 400) + int((153 * (m - 3) + 2) / 5) + substr(t, 9, 2)) * 86400 \
				+ substr(t, 12, 2) * 3600 + substr(t, 15, 2) * 60 + substr(t, 18, 2)
		}
		function stated(line,    w, a, c, l, y, p) { # sets SV and SR (the agent as written) from "prompt vN, <agent>:" at the start of the what-text
			w = line; sub("^[^|]*[|][^|]*[|][^|]*[|][ \t]*", "", w)
			# the what-text ends at the last "|", as parse_friction\047s rpartition cuts the fix column off (B13 round 20 X83)
			if ((p = match(w, "[|][^|]*$"))) w = substr(w, 1, p - 1)
			while (match(w, "^([\"\047 \t]|\342\200[\230\231])")) w = substr(w, RLENGTH + 1)
			if (tolower(substr(w, 1, 8)) != "prompt v" || !match(substr(w, 9), "^[0-9][0-9]?[0-9]?")) return 0
			SV = substr(w, 9, RLENGTH) + 0; w = substr(w, 9 + RLENGTH)
			if (!match(w, "^[ ,:;-]+")) return 0
			# the agent may start inside that run, as _STEP1_STATED_RE backtracks: "prompt v27,,:" is agent ","
			# (unstate() reads it so too, B13 round 20 X83); a shorter run only gives a longer agent
			for (l = RLENGTH; l > 0; l--) {
				y = substr(w, l + 1)
				if (!match(y, "^[^: \t][^:]*:")) continue
				a = substr(y, 1, RLENGTH - 1); sub("[ \t]+$", "", a)
				# _STEP1_STATED_RE reads at most 100 characters of agent: UTF-8 ones, so continuation bytes do not count
				c = a; gsub("[\200-\277]", "", c)
				if (length(c) > 100) return 0
				SR = a; gsub("[ \t]+", " ", SR); return 1
			}
			return 0
		}
		function restate(line) { HD = 0; PS = 0; W = stated(line) }
		function track(line,    new) {
			if (line ~ /^Attempt:/) { SEEN = 1; HD = 0; PS = 0; W = 0; return 0 }
			if (line ~ /^[-* ]*Prompt:/) {
				if (PS) { NH = 1; W = 0 }
				SEEN = 1; HD = 1; PS = 1; return 0
			}
			if (line ~ /^[-* ]*(Outcome|Run|Agent):/) { SEEN = 1; HD = 1; return 0 }
			if (line !~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z [|]/) return 0
			new = 0
			if (!SEEN) { SEEN = 1; if (line ~ s1) restate(line) }
			else if (line ~ s1 && (HD || W) && stated(line)) new = 1
			else if (line ~ s1 && stated(line)) W = 1 # no header and no words yet: the error states them (L26)
			if (new) { HD = 0; PS = 0; W = 1 }
			return new
		}
		# secs() inverted: the whole-second UTC text of s, its day count turned back into a date (the civil
		# from days of H. Hinnant, on the same count, which is his plus 719469)
		function utctext(s,    z, era, doe, yoe, y, doy, mp, d, m, r) {
			z = int(s / 86400) - 1; r = s - (z + 1) * 86400
			era = int(z / 146097); doe = z - era * 146097
			yoe = int((doe - int(doe / 1460) + int(doe / 36524) - int(doe / 146096)) / 365)
			y = yoe + era * 400; doy = doe - (365 * yoe + int(yoe / 4) - int(yoe / 100))
			mp = int((5 * doy + 2) / 153); d = doy - int((153 * mp + 2) / 5) + 1
			m = mp < 10 ? mp + 3 : mp - 9
			if (m <= 2) y++
			# the format in parts: one string "...dT...dZ" read as two-letter words to the report scan
			return sprintf("%04d-%02d-%02d" "T" "%02d:%02d:%02d" "Z", y, m, d, int(r / 3600), int(r % 3600 / 60), r % 60)
		}
		# the stamp at the start of t as setup_report._ISO_TIME and parse_time read it (a T or a blank, seconds
		# and a fraction of one optional, then Z, an offset with or without its colon, or no zone, which is UTC),
		# as whole-second UTC text; "" when t does not start with one. STAMPLEN: the characters it took, so the
		# text as written can be cited (RAWSTAMP); STAMPFRAC: whether it had a fraction
		function canon(t,    i, ss, c, o) {
			STAMPLEN = 0; STAMPFRAC = 0
			if (!match(t, /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9][Tt ][0-9][0-9]:[0-9][0-9]/)) return ""
			i = 17; ss = "00"
			if (match(substr(t, i), /^:[0-9][0-9]/)) {
				ss = substr(t, i + 1, 2); i += 3
				if (match(substr(t, i), /^[.][0-9]+/)) { i += RLENGTH; STAMPFRAC = 1 }
			}
			c = substr(t, i, 1); o = 0
			if (c == "Z" || c == "z") i++
			else if ((c == "+" || c == "-") && match(substr(t, i + 1), /^[0-9][0-9]:?[0-9][0-9]/)) {
				o = (c == "-" ? -1 : 1) * (substr(t, i + 1, 2) * 3600 + substr(t, i + RLENGTH - 1, 2) * 60)
				i += RLENGTH + 1
			}
			STAMPLEN = i - 1
			return utctext(secs(substr(t, 1, 10) "T" substr(t, 12, 5) ":" ss) - o)
		}
		# the first rule of every reader: an event stamp in any form setup_report reads (_ISO_TIME), and the
		# Attempt: line, are rewritten to the whole-second UTC text "date -u +%FT%TZ" writes before any reader
		# sees the line, so each reader here takes it, offsets included (B13 round 26 E77 read a fraction at its
		# whole second; round 27 P145: an offset, no zone, a blank for the T or no seconds dropped the line,
		# while setup_report paired it); exact against the whole-second stops agentsync writes. FRAC says the
		# line had a fraction: an end line so cut ends its attempt after its whole second. RAWSTAMP is the stamp
		# as written, which the shell report cites, as the friction log it copies shows it (P106)
		{ FRAC = 0; RAWSTAMP = "" }
		match($0, /^[ \t]*([-*][ \t]+)?`?[0-9]/) {
			CP = RLENGTH - 1; CT = canon(substr($0, CP + 1))
			if (CT != "" && substr($0, CP + 1 + STAMPLEN) ~ /^`?[ \t]*[|]/) {
				RAWSTAMP = substr($0, CP + 1, STAMPLEN); FRAC = STAMPFRAC
				$0 = substr($0, 1, CP) CT substr($0, CP + 1 + STAMPLEN)
			}
		}
		match($0, /^Attempt:[ \t]*[0-9]/) {
			CP = RLENGTH - 1; CT = canon(substr($0, CP + 1))
			if (CT != "" && substr($0, CP + 1 + STAMPLEN) ~ /^[ \t]*$/) $0 = "Attempt: " CT
		}
'
# The clause every not-a-file fix ends with (round 25 D79's D-L1d): macOS refuses to copy or rename a folder this
# account cannot read, write and search, so status names the chmod 700, or another account's sudo chown, to run
# first. Only when it names one: said of a folder this account can open, a fifo or a link, it sent the person
# looking for a step that does not exist (B13 round 26 E16). It names no chmod, which the prompt's chmod rule
# would read as the agent's, and no path: status, which decides it per path (doctor's _opens_first), does.
SHUT_OPEN="; if status names a folder shut to this account, they open it first, as status says"
# Where step 2 stops on a state file init's not-a-file guard stops on but add-source opens past (a lock,
# heartbeat or governance file that is not a file, a folder at the -shm this account can read; measured both
# ways): the flagless step 2 runs init, its config step; one that adds a folder runs add-source, and its status
# step stops (B13 round 27 ruling 16).
STOPS_BOTH="at its config step (at its status step when it adds a folder with --source-local)"
# The words for a lock, heartbeat or governance file that is not a regular file where one belongs, by the role
# step 1's probe and step 2's state_misplaced read off the installed build's own doctor.state_not_a_file (B13
# round 27 ruling 16): the file, in the fixed words step 1's status-step tails use (round 24 B13), and the
# status check that FAILs it. Fixed words only, never the check's detail, which quotes a path. A governance
# file is named in doctor's words (governance.GOVERNANCE_ROLES: the hold list, the purge queue, the suppression
# list, the audit trail), as its error line, status and the report name it (B13 round 28 ruling 22: I3, I15,
# I34, I44, I57, I86, I100: holds.json had two names in one run, the old one beside "the hold list"). 1
# for a role it does not know.
# Whether a round 28 hold record is only in heartbeat.json: no hold-record.json in the state folder, and
# heartbeat.json a regular file whose top-level "holds" is a list naming a scope (a "holds" object is a source of
# that name), as governance.round28_pending reads it; until a sync, hold, release or purge has moved it to
# hold-record.json, every fix that moves heartbeat.json aside names a sync first, or the move takes the hold's only
# record with it (B13 round 30 ruling 34: C351, C352, lane B's words). The state folder as hold_values finds it.
ROUND28_FIRST="they run ~/.local/bin/agentsync sync once first, which moves round 28's hold record from heartbeat.json to hold-record.json before it stops on the manifest; then "
round28_pending() {
	local k v state=""
	if [ -f "$CONFIG" ]; then
		while IFS=$'\t' read -r k v; do
			[ "$k" != state_dir ] || state="$v"
		done < <(agentsync_dir_values)
	fi
	state="${state:-$HOME/Library/Application Support/agentsync}"
	case "$state" in \~) state="$HOME" ;; \~/*) state="$HOME/${state#\~/}" ;; esac
	[ ! -e "$state/hold-record.json" ] && [ ! -L "$state/hold-record.json" ] || return 1
	[ -f "$state/heartbeat.json" ] && [ -r "$state/heartbeat.json" ] || return 1
	LC_ALL=C tr -d ' \t\r\n' <"$state/heartbeat.json" 2>/dev/null | LC_ALL=C grep -q '"holds":\["'
}
# Whether the hold record can be read and names a scope, as governance._record_names_a_hold reads it for the
# governance folder's fix (B13 round 30 C324; round 31 ruling 50: C521): hold-record.json when it is there
# (lexists, a link to nothing included), else heartbeat.json's round 28 top-level "holds" list (a "holds" object is
# a source of that name, C200), read only when test(1) finds a regular file this account can read. Prints the
# file doctor names (governance._hold_record_shown) and returns 0 when its "holds" is a JSON list holding a string,
# `all` included, and for hold-record.json only strings (anything else there is a damaged record, which never says
# whether a hold was kept); 1 for a record that is missing, empty, unreadable or names no scope. Never
# hold_scopes, which drops `all` and reads the hold list and the audit trail too. plutil reads the JSON as
# lost_kind_now does, each null made 0 first; the awk reads the top list's elements by their first byte.
# Where the two still differ, on files agentsync never writes: plutil takes a UTF-8 BOM, which Python refuses,
# and refuses a NaN, or a scope holding `\null` (made `\0`), which Python reads; both keep today's words.
hold_record_names() {
	local k v state="" rec name j
	if [ -f "$CONFIG" ]; then
		while IFS=$'\t' read -r k v; do
			[ "$k" != state_dir ] || state="$v"
		done < <(agentsync_dir_values)
	fi
	state="${state:-$HOME/Library/Application Support/agentsync}"
	case "$state" in \~) state="$HOME" ;; \~/*) state="$HOME/${state#\~/}" ;; esac
	rec="$state/hold-record.json" name=hold-record.json
	if [ ! -e "$rec" ] && [ ! -L "$rec" ]; then
		rec="$state/heartbeat.json" name=heartbeat.json
	fi
	[ -f "$rec" ] && [ -r "$rec" ] || return 1
	j="$(LC_ALL=C sed 's/null/0/g' <"$rec" 2>/dev/null | LC_ALL=C /usr/bin/plutil -extract holds json -o - -- - 2>/dev/null)" || return 1
	printf '%s' "$j" | LC_ALL=C awk -v all="$([ "$name" = heartbeat.json ] || printf 1)" '
		{ t = t $0 }
		END {
			if (substr(t, 1, 1) != "[") exit 1
			n = length(t); d = 0; q = 0; e = 0; s = 0; o = 0
			for (i = 1; i <= n; i++) {
				c = substr(t, i, 1)
				if (q) { if (c == "\\") i++; else if (c == "\"") q = 0; continue }
				if (e) { e = 0; if (c == "\"") s = 1; else if (c != "]") o = 1 }
				if (c == "\"") q = 1
				else if (c == "[" || c == "{") { d++; if (d == 1) e = 1 }
				else if (c == "]" || c == "}") d--
				else if (c == "," && d == 1) e = 1
			}
			exit !(s && !(all && o))
		}' || return 1
	printf '%s' "$name"
}
misplaced_words() { # ROLE [KIND]: sets MISPLACED_NOUN, MISPLACED_CHECK, MISPLACED_IS, MISPLACED_WHY, MISPLACED_FIX
	# what is there, from the fixed token the probes read with the installed build's own judge for that role,
	# as the error line above names it (B13 round 28 I20, I35); the generic words when that build cannot say.
	# A link to a file at the lock is no lock (it opens with O_NOFOLLOW): "a symlink", never "a symlink to a
	# file, not a file"
	case "${2:-}" in
	folder | fifo | socket) MISPLACED_IS="is a $2, not a file" ;;
	symlink-loop) MISPLACED_IS="is a symlink loop, not a file" ;;
	symlink-nothing) MISPLACED_IS="is a symlink to nothing, not a file" ;;
	symlink-file) MISPLACED_IS="is a symlink, not a file" ;;
	symlink-folder | symlink-fifo | symlink-socket) MISPLACED_IS="is a symlink to a ${2#symlink-}, not a file" ;;
	other) MISPLACED_IS="is not a regular file" ;;
	damaged) MISPLACED_IS="is damaged, empty or of the wrong shape, so no command can read it" ;;
	dir-file | dir-fifo | dir-socket) MISPLACED_IS="is a ${2#dir-}, not a folder" ;;
	dir-symlink-loop) MISPLACED_IS="is a symlink loop, not a folder" ;;
	dir-symlink-nothing) MISPLACED_IS="is a symlink to nothing, not a folder" ;;
	dir-symlink-file) MISPLACED_IS="is a symlink to a file, not a folder" ;;
	dir-symlink-fifo | dir-symlink-socket) MISPLACED_IS="is a symlink to a ${2#dir-symlink-}, not a folder" ;;
	dir-symlink-other) MISPLACED_IS="is a symlink to something that is not a folder" ;;
	dir-other) MISPLACED_IS="is not a folder" ;;
	*) MISPLACED_IS="is a folder or something else that is not a file" ;;
	esac
	# governance/ itself with a kind this build cannot name is never "a folder ... that is not a file", which
	# contradicts the stop (B13 round 29 C166)
	case "$1/${2:-}" in governance/dir-*) ;; governance/*) MISPLACED_IS="is not a folder agentsync can use" ;; esac
	# the person's fix, in lane B's words (round 28 I87, I89, I90): never a bare move aside of the hold list or
	# of governance/, which read as no holds, so a page under a hold on all was erased. The hold list's put-back
	# is conditional, as lane B's words are since round 29 (ruling 28: C151, C142, C126): a list that held no
	# hold needs none, and names the hold list, never "it" (round 30 ruling 42: C316, C333, lane B's words).
	# governance/'s second clause names what is at the path, never "it", which read as the real governance
	# folder just named (round 29 ruling 28: C114, C143)
	MISPLACED_WHY="not damage, not a mode" MISPLACED_FIX="keeping a copy, they move it aside$SHUT_OPEN"
	[ "$1" != holds ] || MISPLACED_FIX="keeping a copy, they move it aside, then, if the hold list had listed any hold, put the hold list back from a copy they trust$SHUT_OPEN"
	# the hold record outside governance/: the records or legal owner sets each hold it named again first, then
	# the move aside, and the next hold, release or sync writes it again where the hold list or the audit trail
	# names a hold, in lane B's words (round 29 ruling 24: C199; round 30 ruling 34: C382)
	local again="the records or legal owner first sets each hold it named again with ~/.local/bin/agentsync hold <scope> --reason <why> --owner <name>; then"
	local rewrite="; the next hold, release or sync writes it again from the hold list and the audit trail, if either names a hold"
	[ "$1" != record ] || MISPLACED_FIX="$again, keeping a copy, they move it aside$SHUT_OPEN$rewrite"
	# the purge record outside governance/, which the next purge or sync writes again from what is recorded in
	# the audit trail where a purge is (B13 round 30 ruling 34: C381, lane B's words; ruling 39 keeps it whole)
	local precord="; the next purge or sync writes it again from what is recorded in the audit trail, if a purge is recorded in the audit trail"
	[ "$1" != precord ] || MISPLACED_FIX="keeping a copy, they move it aside$SHUT_OPEN$precord"
	case "$1/${2:-}" in
	holds/damaged) MISPLACED_WHY="not a mode" MISPLACED_FIX="they restore it from a copy they trust; or, keeping a copy, they move it aside and, before any purge, set each hold it held again" ;;
	record/damaged) MISPLACED_WHY="not a mode" MISPLACED_FIX="$again they restore it from a copy they trust, or move it aside, keeping a copy$rewrite" ;;
	precord/damaged) MISPLACED_WHY="not a mode" MISPLACED_FIX="they restore it from a copy they trust, or move it aside, keeping a copy$precord" ;;
	*/damaged) MISPLACED_WHY="not a mode" MISPLACED_FIX="they restore it from a copy they trust, or move it aside, keeping a copy" ;;
	governance/*) MISPLACED_FIX="they put the real governance folder (the one holding holds.json and audit.jsonl) back, from wherever it was moved or from a copy; only where none was ever kept, they move what is there now aside, keeping a copy" ;;
	esac
	# a hold record that reads and names a hold answers "was one ever kept": it was, so the folder is asked back
	# first, by no scope, in doctor's words, naming the file doctor names (B13 round 31 ruling 50: C521, C324's
	# install.sh half: the person moved the folder aside instead of asking for the kept one, and its holds went)
	local rec
	case "$1" in governance) if rec="$(hold_record_names)"; then
		MISPLACED_FIX="they put the real governance folder (the one holding holds.json and audit.jsonl) back, from wherever it was moved or from a copy (a governance folder was kept: $rec names a hold); only if no copy is left, they move what is there now aside, keeping a copy"
	fi ;; esac
	case "$1" in
	lock) MISPLACED_NOUN="agentsync's lock file" MISPLACED_CHECK=lock ;;
	heartbeat) MISPLACED_NOUN="agentsync's heartbeat file" MISPLACED_CHECK=heartbeat ;;
	governance) MISPLACED_NOUN="agentsync's governance folder" MISPLACED_CHECK=governance.hold ;;
	holds) MISPLACED_NOUN="agentsync's hold list" MISPLACED_CHECK=governance.hold ;;
	record) MISPLACED_NOUN="agentsync's hold record" MISPLACED_CHECK=governance.hold ;;
	precord) MISPLACED_NOUN="agentsync's purge record" MISPLACED_CHECK=governance.suppressed ;;
	queue) MISPLACED_NOUN="agentsync's purge queue" MISPLACED_CHECK=governance.purge_queue ;;
	suppressed) MISPLACED_NOUN="agentsync's suppression list" MISPLACED_CHECK=governance.suppressed ;;
	audit) MISPLACED_NOUN="agentsync's audit trail" MISPLACED_CHECK=governance.audit ;;
	*) return 1 ;;
	esac
}
# The lock, heartbeat, governance folder or governance file that is not what belongs there, as a build's own
# doctor.state_not_a_file finds it first, the manifest and its sides included: "<role> <kind>" (role lock,
# heartbeat, governance (the folder itself), holds, queue, suppressed or audit, "-" for none; kind a fixed
# token, a dir-* one for governance, or empty when that build cannot say), nothing when it cannot run (B13
# round 29 C216: the folder's role and its dir-* kinds were left out). The installed build's by default; with SRC, a checkout's src
# folder, that checkout's code throughout, in a process of its own, as step 1 asks it of the build step 2
# installs (B13 round 28 I96: an older installed build passed a link to nothing at holds.json, so step 1 said
# "(none is needed)" over the stop step 2 then met). Never re-implements the kinds. -I: nothing from the folder
# this runs in is imported.
MISPLACED_PY='
import os, sys
from pathlib import Path

if len(sys.argv) > 2:  # a checkout: its own code throughout, before any agentsync import (B13 round 28 I96)
    if not os.path.isdir(os.path.join(sys.argv[2], "agentsync")):
        sys.exit(0)
    sys.path.insert(0, sys.argv[2])
from agentsync.config import load_config
from agentsync.ops.doctor import state_not_a_file

config = load_config(Path(sys.argv[1]))
try:  # a governance file it cannot read too, as init judges it (lane B round 28 I90); an older build cannot
    found = state_not_a_file(config, damaged=True)
except TypeError:
    found = state_not_a_file(config)
roles = {
    "lock": "lock",
    "heartbeat": "heartbeat",
    "governance.hold": "holds",
    "governance.purge_queue": "queue",
    "governance.suppressed": "suppressed",
    "governance.audit": "audit",
}
role = roles.get(getattr(found[1], "name", None), "-") if found is not None else "-"
if found is not None and found[0].name == "governance":  # governance/ itself, under its hold check (I88, I89)
    role = "governance"
if found is not None and found[0].name == "hold-record.json":  # lane B round 29 C199: the hold record, apart
    role = "record"
if found is not None and found[0].name == "purge-record.json":  # lane B round 30 C381: the purge record, apart
    role = "precord"


def misplaced_kind(role, path):
    """What is there, by the judge the build that runs this uses for that role (own_kind for the lock, a
    folder for the heartbeat, governance_file_kind for a governance file), as one fixed token, never the
    detail of the check, which quotes a path; None when that build lacks the judge or it raises (B13 round
    28 I20, I35: the words said a folder or something else while the error above named the kind)."""
    try:
        from agentsync.ops import doctor as judge

        if role == "governance":  # not a folder: its own judge (lane B round 28 I88, I89)
            kind = judge.governance_dir_kind(path)
            return {
                "a file": "dir-file",
                "a fifo": "dir-fifo",
                "a socket": "dir-socket",
                "not a folder": "dir-other",
                "a symlink loop": "dir-symlink-loop",
                "a symlink to nothing": "dir-symlink-nothing",
                "a symlink to a file": "dir-symlink-file",
                # behind a link too (B13 round 29 C166: dropped, so the words said "a folder or something else
                # that is not a file" of a folder)
                "a symlink to a fifo": "dir-symlink-fifo",
                "a symlink to a socket": "dir-symlink-socket",
                "a symlink to not a folder": "dir-symlink-other",
            }.get(kind)
        kind = (
            judge.own_kind(path)
            if role == "lock"
            else "a folder"
            if role == "heartbeat"
            else judge.governance_file_kind(path)
        )
        if kind is None and role not in ("lock", "heartbeat") and os.path.isfile(path):
            return "damaged"  # a regular file it cannot read: damaged, empty or the wrong shape (I90)
    except Exception:
        return None
    return {
        "a folder": "folder",
        "a fifo": "fifo",
        "a socket": "socket",
        "not a regular file": "other",
        "a symlink loop": "symlink-loop",
        "a symlink to nothing": "symlink-nothing",
        "a symlink to a file": "symlink-file",
        "a symlink to a folder": "symlink-folder",
        "a symlink to a fifo": "symlink-fifo",
        "a symlink to a socket": "symlink-socket",
    }.get(kind)


print(role, (role != "-" and misplaced_kind(role, found[0])) or "")'
misplaced_reader() { # PYTHON [SRC]
	# its first line, and with_timeout's status, so step 1 tells a stop at its limit from an error (B13 round 40
	# C1867, C1876): a caller that needs no status takes `|| true`
	local out rc=0
	out="$(with_timeout 10 "$1" -I -c "$MISPLACED_PY" "$CONFIG" ${2:+"$2"} 2>/dev/null)" || rc=$?
	printf '%s\n' "${out%%$'\n'*}"
	return "$rc"
}
# Whether agentsync's hold list lost a hold its records keep as set and not released (governance.lost_holds,
# B13 round 28 I87, I89: holds.json moved aside, rewritten as no holds, or a hold only a record names), which
# fails step 2's status on its governance.hold line, the person's (B13 round 29 ruling 27: C122, C197, C206):
# "lost-hold", "none", or nothing when the build cannot say (one that lacks lost_holds, a hold list or
# governance folder it cannot read, which the misplaced and access probes judge, or any error). The build's
# own judge as status calls it, never re-implemented here, read in the order misplaced_reader is: with SRC this
# checkout's code, else the installed build's. Prints no scope, owner or reason: a hold's owner is a value. And,
# after a comma, a purge queue or suppression list that lost a purge the audit trail records, by the build's own
# governance.governance_lost as status calls it (B13 round 30 ruling 40, C311): "lost-queue" or
# "lost-suppressed"; nothing more when the build lacks it or it raises, so an older build's verdict is unchanged.
# A lost hold whose FAIL puts the whole governance folder back (governance/ gone, the audit trail with it: the
# build's own lost_hold_words, B13 round 30 C313) is "lost-hold-govgone" (B13 round 31 ruling 60: C507: step 1
# said to put the hold list back alone, which status retired); an older build without that branch, or one whose
# lost_hold_words raises, keeps "lost-hold". A lost list whose fix opens with the same whole-folder put-back
# (governance/ gone while purge-record.json keeps the purge: lane B's ruling 63 words) adds "-govgone" to its
# word, ",lost-queue-govgone" or ",lost-suppressed-govgone"; an older build's fix never opens so, and keeps
# ",lost-queue" or ",lost-suppressed" (B13 round 32 ruling 63). governance_lost returns only the first, the
# suppression list, so with both lists lost the queue's reader is asked too, in its own try, governance_lost still
# the gate (it stays None over a purge record this account cannot open, whose own chmod FAIL comes first): the
# suppression list's word, then the queue's, as status's NEXT leads; a build without the reader adds nothing
# (B13 round 33 ruling 86: C776, C767). With the folder there and the audit trail without the purge line (a later
# write re-created governance/, whose detail leads with governance.TRAIL_LOST_HEAD, or a first --folder-lost has
# recorded that loss, whose detail credits purge-record.json), "-trail" goes on the word, after the -govgone test;
# an older build never credits so (ruling 82: C735, lane B's ruling 79 words). One credit rule, as status's
# record_only reads it (B13 round 34 ruling 95: C872 with C836's installer half): the detail's body, after
# governance.TRAIL_LOST_HEAD (read by getattr), crediting purge-record.json alone adds "-trail", both stores
# "-mixed", the audit trail's alone the plain word; a build before record_only keeps its text credit. Last, as its own comma word, whether
# a hold in force refuses the queue's hand run, read from status's own judgment, never from a lost-hold word (a hold
# on another source refuses nothing, and one still listed or in sources.toml refuses it too): with the build's
# governance_or_none read in its own try and passed to both readers, ",queue-held" when the queue's fix holds
# "once the records owner decides to release " (tested first, so a known hold beside a conditional one stays held;
# ",queue-held-kept" in its place when a hold is lost and status's GovernanceLostError.kept_hold, read by getattr,
# says a hold from sources.toml or the hold list refuses it too, so a kept hold is never read as lost: B13 round 35
# ruling 104, C967; a build without the attribute keeps ",queue-held"),
# else ",queue-maybe" when it holds governance's conditional clause for a sourceless record, "or finds nothing,
# and then only the records owner's decision lets it run" (a hold on another source refuses that purge only if it
# reaches that source: B13 round 35 ruling 104, C993 with C951), else ",queue-free"; no word on a build without it
# or with no queue error, which keeps its verdict as before (B13 round 34 ruling 93: C840, C879, C871, C859, C803,
# C812, C865).
LOST_HOLD_PY='
import os, sys
from pathlib import Path

if len(sys.argv) > 2:  # a checkout: its own code throughout, before any agentsync import (B13 round 28 I96)
    if not os.path.isdir(os.path.join(sys.argv[2], "agentsync")):
        sys.exit(0)
    sys.path.insert(0, sys.argv[2])
try:
    from agentsync import governance
    from agentsync.config import load_config
    from agentsync.ops import doctor
    from agentsync.paths import expand

    lost_holds = governance.lost_holds
    config = load_config(Path(sys.argv[1]))
    if doctor.state_folder_unchecked(config) is not None:
        sys.exit(0)
    if governance.governance_dir_error(expand(config.state_paths.root)) is not None:
        sys.exit(0)
    root = config.state_paths.root
    lost = lost_holds(root, governance.state_holds(root))
except BaseException:
    sys.exit(0)
said = "lost-hold" if lost else "none"
if lost:
    try:
        fix = governance.lost_hold_words(expand(root), lost[0])[1]
        if fix.startswith("the person puts agentsync\x27s governance folder ("):
            said = "lost-hold-govgone"
    except BaseException:
        pass
def list_word(odd):
    word = {"purge-queue.json": ",lost-queue", "suppressed.json": ",lost-suppressed"}.get(odd.path.name, "") if odd else ""
    if word and str(getattr(odd, "fix", "")).startswith("the person puts agentsync\x27s governance folder ("):
        word += "-govgone"
    elif word:  # one credit rule: -trail only when every lost record is credited to purge-record.json alone
        detail = str(getattr(odd, "detail", ""))
        head = getattr(governance, "TRAIL_LOST_HEAD", "")
        body = detail[len(head):] if head and detail.startswith(head) else detail
        record = "purge-record.json keeps" in body or "kept by purge-record.json" in body
        only = getattr(odd, "record_only", None)
        if only is None:  # a build before record_only keeps its credit
            only = record and " the audit trail records " not in body
        if only:
            word += "-trail"
        elif record:
            word += "-mixed"
    return word
gov = ()
try:  # the [governance] of sources.toml, whose hold status counts; none on a build before governance_or_none
    gov = (governance.governance_or_none(Path(sys.argv[1])),)
except BaseException:
    pass
odd = queue = None
try:
    odd = governance.governance_lost(expand(root), *gov)
    said += list_word(odd)
    if odd is not None and odd.path.name == "purge-queue.json":
        queue = odd
except BaseException:
    pass
if odd is not None and odd.path.name == "suppressed.json":
    try:
        queue = governance.queue_lost(expand(root), *gov)
        said += list_word(queue)
    except BaseException:
        pass
if gov and queue is not None:  # whether a hold in force refuses the hand run, as the fix status prints words it
    fix = str(getattr(queue, "fix", ""))
    if "once the records owner decides to release " in fix:  # a hold still in force refuses it too (C967)
        said += ",queue-held-kept" if lost and getattr(queue, "kept_hold", False) else ",queue-held"
    elif "or finds nothing, and then only the records owner\x27s decision lets it run" in fix:
        said += ",queue-maybe"
    else:
        said += ",queue-free"
print(said)'
lost_hold_reader() { # PYTHON [SRC]
	# its first line and with_timeout's status, as misplaced_reader's (B13 round 40 C1867, C1876)
	local out rc=0
	out="$(with_timeout 10 "$1" -I -c "$LOST_HOLD_PY" "$CONFIG" ${2:+"$2"} 2>/dev/null)" || rc=$?
	printf '%s\n' "${out%%$'\n'*}"
	return "$rc"
}
# The words for the queue's hand run under a hold, one rule for both tails (B13 round 34 ruling 93):
# ",queue-held" takes the release, ",queue-free" the plain run, ",queue-maybe" a dry run first, since a hold on
# another source refuses a sourceless record's purge only if it reaches that source or finds nothing (fixed words, no
# scope or owner, never a release: B13 round 35 ruling 104, C993 with C951), ",queue-held-kept" the listed release
# even beside a lost hold, since a hold still in force covers the run (C967), and no such word with a lost-hold word
# an older build's release as before. A hold the hold list lost is set again or released; one still listed or in
# sources.toml covers the run as its status line says. Sets HAND (empty: the plain run). Fixed words only.
queue_hand_words() { # VERDICT
	HAND=""
	case ",$1," in
	*,queue-free,*) ;;
	*,queue-held-kept,*) HAND="once the records owner releases the hold that covers it, as its status line says" ;; # C967
	*,queue-maybe,*) HAND="after a --dry-run of it, which a hold on another source refuses only if it reaches that source or finds nothing, and then only the records owner's decision lets it run" ;;
	*,lost-hold,*,queue-held,* | *,lost-hold-govgone,*,queue-held,*) HAND="once the records owner releases the hold, since setting it again keeps every purge it covers refused" ;;
	*,queue-held,*) HAND="once the records owner releases the hold that covers it, as its status line says" ;;
	*,lost-hold,* | *,lost-hold-govgone,*) HAND="once the records owner releases the hold, since setting it again keeps every purge it covers refused" ;;
	esac
}
# With governance/ itself gone, every lost file is the folder's, named once in one tail (B13 round 32 ruling 63,
# lane B's words): what the records outside it keep, each with its own fix after the whole-folder put-back, the
# hold's clause only under lost-hold-govgone, and the check status's NEXT leads with (governance.hold when a hold
# is lost, else the suppression list's when both lists lost one). One case per list, since a folder holds both and
# losing it usually loses both (B13 round 33 ruling 86: C776, C767): the one branch hid the queue's clause, its log
# word and its by-hand step. From the lost-hold reader's verdict; returns 1 when nothing is the folder's. Fixed
# words: no scope, owner, reason, selector or time. Where a lost hold joins a lost queue under the release, the fix
# is rebuilt so each act says which line it fixes: setting the hold again fixes the hold line only, since it keeps
# the purge refused and the stop with it, and the hand run follows the release (B13 round 34 ruling 94, C805); the
# where-to-read pointer names both lines then, GONE_LINE "lines" (C811), a list lost alone staying singular.
folder_gone_words() { # VERDICT: sets GONE_WHAT, GONE_FIX, GONE_CHECK, GONE_LINE, GONE_LOG (the list's word, then the folder's)
	local list=""
	GONE_WHAT="" GONE_FIX="they put agentsync's governance folder back whole from the copy kept" GONE_CHECK="" GONE_LINE=line GONE_LOG=""
	case ",$1," in
	*,lost-hold-govgone,*)
		GONE_WHAT="while its records keep a hold as set and not released"
		GONE_FIX="$GONE_FIX, or the records owner sets the hold again or releases it"
		GONE_CHECK=governance.hold
		;;
	esac
	case ",$1," in
	*,lost-suppressed-govgone,*)
		GONE_WHAT="${GONE_WHAT:-while}${GONE_WHAT:+, and} purge-record.json keeps what a purge suppressed"
		GONE_FIX="$GONE_FIX; with no copy, they accept each loss with --folder-lost, as its status line says"
		list=governance.suppressed
		GONE_LOG=",state-suppressed-lost"
		;;
	esac
	case ",$1," in
	*,lost-queue-govgone,*)
		GONE_WHAT="${GONE_WHAT:-while}${GONE_WHAT:+, and} purge-record.json keeps a purge as queued and not done"
		# a hold that covers the queue's run refuses it until the records owner's release (B13 round 33 ruling 86:
		# C701), as status judges it (round 34 ruling 93); the joiner by the suppression list's clause alone
		queue_hand_words "$1"
		case ",$1,:$HAND" in
		# a conditional hold never takes the release rebuild below (B13 round 35 C993 with C951)
		*,lost-suppressed-govgone,*,queue-maybe,*) GONE_FIX="$GONE_FIX, and run each such purge by hand $HAND" ;;
		*,queue-maybe,*) GONE_FIX="$GONE_FIX; with no copy, they run each such purge by hand $HAND" ;;
		# the rebuild only for the lost form of HAND: a hold still in force keeps the plain release (C967)
		*,lost-hold-govgone,lost-suppressed-govgone,*:"once the records owner releases the hold,"*) GONE_FIX="they put agentsync's governance folder back whole from the copy kept; with no copy, they accept each loss with --folder-lost, as its status line says, the records owner sets the hold again or releases it, which fixes the hold line only, since setting it again keeps every purge it covers refused and the stop with it, and once the records owner releases the hold they run each such purge by hand" ;;
		*,lost-hold-govgone,*:"once the records owner releases the hold,"*) GONE_FIX="they put agentsync's governance folder back whole from the copy kept; with no copy, the records owner sets the hold again or releases it, which fixes the hold line only, since setting it again keeps every purge it covers refused and the stop with it, and once the records owner releases the hold they run each such purge by hand" ;;
		*,lost-suppressed-govgone,*) GONE_FIX="$GONE_FIX, and run each such purge by hand ${HAND:-before the next sync}" ;;
		*) GONE_FIX="$GONE_FIX; with no copy, they run each such purge by hand ${HAND:-before the next sync}" ;;
		esac
		list="${list:-governance.purge_queue}"
		GONE_LOG="$GONE_LOG,state-queue-lost"
		;;
	esac
	if [ -n "$GONE_CHECK" ] && [ -n "$list" ]; then
		GONE_CHECK="$GONE_CHECK and $list" GONE_LINE=lines
	else
		GONE_CHECK="${GONE_CHECK:-$list}"
	fi
	[ -n "$GONE_WHAT" ] || return 1
	GONE_LOG="$GONE_LOG,state-governance-lost"
}
# Step 1's tail for a suppression list and a purge queue that lost a purge, with the folder there: one case per list,
# the suppression list first as status's NEXT leads, the one status stop naming both (B13 round 33 ruling 86: C776);
# never the list that CROLE says stops first. LEAD opens the first clause; BYHAND goes before the queue's by-hand run.
lost_list_tail() { # VERDICT CROLE LEAD BYHAND: sets LIST_TAIL and LIST_LOG
	local lead="$3" hand="run each such purge by hand"
	# a hold that refuses that purge until its release, as under the folder's words (ruling 86: C701; ruling 93)
	queue_hand_words "$1"
	hand="$hand${HAND:+ }$HAND"
	LIST_TAIL="" LIST_LOG=""
	case ",$1,:$2" in
	*:role-suppressed) ;;
	*,lost-suppressed-mixed,*)
		LIST_TAIL="; $lead agentsync's suppression list, which no longer lists what a purge suppressed, kept by the audit trail or purge-record.json (not damage, not a mode): fixing that is the person's (they put the suppression list back from a copy they trust, or follow the fix its status line gives), and ~/.local/bin/agentsync status prints it on its governance.suppressed line"
		LIST_LOG=",state-suppressed-lost"
		lead="the same stop names"
		;;
	*,lost-suppressed-trail,*)
		LIST_TAIL="; $lead agentsync's suppression list, which no longer lists what a purge suppressed, kept by purge-record.json (not damage, not a mode): fixing that is the person's (they put the suppression list back from a copy they trust, or follow the fix its status line gives), and ~/.local/bin/agentsync status prints it on its governance.suppressed line"
		LIST_LOG=",state-suppressed-lost"
		lead="the same stop names"
		;;
	*,lost-suppressed,*)
		LIST_TAIL="; $lead agentsync's suppression list, which no longer lists what a purge the audit trail records suppressed (not damage, not a mode): fixing that is the person's (they put the suppression list back from a copy they trust, or follow the fix its status line gives), and ~/.local/bin/agentsync status prints it on its governance.suppressed line"
		LIST_LOG=",state-suppressed-lost"
		lead="the same stop names"
		;;
	esac
	case ",$1,:$2" in
	*:role-queue) ;;
	*,lost-queue-mixed,*)
		LIST_TAIL="$LIST_TAIL; $lead agentsync's purge queue, which no longer holds a purge the audit trail or purge-record.json records as queued and not done (not damage, not a mode): fixing that is the person's (they put the purge queue back from a copy they trust, or${4:- }$hand), and ~/.local/bin/agentsync status prints it on its governance.purge_queue line"
		LIST_LOG="$LIST_LOG,state-queue-lost"
		;;
	*,lost-queue-trail,*)
		LIST_TAIL="$LIST_TAIL; $lead agentsync's purge queue, which no longer holds a purge that purge-record.json keeps as queued and not done (not damage, not a mode): fixing that is the person's (they put the purge queue back from a copy they trust, or${4:- }$hand), and ~/.local/bin/agentsync status prints it on its governance.purge_queue line"
		LIST_LOG="$LIST_LOG,state-queue-lost"
		;;
	*,lost-queue,*)
		LIST_TAIL="$LIST_TAIL; $lead agentsync's purge queue, which no longer holds a purge the audit trail records as queued and not done (not damage, not a mode): fixing that is the person's (they put the purge queue back from a copy they trust, or${4:- }$hand), and ~/.local/bin/agentsync status prints it on its governance.purge_queue line"
		LIST_LOG="$LIST_LOG,state-queue-lost"
		;;
	esac
}
# The words for the manifest's -wal and -shm that are not files, from a list such as "wal-folder shm-fifo" (each
# side, then its kind by its own lstat: folder, fifo, socket, symlink or other) that step 1's probe and step 2's
# state_side_not_a_file give, so the tail and the NEXT name which side and what is there, as the error line
# above and the report do (B13 round 27 P21, P119: "the -wal or -shm ... a folder or something else" named
# neither). Both, when both are not files: init's error names the first, and moving that one alone led to a
# second stop on the other. The generic words when the list is empty (an installed build that cannot say).
side_words() { # LIST: sets SIDE_NOUN, SIDE_IS ("is a folder, not a file") and SIDE_N (how many it names)
	local s k r sides="" roles="" kinds="" what="" same=1
	SIDE_N=0
	for s in $1; do
		k="${s#*-}"
		case "$k" in
		folder | fifo | socket | symlink) k="a $k" ;;
		*) k="something else" ;;
		esac
		case "$s" in
		wal-*) s="-wal" r="write-ahead log" ;;
		shm-*) s="-shm" r="shared-memory file" ;;
		*) continue ;;
		esac
		SIDE_N=$((SIDE_N + 1))
		[ -z "$what" ] || [ "$what" = "$k" ] || same=0
		sides="${sides:+$sides and the }$s" roles="${roles:+$roles and }its $r" kinds="${kinds:+$kinds and }$k" what="$k"
	done
	SIDE_NOUN="the $sides of agentsync's state file ($roles)"
	# two of one kind said once, in the plural: "are a folder and a folder" read as a slip (B13 round 28 I29)
	case "$SIDE_N/$same/$what" in
	0/*) SIDE_NOUN="the -wal or -shm of agentsync's state file" SIDE_IS="is a folder or something else that is not a file" ;;
	1/*/"something else") SIDE_IS="is not a regular file" ;;
	1/*) SIDE_IS="is $kinds, not a file" ;;
	*/1/"something else") SIDE_IS="are not regular files" ;;
	*/1/*) SIDE_IS="are both ${what#a }s, not files" ;;
	*) SIDE_IS="are $kinds, not files" ;;
	esac
}
# The friction section's sentence for the F<n> ids the Summary and the Installer section cite (B13 round 26 E4,
# E32), as setup_report says its own "the F<n> ids in the Summary are these numbers"; friction_text leaves it
# out when it reads an earlier report's section back.
F_IDS_SAID="The \`F<n>\` ids in the Summary and the Installer section are line numbers in this log, counting its first line as 1; each is cited with its line's time stamp, as written below."
STEP1_ERROR_RE='^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z [|] step 1 [|] error [|]'
friction_attempt_stopped() {
	local f
	f="$(friction_read_path)"
	[ -f "$f" ] || return 1
	LC_ALL=C awk -v mark="| step 1 | error | $PROMPT_STOPPED " -v gap="$NEW_SESSION_GAP" -v s1="$STEP1_ERROR_RE" "$FRICTION_AWK"'
		{ q = track($0) }
		NH { NH = 0; stopped = 0; ended = ""; next }
		/^Attempt:/ { stopped = 0; ended = ""; next }
		q { stopped = 0; ended = ""; next }
		/\| end \| finished[[:space:]]*$/ { ended = substr($0, 1, 20); next }
		ended != "" && $0 ~ s1 && secs($0) - secs(ended) > gap { stopped = 0; ended = ""; restate($0); next }
		# the remedy of the first reading only: the NEXT names the version of this installer once (B13 round 9 K18)
		index($0, mark) { stopped = 1; fx = $0; sub(/.* [|] /, "", fx); if (i = index(fx, "; or, if the first line of the prompt says ")) fx = substr(fx, 1, i - 1) }
		END { if (stopped) print fx; exit !stopped }' "$f" 2>/dev/null
}
# --report-only: close the friction log's current attempt with "<UTC> | end | finished", only when its last
# "Attempt:" has no end line yet (so a second --report-only adds none). No log or no attempt: nothing to close.
# The latest attempt is the one track() splits, as parse_friction does: a header-less attempt a stated step 1
# error opened (a git or Xcode stop of another session, after this one's header) is never closed, since the
# report says --report-only had no attempt to close, and an end line there was credited to the stopped
# session (B13 round 17 U33). An Attempt: line alone, or a stated line with no agent, opens none (G51).
friction_close_attempt() {
	local f
	f="$(friction_read_path)"
	[ -f "$f" ] || return 0
	LC_ALL=C awk -v gap="$NEW_SESSION_GAP" -v s1="$STEP1_ERROR_RE" "$FRICTION_AWK"'
		{ q = track($0) }
		NH { NH = 0; open = 1; ended = 0; hl = 0; next }
		/^Attempt:/ { open = 1; ended = 0; hl = 0; next }
		q { hl = 1; next }
		/\| end \| finished[[:space:]]*$/ { ended = 1 }
		END { exit !(open && !ended && !hl) }' "$f" || return 0
	if friction_append "$(date -u +%Y-%m-%dT%H:%M:%SZ) | end | finished"$'\n'; then
		printf 'friction log: attempt finished in %s\n' "$f"
	else
		printf 'warning: could not write the friction log %s\n' "$f" >&2
	fi
}
case "${1:-}" in
--log-start | --log | --log-end)
	if [ "${AGENTSYNC_INSTALL_DRY_RUN:-}" = "1" ]; then # the dry run changes nothing, the friction log included
		printf 'dry run: %s would write to the friction log %s; nothing is written\n' "$1" "$(friction_file)"
		exit 0
	fi
	rc=0
	friction_cmd "$@" || rc=$?
	exit "$rc"
	;;
esac

# A --source-local folder as a NEXT shows it: in double quotes, with \ " $ and ` escaped, as a person types a
# spaced name (B13 round 16 T35). A name %q writes as $'..' (a byte it cannot show) or one with a "!", which
# an interactive zsh expands inside double quotes, keeps the %q form. install.log's args= keeps %q. The $'..' form
# is written again under LC_ALL=C, exported in a subshell (a locale prefix on the builtin does nothing in bash
# 3.2): under UTF-8, bash 3.2 escapes one continuation byte of U+0085 or U+3000 and leaves the rest raw, so the
# word was no UTF-8 a copy keeps; in C every byte past ASCII is an octal escape (B13 round 45 ruling 193, C2944).
# WORD: printf %q's word, its $'..' form written again under LC_ALL=C as above; every other word (a plain one, a
# `\ ` one, an accent %q keeps raw) byte for byte. Every word this script writes or prints with %q goes through it:
# install.log's args= and source=, install.out's run line, SELF, a dry run's commands, and every re-run's words
# (B13 round 46 ruling 203, C3080 with C3089 and C3103: only the folder word was, so a wheel, a launcher, a
# checkout or a SOURCE holding U+3000 or U+0085 wrote a line that was no UTF-8). Not debug_path: both reports
# register its UTF-8 and C spellings from its own locale (C2671, C2716), which a C-only word would undo.
q_word() {
	local q
	q="$(printf '%q' "$1")"
	case "$q" in \$\'*) q="$(
		export LC_ALL=C
		printf '%q' "$1"
	)" ;; esac
	printf '%s' "$q"
}
shown_arg() {
	local q v="$1"
	q="$(q_word "$1")"
	case "$q$1" in
	\$\'* | *!*)
		printf '%s' "$q"
		;;
	*)
		v="${v//\\/\\\\}" v="${v//\"/\\\"}" v="${v//\$/\\\$}" v="${v//\`/\\\`}"
		printf '"%s"' "$v"
		;;
	esac
}
ORIG_ARGS=""  # every option given, for a re-run after a failure (install.log's args=); the option loop fills it
ORIG_SHOWN="" # the same as a NEXT shows it (shown_arg)
BASE_ARGS=""  # the same without --source-local FOLDER, for a re-run once the folders are in the config
ALL_ARGS=""   # every argument as given, for install.out; --source-local=F and --cwd=D as two words, for their redaction
for a in "$@"; do
	case "$a" in
	--source-local=*) ALL_ARGS="$ALL_ARGS --source-local $(q_word "${a#--source-local=}")" ;;
	--cwd=*) ALL_ARGS="$ALL_ARGS --cwd $(q_word "${a#--cwd=}")" ;; # its word kept whole beside a $'..' value (C1835)
	*) ALL_ARGS="$ALL_ARGS $(q_word "$a")" ;;
	esac
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/.." && pwd)"
# This script, for the commands NEXT and re-run lines name: ~/... under this home, as the README's approval
# rules write it (Bash(~/src/agent-context-sync/scripts/install.sh *)), else absolute. The ~ stays outside
# %q, which would write it as \~, a path that never expands (B13 round 4 Q7), and so does the slash after it:
# bash expands a ~ only before an unquoted /, and %q writes a name with a byte it finds unprintable (an accent
# under C, a curly apostrophe) as $'..', which would hold the slash (B13 round 5 F53).
SELF_FILE="$here/$(basename "${BASH_SOURCE[0]}")" # the file itself, which report_word reads
SELF="$SELF_FILE"
# shellcheck disable=SC2088 # the ~ is printed, for the reader's shell to expand
case "$SELF" in
"$HOME"/*) SELF='~/'"$(q_word "${SELF#"$HOME"/}")" ;;
*) SELF="$(q_word "$SELF")" ;;
esac

DRY_RUN=0
[ "${AGENTSYNC_INSTALL_DRY_RUN:-}" != "1" ] || DRY_RUN=1 # the dry run (see the header)
INSTALL_AGENT=0
NO_FOLDER=0 # --no-folder: the person answered the folder question with none (B13 round 44 ruling 178)
REBUILD=0
[ "${AGENTSYNC_REBUILD_LAUNCHER:-}" != "1" ] || REBUILD=1 # developer only: rebuild an up-to-date launcher (step 3)
REPORT=1
REPORT_ONLY=0
NO_REPORT_SEEN=0
DEBUG_RUN=0  # --debug: the run's settings on stderr (debug_line)
RUN_DIR=""   # --cwd DIR, entered after the option loop
STD_OPT=""   # the first of --timeout, --cwd, --debug and --non-interactive given, which --list-folders refuses
LIST_FOLDERS=0
LIST_OPT=""  # --all or --limit as given (never recorded: args=--list-folders stays); LIST_MAX is its value
LIST_MAX=""  # empty for the cap of 200, "all", or a whole number of 1 or more
LIST_ARG=""  # the same as a re-run of the list names it
LAUNCHER_SRC=""
SOURCE=""
SOURCE_KIND="-"
SOURCE_LOCALS=()
FOLDERS=()
BAD_FOLDERS=()
# The config as agentsync.paths.default_config_path reads AGENTSYNC_CONFIG: the blanks around it trimmed, a blank
# value the default, and a leading ~ or ~/ the home, so step 2 and a later bare `agentsync sync` name one file. A
# value still relative is made absolute after --cwd, and an install run refuses it (B13 round 43 C2534). The
# blanks are paths.CONFIG_BLANKS, the six ASCII ones (space, tab, LF, CR, VT, FF) written out here, never
# [[:space:]], whose set the locale decides, nor Python's str.strip() table, so no locale and no Unicode table
# decides which file step 2 and a bare sync read (B13 round 44 ruling 177, C2699 with C2729).
CONFIG_BLANKS=$' \t\n\r\v\f'
CONFIG="${AGENTSYNC_CONFIG:-}"
CONFIG="${CONFIG#"${CONFIG%%[!"$CONFIG_BLANKS"]*}"}"
CONFIG="${CONFIG%"${CONFIG##*[!"$CONFIG_BLANKS"]}"}"
[ -n "$CONFIG" ] || CONFIG="$HOME/agent-context/sources.toml"
case "$CONFIG" in
\~) CONFIG="$HOME" ;;
\~/*)
	CONFIG="${CONFIG#"~/"}"
	CONFIG="$HOME${CONFIG:+/$CONFIG}"
	;;
esac
APP_NAME="AgentSyncLauncher.app"
APP_DEST="$HOME/Applications/$APP_NAME"
# The uv installer, pinned to the uv version the three workflows use and to its SHA-256, so a changed or
# intercepted download is refused before it runs. A literal at column 0: scripts/download_hosts.py reads it.
# A bump changes the version here and in ci.yml, diagrams.yml and download-hosts.yml, and the hash with it.
UV_INSTALLER_URL="https://astral.sh/uv/0.12.17/install.sh"
# Single-quoted: a hex run like aa is no report word (tests/test_setup_report.py reads double-quoted strings).
UV_INSTALLER_SHA256='37b82230b28617c6c24fa52364fa28aa37f2aa40c114809a623f6b064a9730e5'
# Step 1's download of the uv installer, the dry run's line too. curl retries a timeout, so --max-time bounds one
# attempt and --retry-max-time all of them (proposed values, not measured). __AGENTSYNC_CURL (a test seam) is
# the program to run in place of /usr/bin/curl.
UV_CURL=("${__AGENTSYNC_CURL:-/usr/bin/curl}" -LsSf --connect-timeout 20 --max-time 120 --retry 3 --retry-max-time 300)
UV_INSTALL_LIMIT=900 # seconds for the uv installer itself, whose own downloads the flags above do not bound
# The limits of step 6 (the first sync) and of the two status runs, in seconds (see the header);
# __AGENTSYNC_FIRST_SYNC_LIMIT and __AGENTSYNC_STATUS_LIMIT are test seams.
FIRST_SYNC_LIMIT="${__AGENTSYNC_FIRST_SYNC_LIMIT:-3600}"
STATUS_LIMIT="${__AGENTSYNC_STATUS_LIMIT:-900}"
DITTO="${__AGENTSYNC_DITTO:-/usr/bin/ditto}" # the launcher's copy; __AGENTSYNC_DITTO is a test seam
PROMPT_TEXT='“agentsync-launcher” wants to access files managed by “<your sync app, e.g. OneDrive>”'
REPORT_PATH="${AGENTSYNC_SETUP_REPORT:-$HOME/agent-context/setup-report.md}"
# Test-only seams, never for a real Mac: AGENTSYNC_SIMULATE_LAUNCHD=1 replaces install-agent, the kickstart
# and the wait with "SIMULATED" lines (no plist, no launchctl write; the wait succeeds at once; the log and
# the report record "launchd: simulated"), for sandboxed runs of the setup prompt. AGENTSYNC_LAUNCHCTL (the
# launchctl to run, default /bin/launchctl), AGENTSYNC_WAIT_POLL_SECONDS (default 3),
# AGENTSYNC_PROGRESS_SECONDS (default 15), AGENTSYNC_LIST_TIMEOUT (default 90: seconds --list-folders waits
# on one provider folder while macOS asks) and AGENTSYNC_LIST_TOTAL_SECONDS (default 100: its cap across all
# providers, under a coding tool's 2-minute default command timeout) are for the stubbed tests.
SIMULATE=0
[ "${AGENTSYNC_SIMULATE_LAUNCHD:-}" != "1" ] || SIMULATE=1
LAUNCHCTL="${AGENTSYNC_LAUNCHCTL:-/bin/launchctl}"
WAIT_SECONDS="${AGENTSYNC_WAIT_SECONDS:-180}"
WAIT_POLL="${AGENTSYNC_WAIT_POLL_SECONDS:-3}"
REINSTALL_WAIT="${AGENTSYNC_REINSTALL_WAIT_SECONDS:-120}" # step 2's wait for a running background sync
LOCKF="/usr/bin/lockf"
# a progress line at least this often in step 2's wait, the helper builds and steps 5, 6 and 8
PROGRESS_SECONDS="${AGENTSYNC_PROGRESS_SECONDS:-15}"
LIST_TIMEOUT="${AGENTSYNC_LIST_TIMEOUT:-90}"
LIST_TOTAL="${AGENTSYNC_LIST_TOTAL_SECONDS:-100}"
POLL_LABEL="com.agentsync.poll"
RECONCILE_LABEL="com.agentsync.reconcile"
ISSUE_URL="https://github.com/renchris/agent-context-sync/issues/new?template=setup-report.yml" # setup_report.ISSUE_URL
ISSUE_LINK_PREFIX="issue link (review the report first): "
OUT_MAX_LINES=2000 # install.out keeps this many lines
TEE_PIDS=""        # the two tee processes copying this run's output to install.out
CAPTURE_TARGET=/dev/null # where they copy it: install.out, or nowhere for a run that keeps no copy
JSON_RUN=0 # 1: fd 9 and fd 8 are the caller's stdout and stderr, and the human output stays off them (start_capture)
JSON_OPEN=0 # 1 once start_capture has opened fd 9 and fd 8: on_exit then writes the run's one document (json_end)
JSON_REASON="" JSON_MESSAGE="" # a usage error's reason and words, for json_end
# The runs --json goes with, each by its option (json_goes_with): the folder list (D15) and --version (D17). Not
# --help while D16 is open: the tested header is the help contract (KISS K17). The error names what this holds.
JSON_WITH=" --list-folders --version "
LIST_NOTE="" # the folder list's note word, for reason_for_list (step_end sets it)
LIST_ROWS="" LIST_COUNT="" LIST_CUT=0 LIST_NEXT="" # what list_folders found, for json_end in a JSON run
# --json is read before the option loop, so a usage error that loop raises is JSON too; after -- a word is SOURCE
for a in "$@"; do
	case "$a" in
	--) break ;;
	--json) JSON_RUN=1 ;;
	esac
done
# agentsync prints no "next:" hints of its own under this installer: its NEXT line is the only instruction.
export AGENTSYNC_NO_NEXT_HINT=1
# uv installs the agentsync binary into ~/.local/bin, the path every guide and NEXT line names (KISS K02).
export UV_TOOL_BIN_DIR="$HOME/.local/bin"
AGENTSYNC=""
COMMIT="-"
COMMIT_TRIED=0 # read_commit ran: a "-" after it is git that could not read the checkout (commit_shown)
DIRTY="" # the SOURCE checkout's local-change fingerprint (tree_fingerprint), empty when clean or unknown
PARSED=0       # 1 once the arguments are read: from then on every exit writes the report and a NEXT line
NEXT_MSG=""    # the NEXT line the EXIT trap prints
REPORT_BY=""   # agentsync when write_report's report is the installed agentsync's (step1_report_note)
FAIL_NEXT=""   # the NEXT fail() writes in place of its own, set by a step that knows better (config_failed)
RERUN=""       # the command a stopped run names (default: this script with the same arguments)
EXITING=0      # 1 once on_exit runs: a signal then only sets SIG_RC (B13 round 21 Y16)
SIG_RC=""      # the exit code of a signal that came while on_exit ran (129, 130 or 143)
LAST_ERROR=""  # the last error message, for the shell report
USAGE_ERROR_REPORTED="" # the report's words for the next usage_error, when stderr's name a private folder
USAGE_NEXT=""           # the next usage_error's NEXT, when the fix is not the corrected command (B13 round 37 C1214)
BACK_WHY=""    # why write_bring_back wrote no bring-back.md, for its warning (B13 round 14 Q19)
BACK_UNREAD=0  # the kept patches write_bring_back could not read, for the NEXT (B13 round 14 Q20, Q29)
BACK_BRANCHES=0 # the local-work branches whose commits bring-back.md does not carry, for the NEXT (B13 round 21 Y23)
DOCTOR_LOG=""  # this run's doctor output, for the shell report
SYNC_OUT=""    # the first sync's stdout
LOOP_OUT=""    # the closing status's output (the loop's NEXT)
UV_TMP=""      # step 1's download folder, which on_exit removes
APP_STAGE=""   # install_app's folder beside APP_DEST: on_exit puts the old launcher back from it and removes it
LAUNCHER_OUT="" # step 3's build folder, which on_exit removes
END_LINE=""    # the provisional end line in install.log (set at the exit, before the report)
END_KEY=""     # " next=no-folder" on the end line of a run that ended on a no-folder NEXT (C3467)
REPORT_LINE="" # the report step's line, written before the end line (finish_setup_log)
ACTION_SHOWN=0 # the ACTION line is printed once

say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
debug_line() { # NAME VALUE: under --debug, one line on stderr (install.out keeps it), the home written as ~
	[ "$DEBUG_RUN" -eq 1 ] || return 0
	local v="$2" tilde='~'
	case "$HOME" in /?*) v="${v//"$HOME"/$tilde}" ;; esac
	printf 'debug: %s %s\n' "$1" "$v" >&2
}
# A path for debug_line in printf %q's one-line form, the home's own %q form written as ~: a newline in the
# working folder or the config path never starts a line no cut reads, and the cwd and the paths under it are
# spelled alike, so the report cuts a debug: source path under that cwd (B13 round 40 C1835), and every config path
# but the default wherever it lies (round 41 C2063; B13 round 42 C2238)
debug_path() { # PATH
	local v h tilde='~'
	v="$(printf '%q' "$1")" h="$(printf '%q' "$HOME")"
	case "$h" in /?*) case "$v" in "$h" | "$h"/*) v="$tilde${v#"$h"}" ;; esac ;; esac
	printf '%s' "$v"
}
fail() {
	local rc=$? # the failed command's status (every caller is `cmd || fail ...`)
	[ "$rc" -ne 0 ] || rc=1
	step_end failed "$rc"
	printf 'error: %s\n' "$*" >&2
	LAST_ERROR="$*"
	NEXT_MSG="${FAIL_NEXT:-fix the error above, then re-run: $SELF$RERUN_ARGS}"
	exit 1
}
usage_error() {
	# a JSON run before the parse is done has no fd 8 yet and keeps no install.out: its one line is the JSON one
	if [ "$JSON_RUN" -eq 1 ] && [ "$PARSED" -eq 0 ]; then
		json_error error usage "$*" >&2
	else
		printf 'usage error: %s (see --help)\n' "$*" >&2
	fi
	JSON_REASON=usage JSON_MESSAGE="$*"
	LAST_ERROR="usage error: ${USAGE_ERROR_REPORTED:-$*}"
	if [ "$PARSED" -eq 1 ]; then
		log_start
		NEXT_MSG="${USAGE_NEXT:-fix the usage error above (see $SELF --help), then run the corrected command}"
	fi
	exit 2
}
# The short help: the header's first section, up to its "-- end of help --" line; the full notes follow it.
show_help() { awk 'NR > 1 && /^# -- end of help --$/ { exit } NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; }
have_devtools() {
	local d
	d="$(/usr/bin/xcode-select -p 2>/dev/null || true)"
	[ -n "$d" ] && [ -d "$d" ]
}
# SHA-256 of stdin or of the files named, as `shasum -a 256` prints it: /sbin/sha256sum, a Mach-O, where it
# exists, else /usr/bin/shasum (an older macOS has only that). shasum is a perl #! script, and macOS 15.8.1
# keeps kernel memory for every #! exec until reboot (B13 round 23 A97). Both print the same digits.
sha256() {
	if [ -x /sbin/sha256sum ]; then /sbin/sha256sum "$@"; else /usr/bin/shasum -a 256 "$@"; fi
}
# The first 12 hex digits of the SHA-256 of `git diff HEAD` in the checkout $1: which local changes ran.
tree_fingerprint() {
	git_ro -C "$1" diff --no-ext-diff --no-color HEAD -- 2>/dev/null | sha256 | cut -c1-12
}
# "<sha12>" of the checkout $1, "<sha12> dirty <fingerprint>" with local changes; empty when git cannot say.
checkout_commit() {
	local c
	have_devtools || return 0
	c="$(git_ro -C "$1" rev-parse --short=12 HEAD 2>/dev/null || true)"
	[ -n "$c" ] || return 0
	if git_ro -C "$1" diff --quiet HEAD -- 2>/dev/null; then
		printf '%s' "$c"
	else
		printf '%s dirty %s' "$c" "$(tree_fingerprint "$1")"
	fi
}
# The commit of the checkout at $1 without running git (no developer tools: /usr/bin/git would offer to
# install them); empty when it cannot be read. A linked worktree too, as cli._checkout_head reads one: its .git
# file names the git folder, whose commondir holds the refs it shares (B13 round 36 C1103).
git_head_file() {
	local head ref gd="$1/.git" common
	if [ -f "$gd" ]; then
		head="$(cat "$gd" 2>/dev/null || true)"
		case "$head" in "gitdir: "*) gd="${head#gitdir: }" ;; *) return 0 ;; esac
		case "$gd" in /*) ;; *) gd="$1/$gd" ;; esac
	fi
	common="$gd"
	if [ -f "$gd/commondir" ]; then
		common="$(cat "$gd/commondir" 2>/dev/null || true)"
		case "$common" in /*) ;; *) common="$gd/$common" ;; esac
	fi
	head="$(cat "$gd/HEAD" 2>/dev/null || true)"
	case "$head" in
	"ref: "*)
		ref="${head#ref: }"
		if [ -f "$gd/$ref" ]; then
			head="$(cat "$gd/$ref")"
		elif [ -f "$common/$ref" ]; then
			head="$(cat "$common/$ref")"
		else
			head="$(awk -v r="$ref" '$2 == r { print $1; exit }' "$common/packed-refs" 2>/dev/null || true)"
		fi
		;;
	esac
	case "$head" in
	[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]*) printf '%s' "$head" | cut -c1-12 ;;
	esac
}
# Whether git refuses the checkout $1 as another user account's ("detected dubious ownership"): the reason the
# report gives beside a commit git could not read, which only the friction log named (B13 round 10 L29). Never
# the owning account. Its own call, not checkout_commit's, whose output read_commit and show_version parse; the
# text captured, not piped to grep, which pipefail would make git's status.
git_refuses_owner() { # DIR
	local e
	have_devtools || return 1
	e="$(LC_ALL=C git_ro -C "$1" rev-parse HEAD 2>&1 >/dev/null || true)"
	case "$e" in *"dubious ownership"*) return 0 ;; esac
	return 1
}
# COMMIT and DIRTY from the checkout $1; both stay as they are when git cannot say.
read_commit() {
	local c
	COMMIT_TRIED=1
	git_ro_resolve # here, so commit_shown's unread_reason, run in $( ) after it, has it too
	c="$(checkout_commit "$1")"
	case "$c" in
	"") ;;
	*" dirty "*)
		COMMIT="${c%% *}-dirty" # "-dirty" keeps a changed tree from ever matching the install stamp
		DIRTY="${c##* }"
		;;
	*) COMMIT="$c" ;;
	esac
}
# The one checkout --version and the shell report name by its path: `~/src/agent-context-sync`, printed when
# DIR is that folder as written or as pwd -P resolves both; nothing for any other, whose callers then name it in
# path-free words, as the agentsync report's `(git cannot read its .git)` does (B13 round 48 ruling 218, C3470;
# privacy: a checkout in a folder named with U+0085 printed that byte and the folder's name in a public report)
checkout_shown() { # DIR
	local std="$HOME/src/agent-context-sync" a b
	if [ "$1" = "$std" ] || [ "$1" = "$std/" ]; then
		# shellcheck disable=SC2088 # the ~ is printed
		printf '~/src/agent-context-sync'
		return 0
	fi
	a="$(cd "$1" 2>/dev/null && pwd -P)" || return 0
	b="$(cd "$std" 2>/dev/null && pwd -P)" || return 0
	# shellcheck disable=SC2088 # the ~ is printed
	[ -z "$a" ] || [ "$a" != "$b" ] || printf '~/src/agent-context-sync'
}
# Why the commit of the checkout $1 is unknown, from the folder alone (no run state, so --version and the
# report read it alike): git refuses it, git cannot read it, or, with no developer tools, git never ran and its
# .git/HEAD names no commit (B13 round 12 N75), the checkout named only as checkout_shown names it (C3470).
unread_reason() { # DIR
	local d
	d="$(checkout_shown "$1")"
	if git_refuses_owner "$1"; then
		printf 'git refuses %s.git: the folder belongs to another user account' "${d:-its }${d:+/}"
	elif have_devtools; then
		printf 'git cannot read %s.git' "${d:-its }${d:+/}"
	else
		printf 'no developer tools to run git, and its .git/HEAD names no commit'
	fi
}
# VERSION_COMMIT: the commit --version shows, "<sha12>", "<sha12> dirty <fingerprint>" or "unknown (<why>)";
# empty with no .git
version_commit() {
	VERSION_COMMIT=""
	[ -e "$repo/.git" ] || return 0
	git_ro_resolve
	VERSION_COMMIT="$(checkout_commit "$repo")"
	[ -n "$VERSION_COMMIT" ] || VERSION_COMMIT="$(git_head_file "$repo")"
	[ -n "$VERSION_COMMIT" ] || VERSION_COMMIT="unknown ($(unread_reason "$repo"))"
}
show_version() { # the compat line last: step 1 of the setup prompt reads the last line of its output
	version_commit
	case "$VERSION_COMMIT" in
	"") ;;
	*" dirty "*) say "source commit: $VERSION_COMMIT (local changes in this checkout; setup prompt step 1 keeps them on a local branch before it updates)" ;;
	*) say "source commit: $VERSION_COMMIT" ;;
	esac
	say "setup-prompt-compat $SETUP_PROMPT_COMPAT"
}
# --version --json: one line, {"version","sourceCommit","setupPromptCompat"}. version is the commit alone, null
# with no .git or one git could not read; sourceCommit is what the plain run shows (null with no .git).
show_version_json() {
	local v=null s=null
	version_commit
	if [ -n "$VERSION_COMMIT" ]; then
		s="$(json_str "$VERSION_COMMIT")"
		case "$VERSION_COMMIT" in "unknown ("*) ;; *) v="$(json_str "${VERSION_COMMIT%% *}")" ;; esac
	fi
	printf '{"version":%s,"sourceCommit":%s,"setupPromptCompat":%s}\n' "$v" "$s" "$SETUP_PROMPT_COMPAT"
}
# A signal's exit (128 + N), standing alone: "stopped by SIG<NAME> (signal N)", the phrase ocr._ended gives a
# converter that a signal stopped (B13 round 3 R81) and setup_report._closing_stopped gives a closing status; "exit
# N" for any other code. Where the words stand alone (never inside a caller's bracket), so a signal is named one way
# in this run's lines and the report (B13 round 31 ruling 58: C513, C515).
rc_signal_words() {
	local n=""
	case "$1" in 129 | 1[3-8][0-9] | 19[0-2]) n="$(kill -l "$(($1 - 128))" 2>/dev/null || true)" ;; esac
	if [ -n "$n" ]; then printf 'stopped by SIG%s (signal %s)' "${n#SIG}" "$(($1 - 128))"; else printf 'exit %s' "$1"; fi
}
# What an agentsync (or launchd) exit code means, for the messages, each inside its caller's bracket.
# A signal's exit (128 + N) that no line above names is `stopped by SIG<NAME>` alone, as 129 and 130 read: the
# callers put the code beside it, and rc_signal_words' `(signal N)` nested a bracket in theirs (`exit 137
# (stopped by SIGKILL (signal 9))`; B13 round 31 ruling 58, round 32 ruling 66: C655 with C661). A code no
# signal names stays `exit N`, never empty: setup-report's warn and the first sync's NEXT print no code of their
# own; a caller that prints the code beside it drops that repeat through rc_aside.
rc_meaning() {
	case "$1" in
	0) printf 'ok' ;;
	1) printf 'failed' ;;
	2) printf 'usage error' ;;
	3) printf 'the wait for the first background run ran out' ;;
	64) printf 'the launcher refused the job: its program is not the one it starts, or an option is wrong' ;;
	65) printf "the state file, manifest.sqlite, cannot be read: the person's to fix" ;; # B13 round 17 U55, U65; round 21 Y62: no bracket inside the callers' own
	71) printf "%s" "the launcher could not start agentsync: the Python it runs is missing or not executable, and a SPAWN_FAILED line in the job's error log names the program and the error; one 71 during a reinstall is expected, a 71 at every run means run ~/.local/bin/agentsync install-agent, which points the job at the Python agentsync now runs in, or install.sh again with --confirm-install-agent, not --report-only, which builds nothing" ;; # B13 round 19 W72; round 20 X44: no bracket inside the callers' own; round 21 Y35, Y46, Y56: the job's re-pin
	75) printf 'lock busy: another agentsync cycle is running' ;;
	77) printf 'sign-in required' ;;
	78) printf 'configuration invalid' ;;
	79) printf 'TCC pending: macOS is waiting for Allow' ;;
	80) printf "TCC denied: an earlier \"Don't Allow\"" ;;
	129) printf 'stopped by SIGHUP' ;;
	130) printf 'stopped by SIGINT' ;;
	143) printf 'stopped by SIGTERM, perhaps a tool timeout' ;; # no inner brackets: callers wrap it (B13 round 20 X7)
	*)
		local n=""
		case "$1" in 129 | 1[3-8][0-9] | 19[0-2]) n="$(kill -l "$(($1 - 128))" 2>/dev/null || true)" ;; esac
		if [ -n "$n" ]; then printf 'stopped by SIG%s' "${n#SIG}"; else printf 'exit %s' "$1"; fi
		;;
	esac
}
# rc_meaning beside the code its caller prints (`exit 137 (stopped by SIGKILL)`): " (<meaning>)", or nothing
# when rc_meaning would only repeat the code (`exit 170`, never `exit 170 (exit 170)`)
rc_aside() { # CODE
	local m
	m="$(rc_meaning "$1")"
	[ "$m" = "exit $1" ] || printf ' (%s)' "$m"
}
# The reason word of a --list-folders exit, from the branch that took it: its note word (step_end), never its rc,
# since list exit 3 is two reasons, rc_meaning's 3 is the wait running out and 4 has no line there. A branch that
# ended well has none. The note words stay as they are: this script and setup_report read them.
reason_for_list() { # NOTE_WORD
	case "$1" in
	denied) printf 'denied' ;;
	tcc-pending) printf 'tcc_pending' ;;
	not-signed-in) printf 'not_signed_in' ;;
	no-folders) printf 'no_folders' ;;
	unreadable) printf 'unreadable' ;; # B13 round 49 C3684
	esac
}
# VALUE as one JSON string, its quotes included and no newline: no jq or python3 before the install. Byte by byte
# in the C locale, so a byte above 127 stays as it is. Through ENVIRON, as a multi-line awk -v kills BSD awk.
json_str() { # VALUE
	JSON_VALUE="$1" LC_ALL=C awk 'BEGIN {
		v = ENVIRON["JSON_VALUE"]
		for (i = 1; i < 32; i++) esc[sprintf("%c", i)] = sprintf("\\u%04x", i)
		esc[sprintf("%c", 127)] = "\\u007f"
		esc["\\"] = "\\\\"
		esc["\""] = "\\\""
		n = length(v)
		for (i = 1; i <= n; i++) { c = substr(v, i, 1); out = out ((c in esc) ? esc[c] : c) }
		printf "\"%s\"", out
	}'
}
# One next step of a JSON document, the shape agentsync writes: {"command","argv"}, the command as a person
# types it and argv the words a program runs
json_step() { # COMMAND WORD...
	local c="$1" a="" w
	shift
	for w in "$@"; do a="${a:+$a,}$(json_str "$w")"; done
	printf '{"command":%s,"argv":[%s]}' "$(json_str "$c")" "$a"
}
# A JSON run's error as one line, as agentsync's clio.error_doc writes it; EXTRA is the keys after message
json_error() { # STATUS REASON MESSAGE [EXTRA]
	printf '{"status":%s,"reason":%s,"message":%s%s}\n' "$(json_str "$1")" "$(json_str "$2")" "$(json_str "$3")" "${4:-}"
}
# The folder list rows on stdin (synced_folders' rows: a mark, then the path, RS for a newline) as the JSON
# folder array's elements, each path escaped as json_str escapes a value: one awk for the whole list
list_rows_json() { # rows on stdin [TWINS: list_twins' file]
	# a row the list shows with a first mark also carries it as "mark" (B13 round 37 ruling 121)
	LC_ALL=C awk -v s="$SYNCED_MARK " -v i="$INSIDE_MARK " -v c="$CONTAINS_MARK " -v em="$ESCAPED_MARK" \
		-v km="$ESCAPED_KEPT_MARK" -v tm="$TWIN_MARK" -v tf="${1:-}" -v pz="$PAUSED_MARK " -v rt="$RETIRED_MARK " \
		-v ipz="$INSIDE_PAUSED_MARK " -v irt="$INSIDE_RETIRED_MARK " \
		"$LIST_ESC_AWK"'BEGIN {
		if (tf != "") while ((getline l < tf) > 0) twin[l] = 1
		for (k = 1; k < 32; k++) je[sprintf("%c", k)] = sprintf("\\u%04x", k)
		je[sprintf("%c", 127)] = "\\u007f"
		je["\\"] = "\\\\"
		je["\""] = "\\\""
	}
	{
		p = $0
		st = "listed"
		if (index(p, s) == 1) { st = "synced"; p = substr(p, length(s) + 1) }
		else if (index(p, i) == 1) { st = "inside_synced"; p = substr(p, length(i) + 1) }
		else if (index(p, c) == 1) { st = "contains_synced"; p = substr(p, length(c) + 1) }
		else if (index(p, pz) == 1) { st = "paused"; p = substr(p, length(pz) + 1) }
		else if (index(p, rt) == 1) { st = "retired"; p = substr(p, length(rt) + 1) }
		else if (index(p, ipz) == 1) { st = "inside_paused"; p = substr(p, length(ipz) + 1) }
		else if (index(p, irt) == 1) { st = "inside_retired"; p = substr(p, length(irt) + 1) }
		out = ""
		n = length(p)
		for (k = 1; k <= n; k++) {
			ch = substr(p, k, 1)
			if (ch == "\036") ch = "\n"
			out = out ((ch in je) ? je[ch] : ch)
		}
		# a held row, or one inside a held folder, is never offered: its escaped mark is the kept one (C3426)
		kp = (st == "synced" || st == "inside_synced" || st == "paused" || st == "retired" || st == "inside_paused" || st == "inside_retired")
		m = escd(p) ? (kp ? km : em) : ((p in twin) && !kp ? tm : "")
		printf "%s{\"path\":\"%s\",\"state\":\"%s\"%s}", (NR > 1 ? "," : ""), out, st, (m != "" ? ",\"mark\":\"" m "\"" : "")
	}'
}
# A JSON run's one document, at its exit (D15): the folder list on fd 9 when the list exits 0, else one error
# line on fd 8. Its reason is the list branch's (reason_for_list of its note word, with the folders it could
# list and the re-run), else the usage error's, a stop's, or failed. Nothing reaches stdout on an error.
json_end() { # RC
	local reason msg next="" step w page=null
	local list=("$SELF_FILE" --list-folders)
	for w in $LIST_ARG; do list+=("$w"); done
	step="$(json_step "$SELF --list-folders$LIST_ARG --json" "${list[@]}" --json)"
	if [ "$1" -eq 0 ] && [ -n "$LIST_COUNT" ]; then
		for w in $LIST_NEXT; do
			case "$w" in
			keep) w="$(json_step "$SELF" "$SELF_FILE")" ;;
			add) w="$(json_step "$SELF --source-local '<folder>'" "$SELF_FILE" --source-local "<folder>")" ;;
			esac
			next="${next:+$next,}$w"
		done
		[ "$LIST_CUT" -eq 0 ] ||
			page="$(json_step "$SELF --list-folders --all --json" "$SELF_FILE" --list-folders --all --json)"
		printf '{"folders":[%s],"total":%s,"pagination":{"next":%s},"next":[%s]}\n' \
			"$LIST_ROWS" "$LIST_COUNT" "$page" "$next" >&9
		return 0
	fi
	reason="$(reason_for_list "$LIST_NOTE")"
	if [ -n "$reason" ]; then
		json_error action_required "$reason" "$NEXT_MSG" ",\"next\":[$step],\"data\":{\"folders\":[$LIST_ROWS]}" >&8
		return 0
	fi
	msg="${LAST_ERROR:-$NEXT_MSG}"
	if [ -n "$JSON_REASON" ]; then
		reason="$JSON_REASON" msg="$JSON_MESSAGE"
	else
		case "$1" in 129 | 130 | 143) reason=canceled ;; *) reason=failed ;; esac
	fi
	json_error error "$reason" "$msg" >&8
}
# --json beside a run it does not go with is a usage error: OPTION is the run's own (install for an install run)
json_goes_with() { # OPTION
	[ "$JSON_RUN" -eq 1 ] || return 0
	case "$JSON_WITH" in *" $1 "*) return 0 ;; esac
	usage_error "--json works with${JSON_WITH% } only"
}
# with_timeout's watchdog, and start_pandoc_once's limit: kills PID once LIMIT seconds have passed. It waits
# on its sleep and ends it when killed itself: no sleep left to launchd (load root cause 2026-10-17 X11). It
# sleeps in 1 s slices while PID runs, because bash 3.2 holds a TERM that lands just before `wait` until the
# sleep ends, and drops one that lands in the child before its trap is set: one sleep of the whole limit then
# kept the caller silent for all of it (B13 round 16 T80, the CI timeout of --list-folders). A failed kill of a
# sleep already reaped is no error under set -e (T41, T79).
# At the limit it sends TERM, gives PID 15 s (agentsync's own stop of a build tool takes up to 10) and then KILLs
# it, PID alone, never its descendants, whose own stop agentsync runs (B13 Q73, C963), and exits 3 from then on,
# even when ended in its grace, so a command that swallowed the TERM is still reported stopped (B13 round 38
# C1494, makes worse True for a kill of the tree). Ended before its limit, it exits 0.
watchdog() { # LIMIT PID
	local s="" n="$1" fired=0 # slices, not a deadline on $SECONDS, which turns at whole seconds: never early
	trap 'kill "$s" 2>/dev/null || :; exit "$fired"' TERM
	while [ "$n" -gt 0 ] && kill -0 "$2" 2>/dev/null; do
		sleep 1 &
		s=$!
		wait "$s"
		s="" # reaped: the trap must not kill a pid the system may have given another process
		n=$((n - 1))
	done
	kill -0 "$2" 2>/dev/null || exit 0
	fired=3
	kill "$2" 2>/dev/null || exit 3
	n=15
	while [ "$n" -gt 0 ] && kill -0 "$2" 2>/dev/null; do
		sleep 1 &
		s=$!
		wait "$s"
		s=""
		n=$((n - 1))
	done
	! kill -0 "$2" 2>/dev/null || kill -KILL "$2" 2>/dev/null || :
	exit 3
}
# Run a command for at most $1 seconds, plus watchdog's grace for one that outlives a TERM (bash 3.2 and macOS
# have no timeout(1)); its status, 143 whenever its limit fired.
# The command's stderr is the caller's (through fd 4); this shell's own goes nowhere while it waits, since
# bash prints a job line ("line N: <pid> Terminated: 15 <the command>") for a child a signal killed, even one
# that died before the wait.
with_timeout() {
	local t="$1" pid wd rc=0
	shift
	{
		"$@" 2>&4 4>&- &
		pid=$!
		watchdog "$t" "$pid" >/dev/null 2>&1 4>&- &
		wd=$!
		wait "$pid" || rc=$?
		kill "$wd" || true
		wait "$wd" || [ $? -ne 3 ] || rc=143 # stopped at its limit, whatever it then exited with (C1494)
	} 4>&2 2>/dev/null
	return "$rc"
}
# Whether a run that ended RC after starting at T0 was stopped by its own LIMIT, not by a signal from outside:
# with_timeout's kill is 143, as an outside SIGTERM is, and comes only once the limit has passed.
at_limit() { [ "$1" -eq 143 ] && [ $((SECONDS - $2)) -ge "$3" ]; } # RC T0 LIMIT
limit_line() { printf '%s: stopped at its limit of %ss; %s status shows where it got to\n' "$1" "$2" "$AGENTSYNC" >&2; } # STEP LIMIT
# Run a command, printing "LABEL: still running, <N>s" every $PROGRESS_SECONDS while it runs (a coding tool
# may stop a command that prints nothing for a while); its exit status. A wait that may print nothing and
# is followed by this one (start_pandoc_once, before status) leaves the time of its last line, or of its
# start, in $PROGRESS_SINCE: the first interval here is counted from it, once, so the two are never silent
# for an interval each.
# One ticker child prints them: it checks every 0.2 s until $SECONDS turns over, then sleeps until 0.2 s before
# the second a line is due and checks every 0.2 s from there, so each line comes in the second a check every
# 0.2 s would print it, with a few sleeps a line instead of five a second (load root cause 2026-10-17 X11).
# WAIT_TICKER is its pid; on_exit ends it too.
PROGRESS_SINCE=""
WAIT_TICKER=""
WAIT_WATCHDOG="" # start_pandoc_once's limit, which on_exit ends too
# The command with_progress waits on and its label, while it waits: a signal ends this shell, never that
# command (an asynchronous command ignores SIGINT with job control off), so on_exit stops it (stop_waited).
WAIT_CHILD=""
WAIT_LABEL=""
with_progress() {
	local label="$1" pid rc=0 t0=$SECONDS last="${PROGRESS_SINCE:-$SECONDS}"
	PROGRESS_SINCE=""
	shift
	"$@" </dev/null &
	pid=$!
	WAIT_CHILD=$pid
	WAIT_LABEL=$label
	(
		s="" turned=0
		trap 'kill "$s" 2>/dev/null || :; exit 0' TERM
		while kill -0 "$pid" 2>/dev/null; do
			if [ $((SECONDS - last)) -ge "$PROGRESS_EVERY" ]; then
				last=$SECONDS
				say "$label: still running, $((SECONDS - t0))s"
			fi
			n=$SECONDS
			w=0.2
			[ "$turned" -eq 0 ] || [ $((last + PROGRESS_EVERY - n)) -lt 2 ] || w="$((last + PROGRESS_EVERY - n - 1)).8"
			sleep "$w" >/dev/null 2>&1 &
			s=$!
			wait "$s"
			s="" # reaped: the trap must not kill a pid the system may have given another process
			[ "$SECONDS" -eq "$n" ] || turned=1
		done
	) &
	WAIT_TICKER=$!
	wait "$pid" || rc=$?
	WAIT_CHILD=""
	kill "$WAIT_TICKER" 2>/dev/null || true
	wait "$WAIT_TICKER" 2>/dev/null || true
	WAIT_TICKER=""
	return "$rc"
}
# PID and every process under it, the deepest first: the waited command is a wrapper (with_timeout, a
# pipeline), and the tool it runs may sit two or three levels down.
proc_tree() { # PID
	local c
	for c in $(pgrep -P "$1" 2>/dev/null); do proc_tree "$c"; done
	printf '%s\n' "$1"
}
# Whether PID runs: a zombie, which kill -0 still finds, does not.
proc_alive() { # PID
	local s
	s="$(ps -o stat= -p "$1" 2>/dev/null)" || return 1
	case "$s" in '' | *Z*) return 1 ;; esac
}
# A stopped run's waited command: TERM to every process under it, then up to about 3 s for them to end. One
# still running is named in the NEXT, the deepest first, since the re-run then waits for its lock.
stop_waited() {
	local pids p n=15 left=""
	pids="$(proc_tree "$WAIT_CHILD")"
	WAIT_CHILD=""
	for p in $pids; do kill -TERM "$p" 2>/dev/null; done
	while :; do
		left=""
		for p in $pids; do
			if proc_alive "$p"; then
				left=$p
				break
			fi
		done
		[ -n "$left" ] && [ "$n" -gt 0 ] || break
		sleep 0.2
		n=$((n - 1))
	done
	[ -z "$left" ] || NEXT_MSG="${NEXT_MSG:+$NEXT_MSG; }$WAIT_LABEL (pid $left) may still be running, and the re-run waits for its lock"
}
# The stderr line of a run a signal stopped (code RC): SIGINT is a person who stopped waiting, so it says that
# and the facts, not an error; the report still reads LAST_ERROR.
stop_line() { # RC
	if [ "$1" -eq 130 ]; then
		printf 'Stopped waiting. install.sh received SIGINT%s.\n' "${STEP:+ in step $STEP}" >&2
	else
		printf 'error: %s\n' "$LAST_ERROR" >&2
	fi
}
# Print "LINE, still running, <N>s" every $PROGRESS_EVERY s until killed, for the command the caller runs in
# the foreground meanwhile (a stopped run still lets the one under way end before it exits, so a re-run never
# meets a second build in the same tree, or a second reinstall). A helper build's LINE names the helper
# ("helpers: building the speech helper"): the speech helper's first build takes minutes after the OCR and
# media lines said ready, and ends in "speech: off" while its models are not placed. TICKER is its pid;
# on_exit kills it too.
# The sleep holds no output open, so a killed ticker never keeps a reader of this run's output waiting, and
# the ticker waits on it and ends it when killed: no sleep left to launchd (load root cause 2026-10-17 X11).
TICKER=""
ticker() { # LINE
	local t0=$SECONDS s=""
	trap 'kill "$s" 2>/dev/null || :; exit 0' TERM
	while :; do
		sleep "$PROGRESS_EVERY" >/dev/null 2>&1 &
		s=$!
		wait "$s" || break
		s="" # reaped: the trap must not kill a pid the system may have given another process
		kill -0 "$$" 2>/dev/null || break
		say "$1, still running, $((SECONDS - t0))s"
	done
}

# A temp file, or a folder with -d, under $TMPDIR when it names a writable folder: macOS mktemp with no template
# ignores TMPDIR for its per-user folder, so a sandbox's TMPDIR held none of the files (B13 round 39 C1616). A
# TMPDIR that is missing or not writable keeps the bare mktemp, never /tmp and never -t, so a stale one is never
# fatal under set -e.
tmp_make() {
	if [ -n "${TMPDIR:-}" ] && [ -d "$TMPDIR" ] && [ -w "$TMPDIR" ]; then
		mktemp "$@" "${TMPDIR%/}/agentsync.XXXXXX" 2>/dev/null && return 0
	fi
	mktemp "$@"
}

# Run a command, or only print it in a dry run.
run() {
	local a
	if [ "$DRY_RUN" -eq 1 ]; then
		printf '[dry-run]'
		for a in "$@"; do printf ' %s' "$(q_word "$a")"; done # valid UTF-8 (B13 round 46 ruling 203)
		printf '\n'
		return 0
	fi
	"$@"
}

# Setup log (see the header): appended to, never printed; a log that cannot be written is ignored.
SETUP_LOG="$(env_log_path "${AGENTSYNC_SETUP_LOG:-}" "$HOME/agent-context/setup/install.log")" # C3468
# One clock read for the run id and its start time, so the Installer section shows one second for both
# (B13 round 13 O4): the start line used to be stamped later, after the commit read.
RUN_STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
RUN_ID="$RUN_STAMP-$$"
RUN_AT="${RUN_STAMP:0:4}-${RUN_STAMP:4:2}-${RUN_STAMP:6:2}T${RUN_STAMP:9:2}:${RUN_STAMP:11:2}:${RUN_STAMP:13:2}Z"
STEP=""
STEP_T0=0
STEP_AT=""
STARTED=0
utc_now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
SETUP_DIR="$(dirname "$SETUP_LOG")"
# a refused ~name setup log is not written to, and install.out stays in the default setup folder (C3468)
! log_refused "$SETUP_LOG" || SETUP_DIR="$HOME/agent-context/setup"
INSTALL_OUT="$SETUP_DIR/install.out"
# The setup directory 0700 and its install.log, friction.md and install.out 0600, also when an earlier run or
# the agent made them looser; only what this user owns (never $HOME itself, never through a symlink).
tighten_setup_modes() {
	local f
	if [ -d "$SETUP_DIR" ] && [ ! -L "$SETUP_DIR" ] && [ -O "$SETUP_DIR" ] && [ "$SETUP_DIR" != "$HOME" ]; then
		chmod 700 "$SETUP_DIR"
	fi
	for f in "$SETUP_LOG" "$(friction_file)" "$INSTALL_OUT"; do
		! log_refused "$f" || continue # B13 round 49 ruling 240 (C3635): never a refused ~name file's mode
		if [ -f "$f" ] && [ ! -L "$f" ] && [ -O "$f" ]; then chmod 600 "$f"; fi
	done
}
log_at() { # STAMP TEXT...: one line "<stamp> run=<id> <text>"; nothing in a dry run or under --report-only
	local stamp="$1"
	shift
	[ "$DRY_RUN" -eq 0 ] && [ "$REPORT_ONLY" -eq 0 ] || return 0
	! log_refused "$SETUP_LOG" || return 0
	[ ! -p "$SETUP_LOG" ] || return 0 # B13 round 49 ruling 240 (C3610, C3667): a FIFO would block the append
	(
		umask 077 # a created log directory (and ~/agent-context) is 0700, the log 0600
		mkdir -p "$SETUP_DIR" && printf '%s run=%s %s\n' "$stamp" "$RUN_ID" "$*" >>"$SETUP_LOG"
		tighten_setup_modes
	) 2>/dev/null || true
}
log_start() { # the run's "start" line, once
	local sim=""
	[ "$STARTED" -eq 0 ] || return 0
	STARTED=1
	[ "$SIMULATE" -eq 0 ] || sim=" launchd=simulated"
	log_at "$RUN_AT" "start install.sh compat=$SETUP_PROMPT_COMPAT commit=$COMMIT${DIRTY:+ tree=$DIRTY}" \
		"kind=$SOURCE_KIND" \
		"source=$(q_word "${SOURCE:--}")$sim args=${ORIG_ARGS# }"
}
# install.out (see the header): keep its last $OUT_MAX_LINES lines. Only while no tee writes to it (a tee holds
# the old file open, so its later lines would go to a replaced file).
trim_install_out() {
	[ -f "$INSTALL_OUT" ] && [ ! -L "$INSTALL_OUT" ] || return 0
	[ "$(wc -l <"$INSTALL_OUT" | tr -d ' ')" -gt "$OUT_MAX_LINES" ] || return 0
	(
		umask 077
		tail -n "$OUT_MAX_LINES" "$INSTALL_OUT" >"$INSTALL_OUT.$$.tmp" && mv -f "$INSTALL_OUT.$$.tmp" "$INSTALL_OUT"
	) 2>/dev/null || rm -f "$INSTALL_OUT.$$.tmp"
}
# Status 0: install.out is ready for this run's copy, its header written. Not in a dry run or for --report-only.
open_install_out() {
	[ "$DRY_RUN" -eq 0 ] && [ "$REPORT_ONLY" -eq 0 ] || return 1
	(
		umask 077
		mkdir -p "$SETUP_DIR" && touch "$INSTALL_OUT" && tighten_setup_modes
	) 2>/dev/null || return 1
	[ -f "$INSTALL_OUT" ] && [ ! -L "$INSTALL_OUT" ] && [ -w "$INSTALL_OUT" ] || return 1
	trim_install_out
	printf '# run=%s %s install.sh%s\n' "$RUN_ID" "$RUN_AT" "$ALL_ARGS" >>"$INSTALL_OUT" 2>/dev/null || return 1
}
# Copy stdout and stderr (each still to where it went) to install.out, from here to the exit. The tees
# ignore INT, TERM and HUP: a tool that stops the whole process group still gets the end of the run (its
# report and NEXT line), and they end when the run closes its output (stop_capture).
# They ignore PIPE and stay silent too, and a run with no copy has them as well (target /dev/null): when the
# reader goes (install.sh | head -1) a tee keeps reading and keeps its file, so this shell never meets a closed
# pipe, a started mutation finishes and the run exits with its real rc. This shell itself never ignores PIPE:
# every child would inherit that, and with stdout gone each say would fail under set -e.
# A JSON run keeps its document out of every copy: fd 9 and fd 8 are the caller's stdout and stderr (not fd 3,
# which uv_run takes), and the tees are handed /dev/null. Children inherit fd 8 and 9, and one that outlives the
# run holds the caller's pipe open, so JSON_RUN is only for a run whose children are bounded; the tees, which
# can outlive it by the 3 s of stop_capture or more, close both.
start_capture() {
	if [ "$JSON_RUN" -eq 1 ]; then
		exec 9>&1 8>&2 >/dev/null 2>/dev/null
		JSON_OPEN=1
	fi
	if open_install_out; then CAPTURE_TARGET="$INSTALL_OUT"; fi
	exec > >(
		trap '' INT TERM HUP PIPE
		exec tee -a "$CAPTURE_TARGET" 2>/dev/null 8>&- 9>&-
	)
	TEE_PIDS="$!"
	# the order matters: its stdout goes to the real stderr first, then its own stderr to /dev/null
	exec 2> >(
		trap '' INT TERM HUP PIPE
		exec tee -a "$CAPTURE_TARGET" >&2 2>/dev/null 8>&- 9>&-
	)
	TEE_PIDS="$TEE_PIDS $!"
}
# At the exit: close this run's output, give the tees up to 3 s to copy the rest (a process this run started
# and left running, such as a stopped first sync, may hold the output open longer), then trim install.out.
stop_capture() {
	local p n=0 alive
	[ -n "$TEE_PIDS" ] || return 0
	exec >/dev/null 2>&1
	while [ "$n" -lt 30 ]; do
		alive=0
		for p in $TEE_PIDS; do
			! kill -0 "$p" 2>/dev/null || alive=1
		done
		[ "$alive" -eq 1 ] || break
		sleep 0.1
		n=$((n + 1))
	done
	[ "$alive" -eq 1 ] || [ "$CAPTURE_TARGET" = /dev/null ] || trim_install_out
}
step_start() {
	STEP="$1"
	STEP_T0=$SECONDS
	STEP_AT="$(utc_now)"
}
step_end() { # RESULT [RC] [NOTE]: close the open step (done | skipped | failed)
	local text
	[ -n "$STEP" ] || return 0
	text="step=$STEP seconds=$((SECONDS - STEP_T0)) rc=${2:-0} result=$1${3:+ note=$3}"
	[ "$STEP" != list-folders ] || LIST_NOTE="${3%% *}"
	# the closing status a signal stopped, which the run's exit does not show (B13 round 27 P14)
	[ "$STEP" != report ] || [ -z "${LOOP_STOPPED:-}" ] || text="$text closing_status=$LOOP_STOPPED"
	if [ "$STEP" = "report" ] && [ -n "$END_LINE" ]; then
		REPORT_LINE="$STEP_AT run=$RUN_ID $text" # finish_setup_log puts it before the end line
	else
		log_at "$STEP_AT" "$text"
	fi
	STEP=""
}
# After the report (see "Setup log" in the header): replace the provisional end line, when it is still the
# log's last line, with the report step's line and the final end line; else append the report step's line.
finish_setup_log() { # RC
	[ -n "$REPORT_LINE" ] && [ "$DRY_RUN" -eq 0 ] && [ "$REPORT_ONLY" -eq 0 ] || return 0
	! log_refused "$SETUP_LOG" || return 0
	[ ! -p "$SETUP_LOG" ] || return 0 # B13 round 49 ruling 240 (C3610): a FIFO blocked every run after its report
	(
		umask 077
		if [ -f "$SETUP_LOG" ] && [ ! -L "$SETUP_LOG" ] && [ "$(tail -n 1 "$SETUP_LOG")" = "$END_LINE" ]; then
			{
				sed '$d' "$SETUP_LOG"
				printf '%s\n' "$REPORT_LINE" "$(utc_now) run=$RUN_ID end rc=$1 seconds=$SECONDS$END_KEY"
			} >"$SETUP_LOG.$$.tmp" && mv -f "$SETUP_LOG.$$.tmp" "$SETUP_LOG"
		else
			printf '%s\n' "$REPORT_LINE" >>"$SETUP_LOG"
		fi
		tighten_setup_modes
	) 2>/dev/null || rm -f "$SETUP_LOG.$$.tmp"
	REPORT_LINE=""
}

# ------------------------------------------------------------------------------------------------ report
# The agentsync that can write the report: this run's, else one a previous install left.
report_agentsync() {
	local d
	if [ -n "$AGENTSYNC" ] && [ -x "$AGENTSYNC" ]; then
		printf '%s' "$AGENTSYNC"
		return 0
	fi
	for d in "${UV_TOOL_BIN_DIR:-}" "${XDG_BIN_HOME:-}" "$HOME/.local/bin"; do
		if [ -n "$d" ] && [ -x "$d/agentsync" ]; then
			printf '%s' "$d/agentsync"
			return 0
		fi
	done
}
# TOKEN: whether a part of the full name is a two-letter name to register alone: a capital first (a particle
# such as "de" names no one), no word of setup_report._SHORT_WORDS in any case, and no _SHORT_CAPS abbreviation
# written in upper case ("Ai" is a name, "AI" is not).
short_name() {
	local low
	case "$1" in
	[[:upper:]][[:alpha:]]) ;;
	*) return 1 ;;
	esac
	low="$(printf '%s' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
	case "$low" in
	am | an | as | at | be | by | do | go | he | hi | if | in | is | it | me | my | no | of | ok | on | or | so | to | up | us | we | cc | co | re | dr | jr | mr | ms | sr) return 1 ;;
	esac
	case "$1" in
	[[:upper:]][[:upper:]])
		case "$low" in
		ad | ai | ca | ci | db | eu | gb | hr | id | io | ip | kb | mb | os | ou | pc | pm | pr | qa | rc | tb | tz | uk | ui | uv | ux | vm | vs | ii | iv | vi) return 1 ;;
		esac
		;;
	esac
}
# WORD (lower case): whether a full name's parts run together spell a word the report prints,
# setup_report._JOINED_WORDS (a test keeps them equal): name_forms then registers that join with a CamelCase
# boundary only ("HoMe"), never as the word in one case ("home", "HOME"; B13 round 4 Q72).
joined_word() {
	case "$1" in
	above | added | adds | after | again | agent | alias | allow | alone | alpha | also | back | bare | before | below | beyond | budget | build | built | bytes | canary | cannot | case | change | check | class | click | clicks | client | cloud | code | column | commit | config | copy | could | count | counts | cycle | data | detail | differ | docs | doctor | does | domain | done | draft | each | edit | else | email | empty | ended | ends | engine | entry | error | event | events | every | exists | exit | exited | fail | failed | fails | field | fields | file | files | first | fixed | folder | form | found | from | full | fully | gave | github | gives | gone | graph | group | hash | have | head | header | held | helper | here | holds | home | host | human | image | inbox | inside | into | issue | item | items | itself | keeps | kept | kind | kinds | label | last | later | latest | layer | leaves | left | legacy | letter | like | limit | line | lines | link | list | listed | live | loaded | local | logged | login | logs | long | looked | loop | lower | made | main | many | media | mirror | mode | module | more | most | name | named | names | never | newest | next | none | note | number | older | once | ones | online | only | open | option | order | origin | other | output | over | page | pages | part | parts | past | path | paths | person | policy | prints | probe | prompt | proxy | purge | queue | queued | read | reads | ready | real | reason | record | report | reread | result | round | rows | rule | runs | same | says | scan | second | select | serial | setup | shape | shell | short | shown | shows | signal | since | source | stable | stage | start | starts | state | stated | status | step | steps | still | stub | such | suffix | sync | synced | table | text | than | that | their | them | then | there | these | they | this | those | time | turns | type | types | under | used | user | value | values | wait | waits | walk | warn | were | what | when | where | which | whole | whose | with | word | words | worked | would | write | writes | wrote) return 0 ;;
	esac
	return 1
}
# WORD (lower case): joined_word, or a lower-case word of 3 or more letters on one of this script's lines that is
# not a comment: the text the shell report prints, read when first asked, as setup_report.report_words reads
# its string literals (B13 round 5 F93: a word left off was over-redacted, which gives a joined name back; a
# comment's example, "janedoe", is no word of the report). name_forms reads it, and so does fallback_redaction's
# private-only rule; the organisation rule reads context_org_word (B13 round 6 G46).
REPORT_WORDS=""
report_word() {
	joined_word "$1" && return 0
	# a URL or this repository's locator names its owner, a login run together: never a report word. Only
	# printed text counts, as setup_report.report_words reads only string literals: double-quoted strings with
	# their expansions removed, and the single-quoted format of a printf or say. A code word (a variable, a
	# case label, an awk or Python name) is no report word, so an organisation named so is cut out of a longer
	# word and makes no private-only report, as in the Python report (B13 round 17 U4, U94). Each line is read
	# by a shell lexer (outside, inside "...", inside '...', and the depth of $( ), so the quotes of a string
	# nested in $( ... ) pair with each other, never with the quotes around it (B13 round 18 V85: the text
	# between two strings read as one gave echo, dev, null, gap, index). A single-quoted program other than a
	# printf or say format gives its own double-quoted strings and a sed s/// replacement ("designated
	# requirement:"), never an awk # comment (token). The word of a "${v:-word}" or "${v:+word}" is printed text too.
	[ -n "$REPORT_WORDS" ] || REPORT_WORDS=" $(LC_ALL=C awk '
		function words(t,    n, a, i) {
			gsub(/\$\([^)]*\)|\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*/, " ", t)
			n = split(t, a, /[^A-Za-z]+/)
			for (i = 1; i <= n; i++) if (a[i] ~ /^[a-z][a-z][a-z]+$/) w[a[i]] = 1
		}
		function prog(t, before,    q, c, i, n, s) {
			if (before ~ /(printf|say)[ \t]+$/) { words(t); return }
			n = length(t)
			for (i = 1; i <= n; i++) {
				c = substr(t, i, 1)
				if (c == "\"") {
					s = ""
					for (i++; i <= n && (c = substr(t, i, 1)) != "\""; i++) { if (c == "\\") { s = s c substr(t, i + 1, 1); i++ } else s = s c }
					words(s)
					continue
				}
				if (c == "#" && (i == 1 || substr(t, i - 1, 1) ~ /[ \t{;]/)) { t = substr(t, 1, i - 1); break }
			}
			q = t
			while (match(q, /(^|[^A-Za-z0-9_])s\/([^\/\\]|\\.)*\/([^\/\\]|\\.)*\//)) {
				s = substr(q, RSTART, RLENGTH); q = substr(q, RSTART + RLENGTH)
				sub(/^[^s]*s\/([^\/\\]|\\.)*\//, "", s); sub(/\/$/, "", s); words(s)
			}
		}
		/^[[:space:]]*#/ { next }
		{
			line = $0
			gsub(/[A-Za-z]+:\/\/[^ \t"\047]*|github\.com[:\/][^ \t"\047]*/, " ", line)
			n = length(line); buf = ""; d = 0; stk[0] = "o"
			for (i = 1; i <= n; i++) {
				c = substr(line, i, 1); top = stk[d]
				if (top == "d") { # inside "...": its text, a nested $( ) aside
					if (c == "\\") { buf = buf c substr(line, i + 1, 1); i++; continue }
					if (c == "\"") { words(buf); buf = ""; d--; continue }
					if (c == "$" && substr(line, i + 1, 1) == "(") { words(buf); buf = ""; stk[++d] = "c"; i++; continue }
					# ${v:-word} or ${v:+word} prints its word (B13 round 18: "not found (builtin patterns only)")
					if (c == "$" && substr(line, i + 1, 1) == "{" && (j = index(substr(line, i), "}"))) {
						x = substr(line, i + 2, j - 3); i += j - 1
						buf = buf " " (match(x, /^[A-Za-z_][A-Za-z0-9_]*:?[-+]/) ? substr(x, RLENGTH + 1) : "") " "
						continue
					}
					if (c == "$" && substr(line, i + 1, 1) ~ /[A-Za-z_0-9@#?*!-]/) { i++; while (substr(line, i + 1, 1) ~ /[A-Za-z0-9_]/) i++; buf = buf " "; continue }
					buf = buf c
					continue
				}
				if (c == "\\") { i++; continue }
				if (c == "#" && (i == 1 || substr(line, i - 1, 1) ~ /[ \t;]/)) break
				if (c == "\"") { stk[++d] = "d"; buf = ""; continue }
				if (c == "\047") {
					j = index(substr(line, i + 1), "\047")
					if (!j) { prog(substr(line, i + 1), substr(line, 1, i - 1)); break }
					prog(substr(line, i + 1, j - 1), substr(line, 1, i - 1)); i += j
					continue
				}
				if (c == "$" && substr(line, i + 1, 1) == "(") { stk[++d] = "c"; i++; continue }
				if (c == "(" && top == "c") { stk[++d] = "c"; continue }
				if (c == ")" && top == "c") d--
			}
		}
		END { for (k in w) printf "%s ", k }' "$SELF_FILE" 2>/dev/null || true) "
	case "$REPORT_WORDS" in *" $1 "*) return 0 ;; esac
	return 1
}
# WORD (lower case): a word the report prints from a command's or the agent's output, which no scan of this
# script's printed text sees: uname -m's arm, profiles status's enrolled, via, dep and enrollment, the embedded
# doctor lines' env, info and resolves, the PAC sentence's words, the agent's name (its product words, which the
# Python report reads as report words: B13 round 21 Y72, an organisation Codex). setup_report._OUTPUT_WORDS (a
# test keeps them equal). It decides only the private-only rule, never how a value is matched (B13 round 18 V84,
# V86: an organisation Arm cut "arm64" to "<org-1>64" and the report still offered the public issue link).
output_word() {
	case "$1" in
	arm | auto | claude | codex | copilot | cursor | dep | enrolled | enrollment | env | evaluate | gemini) return 0 ;;
	info | launchagent | microsoft | pac | reachable | resolves | returns | unsupported | via) return 0 ;;
	esac
	return 1
}
# WORD (lower case, two letters): a two-letter word either report prints, in any case, which report_word never
# sees (three letters or more): setup_report._TWO_LETTER_WORDS (a test keeps them equal, and fails when either
# report prints one that is not here). A hold's reason or owner of two letters that is one ("IT") is cut where
# the report says it ("it"), so the report is private only (B13 round 26 E72); "HR" is no such word.
two_letter_word() {
	case "$1" in
	ad | ai | an | as | at | be | bf | bv | by | bz | ca | cd | cf | cr | cs | db | dd | df | do | ds | dt | en | eq | fa | fc | ff | fm | gb | gc | gh | go | gp) return 0 ;;
	gz | id | if | im | in | is | it | js | kt | lc | ld | le | ls | mb | md | me | ml | mp | ms | mv | my | nf | no | np | nr | oe | of | ok | on | or | os | ou | ps) return 0 ;;
	py | rb | rc | rd | re | rm | ro | rw | rx | sh | sm | so | sw | sz | ta | to | tr | ts | tz | up | us | uv | vb | vn | wc | we | wx | xm | xz | ya | za) return 0 ;;
	esac
	return 1
}
# WORD (lower case): a generic word a one-word organisation is registered for only in each entry's own name and
# its domains, never in the report's sentences: setup_report._CONTEXT_ORG_WORDS (a test keeps them equal). Any
# other one-word organisation, a report word or not, is replaced everywhere; a report word then makes the report
# private only (B13 round 6 G46: a tenant named like any word of this script printed bare in a sentence).
context_org_word() {
	case "$1" in
	data | docs | domain | files | folder | group | home | issue | link | links | report | shared | sync | team | work) return 0 ;;
	esac
	return 1
}
# A folder name every OneDrive or Google Drive has: CUT_DRIVE, the generated block's setup_report._GENERIC_FOLDERS. A
# configured one is still redacted, as the Python report does, but only as a whole word.
generic_folder() {
	case "$1" in "" | *"|"*) return 1 ;; esac
	case "|$CUT_DRIVE|" in *"|$1|"*) return 0 ;; esac
	return 1
}
# WORD (lower case): a folder below the home folder that names no project: setup_report._GENERIC_HOME_DIRS (a test
# keeps them equal). project_values skips it at the front of a path (B13 round 18 V46).
generic_home_dir() {
	case "$1" in
	applications | code | desktop | dev | development | documents | downloads | git | library | projects) return 0 ;;
	repos | sites | source | src | work | workspace) return 0 ;;
	esac
	return 1
}
# The values both reports cut by, generated from src/agentsync/report_cuts.py and held to it byte for byte (B13
# round 39 ruling 133): agentsync's own verbs, longest first, which redact_stream holds whole after `agentsync `
# (C1425); the generic folders (CUT_DRIVE, generic_folder's words) and the agent words (agent_words_name's); the
# provider folder the path cuts keep after CloudStorage (CUT_PROVIDER_KEPT, C1626, C1634); the separator class;
# every format character safe_shown drops (CUT_CF, C1628, C1672); and bash 3.2's octal bytes. Generated in the
# checkout, never read from the installed agentsync, which may be older (C1655). One group, for shellcheck: the
# table holds values only some readers take (CUT_DOMAINS and CUT_Q32_OCTAL, which no shell code reads, name its
# parts; the CUT_HEADS_* rows, CUT_REFUSED_HEADS, CUT_APPS and CUT_FREE_*, B13 round 40 ruling 137, are the argument
# forms typed_note_cut reads a path after, and CUT_SEP every shell splitter's class, C1890 with C1837).
# shellcheck disable=SC2034
{
# BEGIN report_cuts
# Generated by agentsync.report_cuts.shell_block() (B13 round 39 ruling 133, round 40 ruling
# 137): the values and argument forms both reports cut by, held byte for byte to the generator
# by a test. Change src/agentsync/report_cuts.py, never this block.
AGENTSYNC_VERBS='accept-deletions|compact-history|uninstall-agent|exclude-empty|install-agent|install-skill|refresh-queue|curate-queue|setup-report|materialise|add-source|checkpoint|it-request|reconcile|discover|offboard|migrate|curate|doctor|logout|policy|status|whoami|adopt|graph|login|purge|help|hold|init|lint|sync'
CUT_DRIVE='Apps|Attachments|Desktop|Documents|Downloads|Microsoft Copilot Chat Files|Microsoft Teams Chat Files|Music|My Drive|Notebooks|Personal Vault|Pictures|Recordings|Shared|Shared Documents|Shared drives|Videos'
CUT_AGENT='claude|codex|copilot|cursor|gemini|github'
CUT_APPS='Box|Dropbox|Egnyte|GoogleDrive|OneDrive'
CUT_DOMAINS='business|personal|work'
CUT_PROVIDER_KEPT='^(Box(-SharedLibraries)?(-(<[a-z]+(-[0-9]+)?>)+|-([Bb][Uu][Ss][Ii][Nn][Ee][Ss][Ss]|[Pp][Ee][Rr][Ss][Oo][Nn][Aa][Ll]|[Ww][Oo][Rr][Kk]|[Bb][Oo][Xx]))?|Dropbox(-SharedLibraries)?(-(<[a-z]+(-[0-9]+)?>)+|-([Bb][Uu][Ss][Ii][Nn][Ee][Ss][Ss]|[Pp][Ee][Rr][Ss][Oo][Nn][Aa][Ll]|[Ww][Oo][Rr][Kk]|[Dd][Rr][Oo][Pp][Bb][Oo][Xx]))?|Egnyte(-SharedLibraries)?(-(<[a-z]+(-[0-9]+)?>)+|-([Bb][Uu][Ss][Ii][Nn][Ee][Ss][Ss]|[Pp][Ee][Rr][Ss][Oo][Nn][Aa][Ll]|[Ww][Oo][Rr][Kk]|[Ee][Gg][Nn][Yy][Tt][Ee]))?|GoogleDrive(-SharedLibraries)?(-(<[a-z]+(-[0-9]+)?>)+|-([Bb][Uu][Ss][Ii][Nn][Ee][Ss][Ss]|[Pp][Ee][Rr][Ss][Oo][Nn][Aa][Ll]|[Ww][Oo][Rr][Kk]|[Gg][Oo][Oo][Gg][Ll][Ee][Dd][Rr][Ii][Vv][Ee]))?|OneDrive(-SharedLibraries)?(-(<[a-z]+(-[0-9]+)?>)+|-([Bb][Uu][Ss][Ii][Nn][Ee][Ss][Ss]|[Pp][Ee][Rr][Ss][Oo][Nn][Aa][Ll]|[Ww][Oo][Rr][Kk]|[Oo][Nn][Ee][Dd][Rr][Ii][Vv][Ee]))?)$'
CUT_SEP='[ \t_\\\001-\010\013-\014\016-\037\177-]'
CUT_SEP_ERE='([ \t_\\\001-\010\013-\014\016-\037\177-]|\302\240|\341\232\200|\342\200[\200-\212]|\342\200\257|\342\201\237|\343\200\200)'
CUT_CF='\302\255|\330\200|\330\201|\330\202|\330\203|\330\204|\330\205|\330\234|\333\235|\334\217|\340\242\220|\340\242\221|\340\243\242|\341\240\216|\342\200\213|\342\200\214|\342\200\215|\342\200\216|\342\200\217|\342\200\252|\342\200\253|\342\200\254|\342\200\255|\342\200\256|\342\201\240|\342\201\241|\342\201\242|\342\201\243|\342\201\244|\342\201\246|\342\201\247|\342\201\250|\342\201\251|\342\201\252|\342\201\253|\342\201\254|\342\201\255|\342\201\256|\342\201\257|\357\273\277|\357\277\271|\357\277\272|\357\277\273|\360\221\202\275|\360\221\203\215|\360\223\220\260|\360\223\220\261|\360\223\220\262|\360\223\220\263|\360\223\220\264|\360\223\220\265|\360\223\220\266|\360\223\220\267|\360\223\220\270|\360\223\220\271|\360\223\220\272|\360\223\220\273|\360\223\220\274|\360\223\220\275|\360\223\220\276|\360\223\220\277|\360\233\262\240|\360\233\262\241|\360\233\262\242|\360\233\262\243|\360\235\205\263|\360\235\205\264|\360\235\205\265|\360\235\205\266|\360\235\205\267|\360\235\205\270|\360\235\205\271|\360\235\205\272|\363\240\200\201|\363\240\200\240|\363\240\200\241|\363\240\200\242|\363\240\200\243|\363\240\200\244|\363\240\200\245|\363\240\200\246|\363\240\200\247|\363\240\200\250|\363\240\200\251|\363\240\200\252|\363\240\200\253|\363\240\200\254|\363\240\200\255|\363\240\200\256|\363\240\200\257|\363\240\200\260|\363\240\200\261|\363\240\200\262|\363\240\200\263|\363\240\200\264|\363\240\200\265|\363\240\200\266|\363\240\200\267|\363\240\200\270|\363\240\200\271|\363\240\200\272|\363\240\200\273|\363\240\200\274|\363\240\200\275|\363\240\200\276|\363\240\200\277|\363\240\201\200|\363\240\201\201|\363\240\201\202|\363\240\201\203|\363\240\201\204|\363\240\201\205|\363\240\201\206|\363\240\201\207|\363\240\201\210|\363\240\201\211|\363\240\201\212|\363\240\201\213|\363\240\201\214|\363\240\201\215|\363\240\201\216|\363\240\201\217|\363\240\201\220|\363\240\201\221|\363\240\201\222|\363\240\201\223|\363\240\201\224|\363\240\201\225|\363\240\201\226|\363\240\201\227|\363\240\201\230|\363\240\201\231|\363\240\201\232|\363\240\201\233|\363\240\201\234|\363\240\201\235|\363\240\201\236|\363\240\201\237|\363\240\201\240|\363\240\201\241|\363\240\201\242|\363\240\201\243|\363\240\201\244|\363\240\201\245|\363\240\201\246|\363\240\201\247|\363\240\201\250|\363\240\201\251|\363\240\201\252|\363\240\201\253|\363\240\201\254|\363\240\201\255|\363\240\201\256|\363\240\201\257|\363\240\201\260|\363\240\201\261|\363\240\201\262|\363\240\201\263|\363\240\201\264|\363\240\201\265|\363\240\201\266|\363\240\201\267|\363\240\201\270|\363\240\201\271|\363\240\201\272|\363\240\201\273|\363\240\201\274|\363\240\201\275|\363\240\201\276|\363\240\201\277'
CUT_Q32_OCTAL='[\200-\237\255]'
CUT_HEADS_PROVIDER='--source-local |--source-local=|is not an existing folder: '
CUT_HEADS_FIRST_UNKNOWN='add-source '
CUT_HEADS_CWD='--cwd |--cwd=|debug: cwd '
CUT_HEADS_CWD_NAME='--cwd is not a folder this run can enter: '
CUT_HEADS_UNDER_CWD='debug: source '
CUT_HEADS_CONFIG='debug: config '
CUT_DEL_ESCAPED='\u007F|\u007f'
# shellcheck disable=SC2088
CUT_FREE_HEAD='~/Library/CloudStorage/'
CUT_FREE_END='[\040\011\042\047\140]'
CUT_FREE_TRAIL=')]}.,;:'
CUT_FREE_CUT_TRAIL=')]}.,;: 	'
CUT_FREE_PART_STOP='[\042\047\140\012]|[)]:|, stored as | [|] | \302\267 '
CUT_FREE_PATH_START='[\040\011](~/|/)'
CUT_CWD_USAGE='needs a folder, got the option|needs a folder'
CUT_SOURCE_LOCAL_KEPT='for each) or its [[source]] block is put back|leaves it so: setting a folder to live is|keeps whatever that config syncs|leaves it so too|per folder)|only adds'
# shellcheck disable=SC2088
CUT_CONFIG_DEFAULT='~/agent-context/sources.toml'
CUT_TOML_BREAKS='\302\205|\342\200\250|\342\200\251'
CUT_TOML_BREAKS_ESCAPED='\u0085|\u2028|\u2029'
CUT_TILDE_QUANTITY_WORDS='a|an|dozen|eight|eighteen|eighty|eleven|few|fifteen|fifty|five|forty|four|fourteen|half|hundred|million|nine|nineteen|ninety|one|seven|seventeen|seventy|several|six|sixteen|sixty|ten|thirteen|thirty|thousand|three|twelve|twenty|two|zero'
CUT_REFUSED_HEADS="this is a row step 1 marked |step 1 shows this folder's name |its name is step 1's escaped form |this is how step 1 shows a folder "
# END report_cuts
}
# _cut_path's other word sets, as an awk reads them through ENVIRON (BSD awk takes no newline in -v):
# setup_report's _PATH_COMPONENTS and _GENERIC_HOME_DIRS (generic_home_dir's), a test keeping each equal;
# typed_note_cut and report_recut read them with CUT_DRIVE (B13 round 32 C666, round 38 ruling 126)
CUT_FIXED='Users|Library|Application|Support|CloudStorage|Volumes|Applications'
CUT_HOME='applications|code|desktop|dev|development|documents|downloads|git|library|projects|repos|sites|source|src|work|workspace'
# Whether a folder name is made of coding-agent product words only ("Copilot", "github-copilot"), as
# setup_report._agent_words reads it: in lower case, split on runs of the block's CUT_SEP, at least one
# word and every word one of CUT_AGENT, the generated block's setup_report._AGENT_WORDS. A folder only step 1's list
# printed with such a name is not registered, or "GitHub Copilot CLI" in the Agent: line read "GitHub
# <folder-N> CLI" in the Summary and the issue link (B13 round 9 K1, K47).
# The run between a value's words in the shell's patterns, as a bracket expression: CUT_SEP's bytes but
# agent_protect's two delimiters \004 and \005, so a run never crosses a protected word, which always opens
# with \004; built from the block, never typed (B13 round 40 C1890 with C1837). Its nibble bytes \016 to \035
# stay: ESC is one, and leaving them out printed q3<ESC>plans in clear, which the agentsync report cuts.
SEP_RUN_AWK='function seprun(    k, c, o, d, m) {
	o = ""
	d = ""
	for (k = 1; k < 128; k++) {
		c = sprintf("%c", k)
		if (c !~ ENVIRON["CUT_SEP"] || k == 4 || k == 5) continue
		if (c == "-") d = c
		else if (c == "\\" || c == "]" || c == "^") o = o "\\" c
		else o = o c
	}
	m = sepmb()
	return (m == "") ? "[" o d "]" : "([" o d "]|" m ")"
}
# B13 round 48 ruling 217 (C3405; privacy): the non-line-breaking blanks report_cuts.NONASCII_BLANKS adds to the
# separators, the multibyte alternatives of the block\047s CUT_SEP_ERE after its byte class (empty without it),
# and sepere() the one separator as an ERE, the block\047s CUT_SEP_ERE, else CUT_SEP\047s class
function sepmb(    e, k) {
	e = ENVIRON["CUT_SEP_ERE"]
	if (e == "" || !(k = index(e, "]|"))) return ""
	return substr(e, k + 2, length(e) - k - 2)
}
function sepere() { return (ENVIRON["CUT_SEP_ERE"] != "") ? ENVIRON["CUT_SEP_ERE"] : ENVIRON["CUT_SEP"] }
'
# No process substitution: bash 3.2 crashes once one command substitution has opened about 255 of them,
# and this runs once per listed folder inside redaction_pairs' (B13 round 40 C1836). The words split as
# read -d '' split them: no newline in IFS, as setup_report's separators hold none.
agent_words_name() {
	local w any="" low f=""
	local -a ws=()
	# in lower case, every CUT_SEP byte a blank, so the words split where setup_report._agent_words splits them
	# (report_cuts.SEPARATORS: every C0 control but LF and CR, and DEL, beside the blank, tab, "_", "\" and "-"; B13
	# round 40 C1890 with C1837)
	low="$(CUT_SEP="$CUT_SEP" CUT_SEP_ERE="${CUT_SEP_ERE:-}" WORDS_NAME="$1" LC_ALL=C awk "$SEP_RUN_AWK"'BEGIN { s = tolower(ENVIRON["WORDS_NAME"]); gsub(sepere(), " ", s); printf "%s", s }'
		printf x)"
	low="${low%x}"
	case $- in *f*) f=1 ;; esac
	set -f
	local IFS=' '
	# shellcheck disable=SC2206 # split on IFS by design, with globbing off
	ws=($low)
	[ -n "$f" ] || set +f
	for w in ${ws[@]+"${ws[@]}"}; do
		case "$w" in
		"") ;;
		*"|"*) return 1 ;;
		*) case "|$CUT_AGENT|" in *"|$w|"*) any=1 ;; *) return 1 ;; esac ;;
		esac
	done
	[ -n "$any" ]
}
# A proxy host with no dot that names no one and that the report prints as a word of its own (HTTPS_PROXY,
# network.proxy): setup_report._GENERIC_PROXY_HOSTS (a test keeps them equal). Matched only after // or @, or as
# host:port with its own port.
generic_proxy_host() {
	case "$(printf '%s' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]')" in
	proxy | webproxy | wpad | localhost | gateway | firewall | squid | cache | http | https) return 0 ;;
	direct | none | off | network | host) return 0 ;;
	esac
	return 1
}
# What setup_report._norm keeps of an id or folder name: no blank, "_", "\" or "-", no accent, lower case. The
# accents go as add_forms drops them: the NFD form (iconv UTF-8-MAC) without its combining marks, U+0300-U+036F,
# so the id "cafe-plans" is the folder "Café Plans" in either Unicode form (B13 round 7 H76). A value that is
# not UTF-8 keeps its bytes, so it shares no folder's placeholder (the safe side).
id_key() {
	local k d
	k="$(printf '%s' "$1" | LC_ALL=C tr -d ' \t_\\-')"
	# Every value goes through iconv: a bash pattern for "not ASCII" follows the locale of the shell, and under
	# a UTF-8 one a range such as a-z holds a precomposed é, so the accents would stay.
	if d="$(printf '%s' "$k" | LC_ALL=C /usr/bin/iconv -f UTF-8 -t UTF-8-MAC 2>/dev/null)"; then
		k="$(printf '%s' "$d" | LC_ALL=C sed "s/$(printf '\314')[$(printf '\200')-$(printf '\277')]//g;s/$(printf '\315')[$(printf '\200')-$(printf '\257')]//g")"
	fi
	printf '%s' "$k" | LC_ALL=C tr '[:upper:]' '[:lower:]'
}
# Source ids that are agentsync's own words (setup_report._GENERIC_IDS; a test holds the two equal).
GENERIC_SOURCE_IDS="agent agentsync archive calendar chats config docs drive files graph inbox local mail mirror notes"
GENERIC_SOURCE_IDS="$GENERIC_SOURCE_IDS onedrive sharepoint source sources status sync teams"
# agentsync's own fixed phrases that hold a word a one-word hold value can be, "|" between phrases:
# setup_report._FIXED_CAPS_PHRASES ("IT" in capitals) and _FIXED_VALUE_PHRASES ("page", "audit", and record,
# records, legal, review and label, "#" standing for a count), a test keeps each equal to its list (B13 round 30
# ruling 39, C338, C397, C302; round 31 ruling 55, C502, C512, C533, C563; round 32 ruling 68, C634:
# install.sh's own printed clauses, which install.out keeps).
# redact_stream leaves a hold value's match inside one written out in full as it is and makes nothing private,
# as setup_report._in_fixed_phrase does:
# the Doctor section embeds agentsync status, whose graph.client_id line says "local sources work without IT".
FIXED_CAPS_PHRASES="IT request|IT-draft line|IT draft: |left for IT|(for IT: |(IT's on a managed Mac)|name any IT action"
FIXED_CAPS_PHRASES+="|IT action: |IT app registration|work without IT|for IT: Developer ID build|for the IT admin"
FIXED_CAPS_PHRASES+="|if IT allows it|IT must allow|ask IT for tenant admin consent|ask IT for admin consent"
FIXED_CAPS_PHRASES+="|ask IT whether a Conditional Access|ask IT to revoke sessions|ask IT to withdraw any PPPC profile"
FIXED_CAPS_PHRASES+="|IT fills|When IT replies"
FIXED_VALUE_PHRASES="over the OCR page limit|past the OCR page limit|past the page + picture limit"
FIXED_VALUE_PHRASES+="|is every page the run added or changed|changes no page|has a page from before OCR"
FIXED_VALUE_PHRASES+="|documents whose page has no OCR identity|such as a page of|kept its page|kept their page"
FIXED_VALUE_PHRASES+="|whose page could not be read|its own page was made from"
FIXED_VALUE_PHRASES+="|file has a converted page|erases its page by hand|files with a converted page|with a stub page"
FIXED_VALUE_PHRASES+="|has a stub page|have a stub page|erases the page and history"
FIXED_VALUE_PHRASES+="|erase that file's page and its history|as its stub page says|existing mirror page"
FIXED_VALUE_PHRASES+="|file: # with a page|files: # with a page|(1 page)"
FIXED_VALUE_PHRASES+="|the older build's page stays in the docs history"
FIXED_VALUE_PHRASES+="|- audit trail since|- audit trail in all (no queued day is known)|- audit trail: no file"
FIXED_VALUE_PHRASES+="|- audit trail: not read (over|- audit trail: cannot read: |agentsync's audit trail"
FIXED_VALUE_PHRASES+="|governance.audit|audit.jsonl|(audit) since |(audit): lost from the hold list"
FIXED_VALUE_PHRASES+="|(audit) and # more hold|the audit trail belongs there|the audit trail cannot be read; "
FIXED_VALUE_PHRASES+="|the audit trail is not a file; |not the audit trail agentsync can read"
FIXED_VALUE_PHRASES+="|the audit trail or the hold record keeps|the holds the audit trail records stay in force"
FIXED_VALUE_PHRASES+="|from the hold list and the audit trail"
FIXED_VALUE_PHRASES+="|the audit trail records suppressed (|the audit trail records as queued and not done ("
FIXED_VALUE_PHRASES+="|recorded in the audit trail|with an audit line|purge audit: |no audit line: "
FIXED_VALUE_PHRASES+="|lost a purge the audit trail records"
FIXED_VALUE_PHRASES+="|lost a purge the audit trail or purge-record.json records"
FIXED_VALUE_PHRASES+="|once the records owner releases the hold, since setting it again keeps every purge refused"
FIXED_VALUE_PHRASES+="|once the records owner releases the hold, since setting it again keeps every purge it covers refused"
FIXED_VALUE_PHRASES+="|once the records owner releases the hold that covers it, as its status line says"
FIXED_VALUE_PHRASES+="|any hold list, its audit trail, the purge queue and any suppression list"
FIXED_VALUE_PHRASES+="|the records owner sets the hold again or releases it, which fixes the hold line only"
FIXED_VALUE_PHRASES+="|once the records owner releases the hold they run each such purge by hand"
FIXED_VALUE_PHRASES+="|kept by the audit trail or purge-record.json"
FIXED_VALUE_PHRASES+="|the audit trail or purge-record.json records as queued and not done"
FIXED_VALUE_PHRASES+="|lost a hold or a purge the audit trail records"
FIXED_VALUE_PHRASES+="|with the hold list, agentsync's audit trail, the purge queue and the suppression list in it: "
FIXED_VALUE_PHRASES+="|(the folder where agentsync keeps any hold list, its audit trail, the purge queue and any suppression list)"
FIXED_VALUE_PHRASES+="|label policy|label unreadable"
FIXED_VALUE_PHRASES+="|(record) since |(record): lost from the hold list|(record) and # more hold|hold-record.json"
FIXED_VALUE_PHRASES+="|purge-record.json|governance.hold_record|governance.purge_record|file=hold-record"
FIXED_VALUE_PHRASES+="|file=purge-record|agentsync's hold record|agentsync's purge record"
FIXED_VALUE_PHRASES+="|the hold record belongs there|the purge record belongs there"
FIXED_VALUE_PHRASES+="|not the hold record agentsync can read|not the purge record agentsync can read"
FIXED_VALUE_PHRASES+="|the hold record cannot be read|the purge record cannot be read|the hold record is not a file"
FIXED_VALUE_PHRASES+="|the purge record is not a file|not run while the hold record cannot be read"
FIXED_VALUE_PHRASES+="|no hold record names a hold|no purge record names a purge|hold record not written to"
FIXED_VALUE_PHRASES+="|round 28 hold record not carried to|purge record not written to"
FIXED_VALUE_PHRASES+="|moves round 28's hold record from heartbeat.json to hold-record.json"
FIXED_VALUE_PHRASES+="|'s record; if a hold was ever set here"
FIXED_VALUE_PHRASES+="|a purge run again by hand clears its record only when it finds the content again"
FIXED_VALUE_PHRASES+="|the once-a-credential record is rebuilt from the manifest|cannot record the pending checkpoint"
FIXED_VALUE_PHRASES+="|could not record where gitleaks is|- re-read: no source has a record, and no file on this Mac"
FIXED_VALUE_PHRASES+="|by whichever build wrote the record.|is a record another build or engine left"
FIXED_VALUE_PHRASES+="|and the record keeps its count|inbox source with a record (|inbox sources with a record ("
FIXED_VALUE_PHRASES+="|every sync records the checkpoint itself|a sync records one once a session's topic pages"
FIXED_VALUE_PHRASES+="|a run from this shell records where gitleaks is|heartbeat.json records earlier passes"
FIXED_VALUE_PHRASES+="|purges, as that time names # records ("
FIXED_VALUE_PHRASES+="|from the person's own records|the person (the records or legal owner)"
FIXED_VALUE_PHRASES+="|the name of the records or legal owner setting it"
FIXED_VALUE_PHRASES+="|--owner (the records/legal owner) is required"
FIXED_VALUE_PHRASES+="|records/legal owner setting or releasing the hold"
FIXED_VALUE_PHRASES+="|legal/records hold: suspend purge and compaction|suspended by legal/records hold: "
FIXED_VALUE_PHRASES+="|. Release it first (records owner).|waiting on a legal or records hold|Legal / records holds"
FIXED_VALUE_PHRASES+="|legal holds are kept, in governance/holds.json|so if the record kept a purge it is lost with it"
FIXED_VALUE_PHRASES+="|the person checks with the records owner|or the records owner runs "
FIXED_VALUE_PHRASES+="|once its records owner releases it|once its records owner releases them"
FIXED_VALUE_PHRASES+="|its records owner's release comes first|issue link (review the report first)"
FIXED_VALUE_PHRASES+="|issue link (an earlier run's, not shown: this report's own link is its last line)"
FIXED_VALUE_PHRASES+="|cited by (review by hand): |IT action: review the agentsync app registration|exclude_label_ids"
FIXED_VALUE_PHRASES+="|exclude_label_names|excluded label id|no label rules (encrypted Office/PDF files"
FIXED_VALUE_PHRASES+="|- [policy] label rule: |a label rule is set|[policy] label rule is set"
FIXED_VALUE_PHRASES+="|A label rule is on, so no image is read|A label rule is one of the converter's options"
FIXED_VALUE_PHRASES+="|a file re-screened for a label-rule change|withheld by label rule|withheld-by-label-rule stub"
FIXED_VALUE_PHRASES+="|withheld unread by the label rule|of them withheld: its label cannot be read"
FIXED_VALUE_PHRASES+="|of them withheld: their labels cannot be read|a file whose label cannot be read"
FIXED_VALUE_PHRASES+="|a recording's label cannot be read|this recording's own label cannot be read"
FIXED_VALUE_PHRASES+="|the label of a binary .msg|withheld by label rule: the label of a "
FIXED_VALUE_PHRASES+="|label rule is set and the label of a |is converted and its label screened"
FIXED_VALUE_PHRASES+="|an .eml's label is read.|a PDF's label is read.|a label id or name a policy error quotes"
FIXED_VALUE_PHRASES+="|is not a label GUID|no sensitivity label|refused: sensitivity label "
FIXED_VALUE_PHRASES+="|IRM/RMS, label or password encryption|label-escalation|label-excluded|label-unreadable"
FIXED_VALUE_PHRASES+="|label-capable|label_reader_revision|label-reader:|label escalation of |label escalation:"
FIXED_VALUE_PHRASES+="|upstream deletion or a label escalation|while the label policy lets its file publish again"
FIXED_VALUE_PHRASES+="|while the label policy lets their file publish again"
FIXED_VALUE_PHRASES+="|each such erasure, DLP and label purge again by hand"
FIXED_VALUE_PHRASES+="|if an erasure, DLP or label purge was ever run here"
FIXED_VALUE_PHRASES+="|the mail label reader changed|the previous label reader|sensitivity_label|launchd_label_prefix"
FIXED_VALUE_PHRASES+="|launchd label '|lock label must be 1-64 non-whitespace characters"
FIXED_VALUE_PHRASES+="|or a label that blocks download|its lit samples show another label|of the label's lit speech"
FIXED_VALUE_PHRASES+="|a lit label follows sound|the text of a name label or a camera picture"
FIXED_VALUE_PHRASES+="|the one label the meeting app lit|MSIP_Label_|msip_label_|label_policy"
FIXED_VALUE_PHRASES+="|for a new mail label reader|the mail label reader"
FIXED_VALUE_PHRASES+="|The label rule did not change: a mail an older label reader let through"
FIXED_VALUE_PHRASES+="|under a label rule because its label data did not parse"
FIXED_VALUE_PHRASES+="|under a label rule because their label data did not parse"
FIXED_VALUE_PHRASES+="|a hold its records keep as set and not released"
FIXED_VALUE_PHRASES+="|while its records keep a hold as set and not released"
FIXED_VALUE_PHRASES+="|or the records owner sets the hold again or releases it"
FIXED_VALUE_PHRASES+="|heartbeat.json beside it records earlier passes"
FIXED_VALUE_PHRASES+="|the records or legal owner first sets each hold it named again"
FIXED_VALUE_PHRASES+="|NEXT: review |again, then review |either way, review "
FIXED_VALUE_PHRASES+="|(which records no working directory)"
FIXED_VALUE_PHRASES+="|(hold record read; the hold list is missing with the governance folder)"
FIXED_VALUE_PHRASES+="|records in the new audit trail and in purge-record.json that the old audit trail was lost"
FIXED_VALUE_PHRASES+="|purge-record.json records: agentsync's governance folder is missing"
FIXED_VALUE_PHRASES+="|governance folder is missing while its hold record keeps a hold"
FIXED_VALUE_PHRASES+="|on the purge record:"
FIXED_VALUE_PHRASES+="|audit-trail-lost|the old audit trail's loss is written first, to the new audit trail|the audit trail was lost before"
FIXED_VALUE_PHRASES+="|the old audit trail's loss would be written first, to the new audit trail|the old audit trail's loss was already recorded"
FIXED_VALUE_PHRASES+="|once the records owner decides to release "
FIXED_VALUE_PHRASES+="|or finds nothing, and then only the records owner's decision lets it run"
FIXED_VALUE_PHRASES+="|after a --dry-run of it, which a hold on another source refuses only if it reaches that source or finds nothing, and then only the records owner's decision lets it run"
FIXED_VALUE_PHRASES+="|refused while the trail has lost nothing and records no such loss|your word that no copy is left of an audit trail that has lost purge lines"
FIXED_VALUE_PHRASES+="|because a label rule could not read its label data|because a label rule could not read their label data"
FIXED_VALUE_PHRASES+="|purge-record.json records: agentsync's audit trail no longer holds it"
FIXED_VALUE_PHRASES+="|because a label rule could not parse or open its label data|because a label rule could not parse or open their label data"
FIXED_VALUE_PHRASES+="|but a meeting recording's pages keep the cap they were made under until it is read again for another reason"
# "value<TAB>placeholder<TAB>w" lines (w: whole words only; t: not followed by a word character, a dot or a
# hyphen) for redact_stream; the %q form too, since install.log quotes paths that way.
# The folder paths step 1's lists wrote to install.out ("$cs/<provider>/<name>[/<name>]"), less their
# marks: what redaction_pairs registers from the lists, and what the legend reads (B13 round 9 K45; the held
# marks $PAUSED_MARK and $RETIRED_MARK since B13 round 47 C3332). An escaped
# row opens with $ESCAPED_MARK, then may carry another mark: both go (B13 round 36 C1001). Each first mark's words
# before B13 round 38 C1447 (`holds a control character`) still go, since install.out keeps every run's rows.
# awk alone writes them, the CloudStorage root through ENVIRON (-v would read its backslashes as escapes), and
# only a row under "$cs"/*/*: no bash builtin writes in a loop, which bash 3.2 left part way when a SIGCHLD broke a
# write with -e live in a process substitution (B13 round 45 ruling 189, C2877).
listed_folder_lines() {
	[ -f "$INSTALL_OUT" ] && [ ! -L "$INSTALL_OUT" ] || return 0
	CS="$HOME/Library/CloudStorage" LC_ALL=C awk '/^# run=/ { list = ($0 ~ / install[.]sh( .*)? --list-folders( |$)/); next }
		list { sub(/^\[name (holds a (hidden or )?control character(: rename it to sync it)?|reads as another folder there: rename one of them to sync it)\] /, "")
			sub(/^\[(synced|inside a synced folder|contains a synced folder|paused|retired|inside a paused folder|inside a retired folder)\] /, "")
			n = length(ENVIRON["CS"]) + 1
			if (substr($0, 1, n) == ENVIRON["CS"] "/" && index(substr($0, n + 1), "/")) print }' "$INSTALL_OUT" 2>/dev/null || true
}
# B13 round 48 ruling 218 (C3401; privacy): whether one of those rows holds a list escape (a backslash and three
# octal digits, \t, \n or \r, as LIST_ESC_AWK writes one) in its folder parts and no CloudStorage folder on disk
# spells it, as redaction_pairs skips a row that spells one (cshown): its name is then known only escaped, and
# the shell decodes no listed name while decision c0777e12a523 is open. A folder still on disk is registered by
# its own bytes, so it never counts: since B13 round 49 ruling 233 (C3608) a row spelling it in any lossless
# spelling step 1's list has used (list_plain_spellings: today's, round 47's or rounds 40 to 46's) is that folder.
listed_escaped_gone() {
	local line rows shown="" cs="$HOME/Library/CloudStorage/"
	local -a cl=()
	rows="$(listed_folder_lines)"
	[ -n "$rows" ] || return 1
	while IFS= read -r line; do
		printf -v line '%b' "$line"
		cl+=("$line")
	done < <(cloud_listed | LC_ALL=C sed 1d)
	if [ "${#cl[@]}" -gt 0 ] && command -v list_plain_spellings >/dev/null 2>&1; then
		shown="$(for line in "${cl[@]}"; do printf '%s\n' "${line//$'\n'/$LIST_RS}"; done | list_plain_spellings 2>/dev/null)" || shown=""
	fi
	while IFS= read -r line; do
		case $'\n'"$shown"$'\n' in *$'\n'"$line"$'\n'*) continue ;; esac
		printf '%s\n' "${line#"$cs"}" | LC_ALL=C grep -qE '\\([0-7][0-7][0-7]|[tnr])' && return 0
	done <<<"$rows"
	return 1
}
# Each name part of those paths, as folder_parts reads them: "skip<TAB><name>" for one it does not register
# (every drive's name, or coding-agent product words only), else "keep<TAB><name>" (B13 round 11 M3). Printed
# once, after the loop, so a write a SIGCHLD breaks is one write, never one a row (B13 round 45 C2877).
listed_folder_names() {
	local cs="$HOME/Library/CloudStorage" f rel part rows=""
	while IFS= read -r f; do
		rel="${f#"$cs"/*/}"
		while [ -n "$rel" ]; do
			part="${rel%%/*}"
			[ "$part" = "$rel" ] && rel="" || rel="${rel#*/}"
			if generic_folder "$part" || agent_words_name "$part"; then
				rows+="skip"$'\t'"$part"$'\n'
			else
				rows+="keep"$'\t'"$part"$'\n'
			fi
		done
	done < <(listed_folder_lines)
	[ -z "$rows" ] || printf '%s' "$rows"
}
# The path = "..." values of sources.toml, one a line, each read as a TOML basic string in one pass from the left
# (so an escaped backslash before a t stays a backslash and a t). add-source writes them with json.dumps, so a
# TAB in a folder name is the two characters \t: read raw, the fuzzy match took "\" as a separator and the name
# printed in clear (B13 round 20 X75). A whitespace escape (\t, \n, \r, \u0009, \u000A, \u000D) is one space,
# which the fuzzy match takes as any run of blanks and the pair format carries (and its list spelling \t, \n or \r
# as a separator); \b and \f are their bytes, which the list spelling shows as \010 and \014 (B13 round 38 C1414;
# round 40 C1802); another
# \uXXXX or \UXXXXXXXX is its UTF-8 bytes (json.dumps writes only control characters so); \\ and \" are \ and ".
# The decoder is TOML_BASIC_AWK, below, which config_source_records shares (B13 round 47 ruling 207, C3303).
# One TOML basic-string body decoder, tbasic(v), which config_path_values and config_source_records both include
# in their awk, so the refused-path loop reads a source path as the path readers read it (B13 round 47 ruling 207,
# C3303: an escape in a refused path left the decoded account name in clear). Read in one pass from the left, so
# an escaped backslash before a t stays a backslash and a t. A whitespace escape (\t, \n, \r, \u0009, \u000A,
# \u000D) is one space, \b and \f their bytes, another \uXXXX or \UXXXXXXXX its UTF-8 bytes, \\ and \" a backslash
# and a quote, and any other escape its character. Run under LC_ALL=C; the awk text holds no apostrophe.
TOML_BASIC_AWK='function hex(h,    i, v) {
	v = 0; h = tolower(h)
	for (i = 1; i <= length(h); i++) v = v * 16 + index("0123456789abcdef", substr(h, i, 1)) - 1
	return v
}
function utf8(c) {
	if (c < 128) return sprintf("%c", c)
	if (c < 2048) return sprintf("%c%c", 192 + int(c / 64), 128 + c % 64)
	if (c < 65536) return sprintf("%c%c%c", 224 + int(c / 4096), 128 + int(c / 64) % 64, 128 + c % 64)
	return sprintf("%c%c%c%c", 240 + int(c / 262144), 128 + int(c / 4096) % 64, 128 + int(c / 64) % 64, 128 + c % 64)
}
function tbasic(v,    out, i, e, x, c) {
	out = ""; x = "0123456789ABCDEFabcdef"
	while ((i = index(v, "\\")) > 0) {
		out = out substr(v, 1, i - 1); e = substr(v, i + 1, 1); v = substr(v, i + 2)
		if (e ~ /^[tnr]$/) out = out " "
		else if (e == "b") out = out "\010" # its byte, which the list spelling shows as \010 (C1414, C1802)
		else if (e == "f") out = out "\014"
		else if (e == "u" && match(v, "^[" x "][" x "][" x "][" x "]") ||
			e == "U" && match(v, "^[" x "][" x "][" x "][" x "][" x "][" x "][" x "][" x "]")) {
			c = hex(substr(v, 1, RLENGTH)); v = substr(v, RLENGTH + 1)
			out = out (c == 9 || c == 10 || c == 13 ? " " : utf8(c))
		} else out = out e
	}
	return out v
}'
config_path_values() {
	[ -f "$CONFIG" ] || return 0
	PY_SPACE_ERE="${PY_SPACE_ERE-}" LC_ALL=C awk "$TOML_BASIC_AWK"'
		# B13 round 48 ruling 217 (C3439; privacy): each value as config._path_str loads it, the leading blanks
		# PY_SPACE_ERE names trimmed and never a trailing one (ruling 209 keeps it), a value blank all through
		# none at all, so `  ~/Kestrel Plans` is read as the ~/ path the agentsync report registers
		function lead(v,    w) {
			w = ENVIRON["PY_SPACE_ERE"]
			if (w == "") { print v; return }
			while (match(v, "^" w)) v = substr(v, RLENGTH + 1)
			if (v != "") print v
		}
		# B13 round 49 ruling 233 (C3707; privacy): a """ or \047\047\047 value too, one-line or multi-line, as
		# agentsync_dir_values reads one (C2913) and tomllib loads it: the newline right after the opening quotes
		# dropped, a basic one through tbasic with a line-ending backslash joining the next line (the blanks and
		# newlines after it gone), a literal one raw, each inner newline and TAB a space, up to two quotes before
		# the closing three kept; a path cut whole read only as its line before, so the shell report printed it
		function closes(    i, c) {
			if (ml == "\047\047\047") { i = index(body, ml); if (!i) return 0 }
			else {
				for (i = 1; i <= length(body); i++) {
					c = substr(body, i, 1)
					if (c == "\\") { i++; continue }
					if (substr(body, i, 3) == ml) break
				}
				if (i > length(body)) return 0
			}
			while (substr(body, i + 3, 1) == substr(ml, 1, 1) && c3 < 2) { i++; c3++ }
			body = substr(body, 1, i - 1)
			return 1
		}
		function joined(v,    o, i, c, r) {
			o = ""
			for (i = 1; i <= length(v); i++) {
				c = substr(v, i, 1)
				if (c != "\\") { o = o c; continue }
				r = substr(v, i + 1)
				if (match(r, /^[ \t]*\n[ \t\n]*/)) { i += RLENGTH; continue }
				o = o c substr(v, i + 1, 1); i++
			}
			return o
		}
		function emit(    v) {
			v = (ml == "\"\"\"") ? tbasic(joined(body)) : body
			gsub(/[\t\n]/, " ", v)
			ml = ""; c3 = 0
			lead(v)
		}
		ml != "" { body = body (fresh ? "" : "\n") $0; fresh = 0; if (closes()) emit(); next }
		/^[[:space:]]*(path|"path"|\047path\047)[[:space:]]*=[[:space:]]*("""|\047\047\047)/ {
			v = $0; sub(/^[^=]*=[[:space:]]*/, "", v); ml = substr(v, 1, 3); body = substr(v, 4); c3 = 0
			fresh = (body == "")
			if (closes()) emit()
			next
		}
		# a literal one raw, as tomllib reads it: no escape, its TAB a space as above (B13 round 46 ruling 199, C3056)
		/^[[:space:]]*(path|"path"|\047path\047)[[:space:]]*=[[:space:]]*\047[^\047]*\047[[:space:]]*(#.*)?$/ {
			v = $0; sub(/^[^=]*=[[:space:]]*\047/, "", v); sub(/\047.*$/, "", v); gsub(/\t/, " ", v)
			lead(v)
			next
		}
		# a basic one to its closing quote, a comment after it as tomllib allows (C3056), else to the last quote
		/^[[:space:]]*(path|"path"|\047path\047)[[:space:]]*=[[:space:]]*(".*"[[:space:]]*|"([^"\\]|\\.)*"[[:space:]]*#.*)$/ {
			v = $0; sub(/^[^=]*=[[:space:]]*/, "", v)
			if (match(v, /^"([^"\\]|\\.)*"[[:space:]]*(#.*)?$/)) { match(v, /^"([^"\\]|\\.)*"/); v = substr(v, 2, RLENGTH - 2) }
			else { sub(/^"/, "", v); sub(/"[[:space:]]*$/, "", v) }
			lead(tbasic(v))
		}' "$CONFIG" 2>/dev/null || true
}
# The [agentsync] table's state_dir, docs_repo, cache_dir and log_dir as "<key> TAB <value>", the first of each,
# read as TOML strings: a basic one "..." unescaped as config_path_values unescapes it, a literal one '...' as it
# stands (B13 round 23 A41: the docs_repo reader took "..." only and undid no escape). A TAB in a value is a
# space, which the pair format carries. Given TABLE KEY, that table's first KEY alone, read the same way: the
# [convert] table's pandoc_path, which redaction_pairs cuts (B13 round 43 ruling 157, C2432). Every spelling
# tomllib reads is read (B13 round 44 ruling 171, C2698): the table header bare or quoted (["convert"],
# ['convert']), the key bare or quoted, a dotted key at the top level (convert.pandoc_path, any part quoted), a
# one-line inline table (convert = { pandoc_path = "..." }), and a multi-line """...""" (its escapes, a
# line-ending backslash joining the next line, blanks after it too: B13 round 45 C2913) or '''...''', its newline
# right after the opening quotes dropped as TOML drops it, read to its close, each inner newline a space; an
# inline table's other values skipped whole, quotes and all (C2913). Given a third word, the value written escaped
# instead (\\, \t, \n), which the pandoc caller alone decodes (B13 round 45 ruling 189, C2880 with C2914). The
# value is as written (raw): the caller trims it as Python's str.strip() does (py_strip) before reading it as a
# path.
agentsync_dir_values() {
	[ -f "$CONFIG" ] || return 0
	T="${1:-agentsync}" K="${2:-state_dir|docs_repo|cache_dir|log_dir}" E="${3:-}" LC_ALL=C awk '
		function hex(h,    i, v) {
			v = 0; h = tolower(h)
			for (i = 1; i <= length(h); i++) v = v * 16 + index("0123456789abcdef", substr(h, i, 1)) - 1
			return v
		}
		function utf8(c) {
			if (c < 128) return sprintf("%c", c)
			if (c < 2048) return sprintf("%c%c", 192 + int(c / 64), 128 + c % 64)
			if (c < 65536) return sprintf("%c%c%c", 224 + int(c / 4096), 128 + int(c / 64) % 64, 128 + c % 64)
			return sprintf("%c%c%c%c", 240 + int(c / 262144), 128 + int(c / 4096) % 64, 128 + int(c / 64) % 64, 128 + c % 64)
		}
		function ws(    c) { while ((c = substr(src, 1, 1)) == " " || c == "\t") src = substr(src, 2) }
		# a basic string body from src, up to the closing quote run CL: sets got (1 when closed) and returns the
		# text; with ml, a backslash at the end of src joins the next line (TOML line-ending backslash)
		function basic(cl, ml,    out, c, e, x) {
			out = ""; got = 0; x = "0123456789ABCDEFabcdef"
			while (src != "") {
				if (substr(src, 1, length(cl)) == cl) { src = substr(src, length(cl) + 1); got = 1; return out }
				c = substr(src, 1, 1); src = substr(src, 2)
				if (c != "\\") { out = out c; continue }
				# a backslash with only blanks after it to the end of the line joins the next line too (C2913)
				if (ml && src ~ /^[ \t]*$/) { src = ""; joining = 1; return out }
				e = substr(src, 1, 1); src = substr(src, 2)
				if (e == "t") out = out "\t"
				else if (e == "n") out = out "\n"
				else if (e ~ /^[rbf]$/) out = out " "
				else if (e == "u" && match(src, "^[" x "][" x "][" x "][" x "]") ||
					e == "U" && match(src, "^[" x "][" x "][" x "][" x "][" x "][" x "][" x "][" x "]")) {
					c = hex(substr(src, 1, RLENGTH)); src = substr(src, RLENGTH + 1)
					out = out (c == 9 ? "\t" : c == 10 ? "\n" : c == 13 ? " " : utf8(c))
				} else out = out e
			}
			return out
		}
		function literal(cl,    i) {
			if ((i = index(src, cl)) > 0) { got = 1; i = substr(src, 1, i - 1); src = substr(src, index(src, cl) + length(cl)); return i }
			got = 0; i = src; src = ""; return i
		}
		# one key part from src: a bare one, "basic" or \047literal\047; "" when none
		function keypart(    m) {
			ws()
			if (substr(src, 1, 1) == "\"") { src = substr(src, 2); m = basic("\"", 0); return got ? m : "" }
			if (substr(src, 1, 1) == "\047") { src = substr(src, 2); m = literal("\047"); return got ? m : "" }
			if (match(src, /^[A-Za-z0-9_-]+/)) { m = substr(src, 1, RLENGTH); src = substr(src, RLENGTH + 1); return m }
			return ""
		}
		# a dotted key path from src as parts joined by \001 (no part holds it): sets np
		function keypath(    p, k) {
			p = ""; np = 0
			while ((k = keypart()) != "") {
				p = (np ? p "\001" : "") k; np++
				ws()
				if (substr(src, 1, 1) != ".") break
				src = substr(src, 2)
			}
			return p
		}
		# a string value from src for key name KEY; a multi-line one that does not close here is read on later
		# lines (mlq is its quote run, mlk its key)
		function value(key,    q, v) {
			ws()
			q = substr(src, 1, 3)
			if (q == "\"\"\"" || q == "\047\047\047") {
				src = substr(src, 4); joining = 0
				v = (q == "\"\"\"") ? basic(q, 1) : literal(q)
				if (got) { emit(key, v); return }
				mlq = q; mlk = key; mlv = v; return
			}
			q = substr(src, 1, 1)
			if (q == "\"") { src = substr(src, 2); v = basic("\"", 0); if (got) emit(key, v) }
			else if (q == "\047") { src = substr(src, 2); v = literal("\047"); if (got) emit(key, v) }
		}
		# a TAB or newline in the value a space (the pair format), or with E (the pandoc caller alone) the value
		# escaped instead: \\ for a backslash, \t for a TAB and \n for a newline (B13 round 45 ruling 189, C2880
		# with C2914)
		function emit(key, v,    o, i, c) {
			if (ENVIRON["E"] != "") {
				o = ""
				for (i = 1; i <= length(v); i++) {
					c = substr(v, i, 1)
					o = o (c == "\\" ? "\\\\" : c == "\t" ? "\\t" : c == "\n" ? "\\n" : c)
				}
				v = o
			} else gsub(/[\t\n]/, " ", v)
			if (v != "" && !(key in seen)) { seen[key] = 1; print key "\t" v }
		}
		BEGIN { nk = split(ENVIRON["K"], ks, "|"); for (i = 1; i <= nk; i++) want[ks[i]] = 1; root = 1 }
		# a record-ending CR comes from a CRLF file, whose line ends tomllib reads as newlines: stripped before
		# either rule below reads $0, so a line-ending backslash still joins and no CR is read as text (B13 round
		# 46 ruling 199, C3085); tomllib refuses a bare CR anywhere else, and an escaped \r is two characters
		{ sub(/\r$/, "") }
		mlq != "" {
			src = $0
			if (mlv == "" && !started) { started = 1 } # the newline right after the opening quotes is dropped
			else if (joining) { ws() } else mlv = mlv "\n"
			if (joining) { sub(/^[ \t]*/, "", src); if (src == "") next }
			joining = 0
			v = (mlq == "\"\"\"") ? basic(mlq, 1) : literal(mlq)
			mlv = mlv v
			if (got) { emit(mlk, mlv); mlq = ""; started = 0 }
			next
		}
		{
			src = $0; ws()
			if (substr(src, 1, 1) == "[") {
				root = 0; t = 0
				if (substr(src, 2, 1) == "[") next # an array of tables
				src = substr(src, 2); p = keypath(); ws()
				t = (np == 1 && p == ENVIRON["T"] && substr(src, 1, 1) == "]")
				next
			}
			p = keypath(); ws()
			if (np == 0 || substr(src, 1, 1) != "=") next
			src = substr(src, 2)
			if (t && np == 1 && (p in want)) { value(p); next }
			if (root && np == 2 && index(p, ENVIRON["T"] "\001") == 1 && (substr(p, length(ENVIRON["T"]) + 2) in want)) {
				value(substr(p, length(ENVIRON["T"]) + 2)); next
			}
			if (root && np == 1 && p == ENVIRON["T"]) { # a one-line inline table
				ws()
				if (substr(src, 1, 1) != "{") next
				src = substr(src, 2)
				while (src != "") {
					p = keypath(); ws()
					if (np == 0 || substr(src, 1, 1) != "=") break
					src = substr(src, 2); ws()
					if (np == 1 && (p in want) && (substr(src, 1, 1) == "\"" || substr(src, 1, 1) == "\047")) value(p)
					else { depth = 0; while (src != "" && !(depth == 0 && (substr(src, 1, 1) == "," || substr(src, 1, 1) == "}"))) {
						c = substr(src, 1, 1)
						# a quoted value is read whole, so a }, ] or , inside it ends nothing (C2913)
						if (c == "\"" || c == "\047") {
							q = substr(src, 1, 3)
							if (q == "\"\"\"" || q == "\047\047\047") { src = substr(src, 4); if (c == "\"") basic(q, 0); else literal(q) }
							else { src = substr(src, 2); if (c == "\"") basic("\"", 0); else literal("\047") }
							continue
						}
						if (c == "{" || c == "[") depth++; else if (c == "}" || c == "]") depth--; src = substr(src, 2) } }
					ws()
					if (substr(src, 1, 1) != ",") break
					src = substr(src, 2)
				}
			}
		}' "$CONFIG" 2>/dev/null || true
}
# The whitespace Python's str.isspace() names, as an ERE over its UTF-8 bytes, read under LC_ALL=C so no locale
# decides it: the one set py_strip and py_has_space match (B13 round 47 ruling 207, C3304)
PY_SPACE_ERE=$'([\t\n\v\f\r\034\035\036\037 ]|\302[\205\240]|\341\232\200|\342\200[\200-\212]|\342\200[\250\251\257]|\342\201\237|\343\200\200)'
# VALUE: as Python's str.strip() reads it, the whitespace str.isspace() names trimmed from both ends, matched on
# its UTF-8 bytes under LC_ALL=C so no locale decides it (B13 round 44 ruling 171, C2698)
py_strip() {
	V="$1" W="$PY_SPACE_ERE" LC_ALL=C awk 'BEGIN {
		v = ENVIRON["V"]
		w = ENVIRON["W"]
		while (match(v, "^" w)) v = substr(v, RLENGTH + 1)
		while (match(v, w "$")) v = substr(v, 1, RSTART - 1)
		printf "%s", v
	}'
}
# Whether VALUE holds a character Python's str.isspace() names, anywhere in it, as py_strip reads one
py_has_space() {
	V="$1" W="$PY_SPACE_ERE" LC_ALL=C awk 'BEGIN { exit !match(ENVIRON["V"], ENVIRON["W"]) }'
}
# PY_STRIP_AWK is the awk function py_strip(v) the line readers of sources.toml (SOURCE_TABLES_AWK,
# source_excludes_line) trim with, over the one PY_SPACE_ERE set each caller passes through ENVIRON, so every reader
# trims one set (B13 round 47 C3305 with C3323)
PY_STRIP_AWK='function py_strip(v,    w) {
	w = ENVIRON["PY_SPACE_ERE"]
	if (w == "") return v
	while (match(v, "^" w)) v = substr(v, RLENGTH + 1)
	while (match(v, w "$")) v = substr(v, 1, RSTART - 1)
	return v
}
'
# A [[source]] table header in every spelling tomllib reads as one, bare, spaced, double- or single-quoted,
# anchored at its end so [[source.x]] and [[sourcex]] are no header of one (an ERE: grep needs -E). The line
# readers of sources.toml all read it (B13 round 47 C3249).
SOURCE_HEADER_ERE='^[[:space:]]*\[\[[[:space:]]*(source|"source"|'"'"'source'"'"')[[:space:]]*\]\][[:space:]]*(#.*)?$'
# The line reader of sources.toml's [[source]] tables, for when the installed interpreter cannot read it with
# tomllib: run under LC_ALL=C, a trailing CR stripped, each table's kind, id, state and path keys read bare,
# double- or single-quoted, each value the text inside its quotes trimmed as config._str trims it (py_strip; a
# TOML escape stays unread, so a "\tinbox" only tomllib resolves). At each table's end it calls the caller's
# src_table(kind, id, state, path); non_inbox_sources and held_sources_clause read through it alone, so the two
# cannot read a table apart (B13 round 47 C3305 with C3323 and C3249). The path keeps its end as written, only a
# leading blank of that set dropped, as config._path_str reads it (src_pv; lane B's C3333 rule: a folder whose name
# ends in a blank is that folder, never its sibling without it). A value in triple quotes ("""...""" or
# '''...''') closed on its line is read inside them; one opened and not closed there, which tomllib reads across
# lines, is not guessed at: it reads empty and sets src_unread for the table, which src_table's callers read
# (non_inbox_sources counts the table as a folder source, held_sources_clause names it as one it could not read),
# as CONTRACTS' C3305 paragraph names that subset (B13 round 48 ruling 218, C3460: `state = """paused"""` read
# as `""paused""`, so a held folder dropped out of the clause and `kind = """inbox"""` counted as a folder).
# shellcheck disable=SC2016 # an awk program: awk reads its $ fields
SOURCE_TABLES_AWK="$PY_STRIP_AWK"'function src_q(s,    d, i) {
	sub(/^[^=]*=[[:space:]]*/, "", s)
	d = substr(s, 1, 3)
	if (d == "\"\"\"" || d == "\047\047\047") {
		s = substr(s, 4)
		if ((i = index(s, d)) > 0) return substr(s, 1, i - 1)
		src_unread = 1
		return ""
	}
	sub(/^["\047]/, "", s)
	sub(/["\047][[:space:]]*(#.*)?$/, "", s)
	return s
}
function src_v(s) { return py_strip(src_q(s)) }
function src_pv(s,    w) {
	s = src_q(s)
	w = ENVIRON["PY_SPACE_ERE"]
	if (w != "") while (match(s, "^" w)) s = substr(s, RLENGTH + 1)
	return s
}
function src_end() {
	if (src_t) src_table(src_kind, src_id, src_state, src_path)
	src_t = 0; src_kind = ""; src_id = ""; src_state = ""; src_path = ""; src_unread = 0
}
{ sub(/\r$/, "") }
/^[[:space:]]*\[/ { src_end(); src_t = ($0 ~ /'"$SOURCE_HEADER_ERE"'/); next }
src_t && /^[[:space:]]*(kind|"kind"|\047kind\047)[[:space:]]*=[[:space:]]*["\047]/ { src_kind = src_v($0) }
src_t && /^[[:space:]]*(id|"id"|\047id\047)[[:space:]]*=[[:space:]]*["\047]/ { src_id = src_v($0) }
src_t && /^[[:space:]]*(state|"state"|\047state\047)[[:space:]]*=[[:space:]]*["\047]/ { src_state = src_v($0) }
src_t && /^[[:space:]]*(path|"path"|\047path\047)[[:space:]]*=[[:space:]]*["\047]/ { src_path = src_pv($0) }
END { src_end() }
'
# Each legal or records hold's reason and owner as agentsync reads them, as setup_report._hold_values gives them
# (B13 round 24 B51, the shell twin of round 23 A8): [governance] hold_reason and hold_owner of the config, in
# any of TOML's four string forms (a multi-line """...""" or \'\'\'...\'\'\' keeps its inner newlines, which
# Hold.describe() prints, so no line of it carries the " — set by " hold_cut anchors on), and the reason and
# owner of each hold in the state folder's governance/holds.json (JSON escapes). Each value stripped, then each
# of its lines stripped, and each part of a line a TAB splits (a pair holds no TAB); one a line. Not the
# fallbacks Hold.describe() prints for a missing value ("hold = true", "sources.toml"), which Python does not
# register either. And every owner the audit trail (governance/audit.jsonl) records setting or releasing a hold,
# read from the trail itself, so a hold the hold list lost has its owner cut whatever holds.json says, never a
# fixed fallback ("the records owner", "lost from the hold list", "hold = true", "sources.toml"), as
# setup_report._hold_values reads it since lane RA's round 29 ruling 23 (C101, C119, C156, C187). Only a
# regular file is read, so a fifo there cannot hold it. Every read fails quietly.
hold_values() {
	local k v state="" json audit
	local -a files=()
	if [ -f "$CONFIG" ]; then
		files+=("$CONFIG")
		while IFS=$'\t' read -r k v; do
			[ "$k" != state_dir ] || state="$v"
		done < <(agentsync_dir_values)
	fi
	state="${state:-$HOME/Library/Application Support/agentsync}"
	case "$state" in \~) state="$HOME" ;; \~/*) state="$HOME/${state#\~/}" ;; esac
	json="$state/governance/holds.json" audit="$state/governance/audit.jsonl"
	[ ! -f "$json" ] || files+=("$json")
	[ ! -f "$audit" ] || files+=("$audit")
	[ "${#files[@]}" -gt 0 ] || return 0
	HOLDS_JSON="$json" AUDIT_JSONL="$audit" LC_ALL=C awk '
		function hex(h,    i, v) {
			v = 0; h = tolower(h)
			for (i = 1; i <= length(h); i++) v = v * 16 + index("0123456789abcdef", substr(h, i, 1)) - 1
			return v
		}
		function utf8(c) {
			if (c < 128) return sprintf("%c", c)
			if (c < 2048) return sprintf("%c%c", 192 + int(c / 64), 128 + c % 64)
			if (c < 65536) return sprintf("%c%c%c", 224 + int(c / 4096), 128 + int(c / 64) % 64, 128 + c % 64)
			return sprintf("%c%c%c%c", 240 + int(c / 262144), 128 + int(c / 4096) % 64, 128 + int(c / 64) % 64, 128 + c % 64)
		}
		# a TOML basic string (toml: 1) or a JSON one, its escapes undone; a TOML line-ending backslash drops the
		# blanks and newlines after it
		function unesc(s, toml,    out, c, e, x, n) {
			out = ""; x = "[0-9A-Fa-f]"
			while (s != "") {
				c = substr(s, 1, 1); s = substr(s, 2)
				if (c != "\\") { out = out c; continue }
				e = substr(s, 1, 1); s = substr(s, 2)
				if (e == "n" || e == "r") out = out "\n"
				else if (e == "t") out = out "\t"
				else if (e == "b") out = out "\b"
				else if (e == "f") out = out "\f"
				else if (toml && (e == " " || e == "\t" || e == "\n")) sub(/^[ \t\n]+/, "", s)
				else if (e == "u" && match(s, "^" x x x x) || toml && e == "U" && match(s, "^" x x x x x x x x)) {
					n = hex(substr(s, 1, RLENGTH)); s = substr(s, RLENGTH + 1)
					# a JSON surrogate pair is one code point
					if (!toml && n >= 55296 && n < 56320 && match(s, "^\\\\u[dD][c-fC-F]" x x)) {
						n = 65536 + (n - 55296) * 1024 + hex(substr(s, 3, 4)) - 56320; s = substr(s, 7)
					}
					out = out utf8(n)
				} else out = out e
			}
			return out
		}
		function closer(s, q,    i, k, n) { # where the closing quote q starts in s; 0 when it is not in it
			n = length(q)
			for (i = 1; i <= length(s); i++) {
				if (substr(q, 1, 1) == "\"" && substr(s, i, 1) == "\\") { i++; continue }
				if (substr(s, i, n) != q) continue
				for (k = 0; n == 3 && k < 2 && substr(s, i + 3, 1) == substr(q, 1, 1); k++) i++ # """" ends in "
				return i
			}
			return 0
		}
		function emit(v,    n, a, i) {
			n = split(v, a, "\n")
			for (i = 1; i <= n; i++) print a[i]
		}
		{ sub(/\r$/, "") }
		# an audit line that sets or releases a hold: its owner, one record a line, as JSON (ruling 23)
		FILENAME == ENVIRON["AUDIT_JSONL"] {
			if (match($0, /"action"[[:space:]]*:[[:space:]]*"hold-(set|released)"/) && match($0, /"owner"[[:space:]]*:[[:space:]]*"/)) {
				s = substr($0, RSTART + RLENGTH)
				for (i = 1; i <= length(s) && substr(s, i, 1) != "\""; i++) if (substr(s, i, 1) == "\\") i++
				v = unesc(substr(s, 1, i - 1), 0)
				if (v != "the records owner" && v != "lost from the hold list" && v != "hold = true" && v != "sources.toml") emit(v)
			}
			next
		}
		FILENAME == ENVIRON["HOLDS_JSON"] { text = text $0 "\n"; next }
		q != "" {
			buf = fresh ? $0 : buf "\n" $0; fresh = 0
			if ((i = closer(buf, q))) { emit(q ~ /^"/ ? unesc(substr(buf, 1, i - 1), 1) : substr(buf, 1, i - 1)); q = "" }
			next
		}
		/^[[:space:]]*\[/ { t = $0 ~ /^[[:space:]]*\[[[:space:]]*governance[[:space:]]*\][[:space:]]*(#.*)?$/; next }
		t && match($0, /^[[:space:]]*hold_(reason|owner)[[:space:]]*=[[:space:]]*/) {
			v = substr($0, RLENGTH + 1)
			q = substr(v, 1, 3)
			if (q != "\"\"\"" && q != "\047\047\047") q = substr(v, 1, 1)
			if (q != "\"" && q != "\047" && length(q) != 3) { q = ""; next }
			buf = substr(v, length(q) + 1); fresh = length(q) == 3 && buf == ""
			if (!fresh && (i = closer(buf, q))) { emit(q ~ /^"/ ? unesc(substr(buf, 1, i - 1), 1) : substr(buf, 1, i - 1)); q = "" }
			else if (length(q) == 1) q = "" # a one-line string with no closing quote: no value
		}
		END {
			s = text
			while (match(s, /"(reason|owner)"[[:space:]]*:[[:space:]]*"/)) {
				s = substr(s, RSTART + RLENGTH)
				for (i = 1; i <= length(s) && substr(s, i, 1) != "\""; i++) if (substr(s, i, 1) == "\\") i++
				emit(unesc(substr(s, 1, i - 1), 0)); s = substr(s, i + 1)
			}
		}' "${files[@]}" 2>/dev/null || true
}
# Every hold scope the hold files name, one a line, each once, in byte order, "all" left out (B13 round 30
# ruling 39, C386): the "scope" of each hold in governance/holds.json, of each audit line that sets or releases a
# hold in governance/audit.jsonl, and each scope hold-record.json's "holds" list keeps (ruling 24), or, while no
# hold-record.json is there, heartbeat.json's round 28 "holds" list (a list only: a "holds" object is a source
# of that name), as governance.recorded_hold_scopes reads them. Only a scope in a source id's shape
# (config.SOURCE_ID_RE), which is all a hold takes, so no JSON escape needs undoing. Only a regular file is read,
# so a fifo there cannot hold it. Every read fails quietly.
hold_scopes() {
	local k v f state="" json audit record
	local -a files=()
	if [ -f "$CONFIG" ]; then
		while IFS=$'\t' read -r k v; do
			[ "$k" != state_dir ] || state="$v"
		done < <(agentsync_dir_values)
	fi
	state="${state:-$HOME/Library/Application Support/agentsync}"
	case "$state" in \~) state="$HOME" ;; \~/*) state="$HOME/${state#\~/}" ;; esac
	json="$state/governance/holds.json" audit="$state/governance/audit.jsonl" record="$state/hold-record.json"
	[ -e "$record" ] || [ -L "$record" ] || record="$state/heartbeat.json"
	for f in "$json" "$audit" "$record"; do
		[ ! -f "$f" ] || files+=("$f")
	done
	[ "${#files[@]}" -gt 0 ] || return 0
	HOLDS_JSON="$json" AUDIT_JSONL="$audit" LC_ALL=C awk '
		function ids(s, key,    v) { # each "<key>": "<id>" in s
			while (match(s, "\"" key "\"[[:space:]]*:[[:space:]]*\"[a-z0-9][a-z0-9-]*\"")) {
				v = substr(s, RSTART, RLENGTH); s = substr(s, RSTART + RLENGTH)
				sub(/^[^:]*:[[:space:]]*"/, "", v); sub(/"$/, "", v); print v
			}
		}
		{ sub(/\r$/, "") }
		FILENAME == ENVIRON["AUDIT_JSONL"] { if ($0 ~ /"action"[[:space:]]*:[[:space:]]*"hold-(set|released)"/) trail = trail $0 "\n"; next }
		FILENAME == ENVIRON["HOLDS_JSON"] { held = held $0 "\n"; next }
		{ kept = kept $0 "\n" }
		END {
			ids(held, "scope"); ids(trail, "scope")
			# the record (or the heartbeat): "holds": ["<id>", ...], the list up to its first ]
			if (match(kept, /"holds"[[:space:]]*:[[:space:]]*\[/)) {
				s = substr(kept, RSTART + RLENGTH)
				if ((k = index(s, "]"))) s = substr(s, 1, k - 1)
				while (match(s, /"[a-z0-9][a-z0-9-]*"/)) { print substr(s, RSTART + 1, RLENGTH - 2); s = substr(s, RSTART + RLENGTH) }
			}
		}' "${files[@]}" 2>/dev/null | LC_ALL=C awk '$0 != "all" && length($0) <= 63' | LC_ALL=C sort -u || true
}
# TEXT as text.safe_text prints it: CSI and terminated OSC sequences, controls (a newline as \n), C1 controls,
# U+2028, U+2029, the tag and filler characters and every format (Cf) character of Unicode 14 to 15.1 (the
# Pythons 3.11 to 3.13 agentsync runs on; CUT_CF, the generated table's, one alternative a code point:
# B13 round 39 C1628 with C1672) dropped, byte-wise; its blanks at either end gone, as _alias_escaped
# strips it
safe_shown() {
	SAFE_TEXT="$1" SAFE_CF="$CUT_CF" LC_ALL=C awk 'BEGIN {
		s = ENVIRON["SAFE_TEXT"]
		gsub(/(\033\[|\302\233)[0-?]*[ -\/]*[@-~]/, "", s)
		gsub(/(\033\]|\302\235)[^\007\033]*(\007|\033\\|\302\234)/, "", s)
		gsub(/\n/, "\\n", s)
		gsub(/[\001-\037\177]|\302[\200-\237]|\342\200[\250\251]|\363\240[\200-\201][\200-\277]/, "", s)
		gsub(/\341\205[\237\240]|\343\205\244|\357\276\240|\342\240\200/, "", s)
		gsub(ENVIRON["SAFE_CF"], "", s)
		sub(/^[ \t]+/, "", s); sub(/[ \t]+$/, "", s)
		printf "%s", s
	}'
}
# PATH's ~-form cut as _cut_path cuts it, through typed_note_cut's --cwd rule (each byte escaped, so a blank or a
# quote stays in the one word; a newline reads as a blank); empty when nothing in it is cut (B13 round 41 C2063)
config_shown() { # PATH
	local t r tilde='~'
	case "$1" in "$HOME"/*) t="$tilde/${1#"$HOME"/}" ;; *) t="$1" ;; esac
	r="$(printf -- '--cwd %s\n' "$(printf '%s' "$t" | LC_ALL=C tr '\n' ' ' | LC_ALL=C sed 's/./\\&/g')" | typed_note_cut)" || return 0
	r="${r#--cwd }"
	case "$r" in *"<path>"*) printf '%s' "$r" ;; esac
}
# The agentsync report's CloudStorage listing (setup_report.cloud_folder_names), for the shell report's pairs:
# every folder at depth 2 and 3 under each ~/Library/CloudStorage provider, names only (find reads directory
# entries; no file is opened), hidden ones pruned, no link followed (no -L), each provider under with_timeout
# within 3 s in all, as the agentsync report's _LISTING_S bounds its own. Line 1 is `ok`, or `unread` when a
# find ran out of time (a denied folder is listed as far as it can be, as os.scandir's OSError leaves it out);
# then each path, NUL-separated as find wrote it, one a line with each backslash doubled and a newline as \n
# (printf %b reads it back, every other byte as it is), in Python's order:
# provider, then each depth-2 name followed by its depth-3 names, each level sorted by its bytes (LC_ALL=C), a
# name before any longer name it starts, at most 2000 (_LISTING_MAX). An unread listing lists nothing, as the
# agentsync report registers none (B13 round 44 ruling 172, C2669).
# shellcheck disable=SC2016 # an awk program: awk reads its $ fields
CLOUD_ORDER_AWK='BEGIN { for (i = 1; i < 256; i++) ord[sprintf("%c", i)] = i }
	function hex(s,    i, o) { o = ""; for (i = 1; i <= length(s); i++) o = o sprintf("%02x", ord[substr(s, i, 1)]); return o }
	function unesc(s,    o, i, ch) { # the name as find wrote it: \\ a backslash, \n a newline
		o = ""
		for (i = 1; i <= length(s); i++) { ch = substr(s, i, 1); if (ch == "\\") { ch = substr(s, ++i, 1); if (ch == "n") ch = "\n" } o = o ch }
		return o
	}
	index($0, cs) == 1 {
		n = split(unesc(substr($0, length(cs) + 1)), c, "/")
		if (n < 2 || n > 3) next
		k = hex(c[1]) " " hex(c[2]); if (n == 3) k = k " " hex(c[3])
		print k "\t" $0
	}'
cloud_listing() {
	local cs="$HOME/Library/CloudStorage" e t deadline rc unread="" tmp tab=$'\t'
	tmp="$(tmp_make)" || {
		printf 'unread\n'
		return 0
	}
	deadline=$((SECONDS + 3))
	if [ -d "$cs" ] && [ ! -L "$cs" ]; then
		for e in "$cs"/*; do
			[ -d "$e" ] && [ ! -L "$e" ] || continue
			t=$((deadline - SECONDS))
			if [ "$t" -le 0 ]; then
				unread=1
				break
			fi
			rc=0
			with_timeout "$t" find "$e" -mindepth 1 -maxdepth 2 -name '.*' -prune -o -type d -print0 >>"$tmp" 2>/dev/null || rc=$?
			[ "$rc" -ne 143 ] && [ "$rc" -ne 124 ] || unread=1
		done
	fi
	if [ -n "$unread" ]; then
		printf 'unread\n'
	else
		printf 'ok\n'
		(
			LC_ALL=C
			while IFS= read -r -d '' e; do
				e="${e//\\/\\\\}"
				printf '%s\n' "${e//$'\n'/\\n}"
			done <"$tmp"
		) | LC_ALL=C awk -v cs="$cs/" "$CLOUD_ORDER_AWK" |
			LC_ALL=C sort -t "$tab" -k1,1 | LC_ALL=C cut -f 2- | LC_ALL=C awk 'NR <= 2000'
	fi
	rm -f "$tmp"
}
# The listing as cloud_listing writes it: the report's own copy when write_fallback_report made one, else a new one
cloud_listed() {
	if [ -n "${CLOUD_LISTED_FILE:-}" ] && [ -f "$CLOUD_LISTED_FILE" ]; then cat "$CLOUD_LISTED_FILE"; else cloud_listing; fi
}
redaction_pairs() {
	local cs="$HOME/Library/CloudStorage" n=0 e org f rel part name core tok user mdm line w take u h v pac seen i whole orgs_seen c kept low x links walked lk
	local cfg_cut tilde port k ph b auth sep tail rw keys key m sp top raw folder_keys=$'\n' FUZZY lib_n=0
	local tables=0 ids=" " hp beside own_state own_docs own_cache own_logs fl fuzzy_keys=$'\n' folded_vals=$'\n'
	local cts cfg_ids="" esc_defer="" esc_later="" part_names="" remote_docs eff_docs inbox_at=0 sv ref_docs="" ref_state="" ref_cache="" ref_logs="" head rest bx cand gb pre
	local -a known=() logged_late=(${FOLDERS[@]+"${FOLDERS[@]}"}) words toks segs loose=() listed=() rooted=() placed=() cfgpaths=() parents=()
	# --report-only names no folder: the ones earlier runs added are in sources.toml and in install.log's args
	# (written with printf %q, which read without -r undoes; a $'..' form is unquoted by the loop after it).
	# LC_ALL=C: under a UTF-8 locale BSD sed stops at the first byte that is not UTF-8 and every later line is
	# lost. Both install.log loops hand each argument, unquoted, to logged_source_local. An argument is placed
	# as that run placed it ("~/..." is the home); install.log has no working directory, so a relative one is
	# placed only when it names CloudStorage or one of its entries, else it is shown as <path>.
	logged_source_local() {
		local rel part
		case "$1" in
		\~) logged_late+=("$HOME") ;;
		\~/*) logged_late+=("$HOME/${1#\~/}") rooted+=("$1") ;;
		/*) logged_late+=("$1") rooted+=("$1") ;;
		*Library/CloudStorage/*) logged_late+=("$cs/${1#*Library/CloudStorage/}") ;;
		*)
			rel="${1#./}" # the word as logged stays the loose one: install.log shows "./Name"
			part="${rel%%/*}"
			# "$cs/.." always exists, so a "." or ".." first part ("../docs", "././Notes") would be placed in
			# CloudStorage and its bare last word registered: it is loose, shown as <path>.
			case "$part" in
			"" | . | ..) loose+=("$1") ;;
			*) if [ -e "$cs/$part" ]; then logged_late+=("$cs/$rel"); else loose+=("$1"); fi ;;
			esac
			;;
		esac
	}
	if [ -f "$CONFIG" ]; then
		while IFS= read -r line; do
			# a path naming another account's home is no folder of this Mac: setup_report reads it as None and
			# cuts it with the refused values (B13 round 46 ruling 198), read stripped as Python strips it first, so
			# a decoded \u001c before the ~ is no folder either (B13 round 47 ruling 207, C3303)
			case "$(py_strip "$line")" in \~[!/]*) continue ;; esac
			known+=("$line") cfgpaths+=("$line")
		done < <(config_path_values)
	fi
	if [ -f "$SETUP_LOG" ]; then
		while IFS= read -r line; do
			# shellcheck disable=SC2162 # backslashes are the %q escapes to undo
			read -a words <<<"$line" || true
			take=0
			for w in ${words[@]+"${words[@]}"}; do
				if [ "$take" -eq 1 ]; then
					case "$w" in
					\$\'*) ;; # read split it at its spaces, still quoted: the loop after this one unquotes it whole
					*) logged_source_local "$w" ;;
					esac
				fi
				[ "$w" = --source-local ] && take=1 || take=0
			done
		done < <(LC_ALL=C sed -n 's/.* start install\.sh .* args=\(.*--source-local.*\)$/\1/p' "$SETUP_LOG" 2>/dev/null | LC_ALL=C sort -u)
		# A $'..' word, which read splits and leaves quoted: its bytes. bash 3.2's %q writes one for a byte it
		# finds unprintable (under UTF-8 a curly apostrophe, a dash, an NFD accent, most CJK; under C any
		# non-ASCII name). sed undoes the escaped quote, which %b keeps; %b undoes the rest.
		while IFS= read -r line; do
			line="${line#--source-local \$\'}"
			logged_source_local "$(printf '%b' "${line%\'}")"
		done < <(LC_ALL=C sed -n 's/.* start install\.sh .* args=\(.*--source-local.*\)$/\1/p' "$SETUP_LOG" 2>/dev/null |
			LC_ALL=C grep -oE -e "--source-local \\\$'([^'\\\\]|\\\\.)*'" | LC_ALL=C sed "s/\\\\'/'/g" | LC_ALL=C sort -u)
	fi
	# The folders step 1's lists printed into install.out (the agent saw them and may quote one), as the Python
	# report registers them: read from the file, after the CloudStorage listing above (B13 round 8 J69; round 44
	# C2669). A path is
	# "$cs/<provider>/<name>[/<name>]", with a mark and a space before a folder the config syncs, one inside such a
	# folder or one that holds one: SYNCED_MARK, INSIDE_MARK, CONTAINS_MARK (B13 round 9 K45). Kept apart from the
	# configured ones: a listed name that every drive has or that is coding-agent product words only is not
	# registered, as in the Python report (B13 round 9 K1, K47).
	# Before them, the CloudStorage listing, where the agentsync report registers its own (B13 round 44 ruling
	# 172, C2669: the shell report printed a folder on disk that neither list named, which the agentsync report
	# numbers); printf %b gives back each name's escaped backslash and newline
	local -a clisted=()
	local cshown=""
	while IFS= read -r line; do
		printf -v line '%b' "$line"
		clisted+=("$line")
		# a TAB, LF or CR a space, as config_path_values reads them, so a configured folder's listed twin takes
		# its key and number, and the fuzzy match reads the space as any run of blanks (C2669)
		listed+=("${line//[$'\t\n\r']/ }")
	done < <(cloud_listed | LC_ALL=C sed 1d)
	# a row of step 1's list that spells a listed folder (its escaped form: a control byte, a backslash) is that
	# folder, which the agentsync report decodes to the same name: skipped, so it takes no second number (C2669)
	# B13 round 49 ruling 233 (C3608): in every lossless spelling step 1 has used (list_plain_spellings), so a
	# round 47 row of a folder on disk shares its number, as the agentsync report numbers it
	if [ "${#clisted[@]}" -gt 0 ] && command -v list_plain_spellings >/dev/null 2>&1; then
		cshown="$(for line in "${clisted[@]}"; do printf '%s\n' "${line//$'\n'/$LIST_RS}"; done | list_plain_spellings 2>/dev/null)" || cshown=""
	fi
	while IFS= read -r line; do
		case $'\n'"$cshown"$'\n' in *$'\n'"$line"$'\n'*) continue ;; esac
		listed+=("$line")
	done < <(listed_folder_lines)
	emit_pair() { # VALUE PLACEHOLDER [w] [utf8]: the pair and its printf %q form; with utf8, %q in UTF-8 too
		# a TAB or a newline in a value would split the line-based pair and print the name (install.out's list
		# can carry a raw one): a space, which the fuzzy match reads as any run of blanks (B13 round 20 X75)
		local v="${1//$'\t'/ }" q u
		v="${v//$'\n'/ }"
		set -- "$v" "${@:2}"
		printf '%s\t%s\t%s\n' "$1" "$2" "${3:-}"
		q="$(printf '%q' "$1")"
		[ "$q" = "$1" ] || printf '%s\t%s\t%s\n' "$q" "$2" "${3:-}"
		# install.log's %q is the logging run's locale: under UTF-8 a non-ASCII word is plain ("Café\ Notes"),
		# under C a $'..' word, which redact_stream makes <path> first. So a report written under C needs the
		# UTF-8 form too (B13 R111). bash 3.2 ignores a prefix assignment for a builtin: set inside the $(..).
		[ -n "${4:-}" ] || return 0
		u="$(LC_ALL=en_US.UTF-8 && printf '%q' "$1")"
		[ "$u" = "$1" ] || [ "$u" = "$q" ] || printf '%s\t%s\t%s\n' "$u" "$2" "${3:-}"
	}
	home_flag() { # a home's pair flag: u under /Users/, else t (B13 round 35 C941)
		case "$1" in /Users/*) echo u ;; *) echo t ;; esac
	}
	# A configured path as pathlib reads it (paths.expand), so as doctor and status print it and the Python report
	# registers it: each // and /./ is one /, a trailing / or /. goes, .. stays; a leading // of exactly two
	# slashes stays, as POSIX pathlib keeps it; ~ and a relative path are left as written. Each replacement is a
	# variable: bash 3.2 keeps the backslash of a literal \/ in one (B13 round 43 ruling 157, C2430, C2432)
	pnorm() { # PATH: its parts, // and /./ collapsed, no slash at either end
		local p="/$1/" s=/ d=// o=/./
		while case "$p" in *//* | */./*) true ;; *) false ;; esac; do
			p="${p//$o/$s}"
			p="${p//$d/$s}"
		done
		p="${p#/}"
		printf '%s' "${p%/}"
	}
	path_norm() { # VALUE
		local r
		case "$1" in
		//[!/]*) printf '//%s' "$(pnorm "$1")" ;;
		/*) printf '/%s' "$(pnorm "$1")" ;;
		\~/*)
			r="$(pnorm "${1#\~/}")"
			printf '~%s' "${r:+/$r}"
			;;
		*) printf '%s' "$1" ;;
		esac
	}
	add_pair() { # VALUE PLACEHOLDER [w]: add_forms for a value of 3 or more characters
		[ "${#1}" -ge 3 ] || return 0
		add_forms "$@"
	}
	# A source id or folder part of exactly 2 characters, which add_pair's floor drops, by the hold-value rule (B13
	# round 41 ruling 142, C2071): a two-letter word in capitals ("IT") is matched as written (flag w), so the
	# pronoun "it" stays; any other is a whole word in any case (flag i). fallback_redaction makes the report
	# private only where a two-letter word's placeholder is shown, as setup_report's word_named_shown judges it
	short_pair() { # VALUE PLACEHOLDER
		local low
		[ "${#1}" -eq 2 ] || return 0
		low="$(printf '%s' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
		case "$1" in [[:upper:]][[:upper:]]) if two_letter_word "$low"; then add_forms "$1" "$2" w; return 0; fi ;; esac
		add_forms "$1" "$2" i
	}
	# An escaped spelling (step 1's list, add-source's TOML echo) holding a backslash is matched byte for byte,
	# never fuzzily: the fuzzy pattern reads its backslash as a separator, so `\342\201\240Music` matched from its
	# 342 and printed `\<folder-1>` (B13 round 40 C1802, found by ruling 133's property test). FLAG otherwise.
	spelled_flag() { case "$1" in *\\*) ;; *) printf '%s' "$2" ;; esac; } # SPELLING FLAG
	# B13 round 48 ruling 217 (C3526): a folder's list spellings (step 1's escaped form and its "?" form), while
	# the configured and listed folders register (esc_defer set), wait in esc_later until every name is
	# registered, as setup_report._add_listed aliases an escaped spelling only after its loop (C3082); then
	# esc_flush emits each, a spelling that is another folder's own name under the number of whichever of the two
	# folders registered first, and one emitted before under that earlier number. Emitted at once, an exact `Project\177Ledger` alias of an on-disk DEL folder outweighed the
	# plain `Project\177Ledger` folder's own pair in redact_stream's length sort, whatever the row order.
	esc_alias() { # SPELLING PLACEHOLDER FLAG
		if [ -n "$esc_defer" ]; then esc_later+="$1"$'\t'"$2"$'\t'"$3"$'\n'; else emit_pair "$1" "$2" "$3" utf8; fi
	}
	esc_flush() {
		local v m f got seen=""
		esc_defer=""
		while IFS=$'\t' read -r v m f; do
			[ -n "$v" ] || continue
			case $'\n'"$seen" in *$'\n'"$v"$'\t'*) continue ;; esac
			# the first folder registered of the two: one whose own name is the spelling, or the spelling's own
			got="$(V="$v" M="$m" NAMES="$part_names" LC_ALL=C awk 'BEGIN {
				n = split(ENVIRON["NAMES"], l, "\n")
				for (i = 1; i <= n; i++) {
					t = index(l[i], "\t")
					if (t && (substr(l[i], 1, t - 1) == ENVIRON["V"] || substr(l[i], t + 1) == ENVIRON["M"])) { printf "%s", substr(l[i], t + 1); exit }
				}
				printf "%s", ENVIRON["M"]
			}')"
			seen+="$v"$'\t'"$got"$'\n'
			emit_pair "$v" "$got" "$f" utf8
		done <<<"$esc_later"
		esc_later=""
	}
	# A folder name VALUE as step 1's list, the source-local line and the refusals print it (list_name's escapes:
	# \n, \t, \r, else \ooo per UTF-8 byte), as setup_report.folder_spellings has it (B13 round 38 C1414, ruling
	# 126; round 40 C1802), and in the "?" form an older install.out or friction log holds; LIST_ESC_AWK is set
	# before any report is written. B13 round 49 ruling 233 (C3602, C3637): after today's two, round 47's
	# spellings (C3333: every non-ASCII blank escaped anywhere, octal and "?") and rounds 40 to 46's (no blank:
	# octal, and the "?" form rounds 36 to 39 wrote), ruling 217's order kept: each through esc_alias, as
	# setup_report.folder_spellings lists listed_47, listed_old and the rounds 36 to 46 forms
	list_alias() { # VALUE PLACEHOLDER FLAG
		local v
		[ -n "${LIST_ESC_AWK:-}" ] || return 0
		# one per line: no spelling holds a newline, which each escapes
		while IFS= read -r v; do
			[ -z "$v" ] || [ "$v" = "$1" ] || esc_alias "$v" "$2" "$(spelled_flag "$v" "${3:-}")"
		done <<<"$(LIST_NAME="$1" LC_ALL=C awk "$LIST_ESC_AWK"'BEGIN { s = ENVIRON["LIST_NAME"]; gsub(/\n/, "\036", s)
			for (r = 1; r <= 3; r++) {
				blankrule = (r == 1) ? "" : (r == 2) ? "r47" : "none"
				for (escq = 0; escq <= 1; escq++) {
					v = esc(s)
					# its blanks at either end gone, as Redactor.alias strips a spelling (str.strip): round 47\047s
					# and the blankless forms leave an ASCII space there plain
					while ((k = blank(v, 1)) > 0) v = substr(v, k + 1)
					while ((n = length(v)) > 0) {
						if (substr(v, n, 1) == " ") k = 1
						else if (n >= 2 && blank(v, n - 1) == 2) k = 2
						else if (n >= 3 && blank(v, n - 2) == 3) k = 3
						else break
						v = substr(v, 1, n - k)
					}
					if (v != "" && !(v in seen)) { seen[v] = 1; print v }
				}
			}
			escq = 0; blankrule = "" }')"
	}
	add_forms() { # VALUE PLACEHOLDER [w]: emit_pair for the value as written, in NFC and in NFD, as the Python
		# report matches it: a Finder-made name is NFD on disk and an agent types it NFC, or the reverse.
		# iconv's UTF-8-MAC is macOS's decomposed form; a value that is not UTF-8 adds no other form. Printable
		# ASCII has one form: listed, not a range, which a UTF-8 locale would collate (no iconv run for it).
		# Any length: only a two-letter name part, which short_name screens, comes here without add_pair.
		local v nfc="" nfd="" bare ascii='abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'
		ascii+=' !"#$%&'\''()*+,./:;<=>?@[\]^_`{|}~-'
		# a list row's own text (a name only step 1's list gave, in its octal spelling) in the "?" spelling
		# too, one "?" a character: a lead or single byte's \ooo is "?", the continuation bytes after it go,
		# as setup_report registers both spellings of a name it reads on disk (B13 round 40 C1802)
		case "$1" in
		*\\[0-3][0-7][0-7]*)
			v="$(LIST_NAME="$1" LC_ALL=C awk 'BEGIN { s = ENVIRON["LIST_NAME"]; gsub(/\\[013][0-7][0-7]/, "\001", s)
				gsub(/\001(\\2[0-7][0-7])+/, "\001", s); gsub(/\001/, "?", s); printf "%s", s }')"
			[ "$v" = "$1" ] || esc_alias "$v" "$2" "${3:-}"
			;;
		esac
		# and as add-source's TOML echo writes it (config.toml_string: json.dumps's escapes, DEL as \u007F), in each
		# of the block's CUT_DEL_ESCAPED spellings of DEL, as setup_report._toml_spellings aliases it (B13 round 40
		# ruling 137, C1840 with C1887's shell half): `path = "...\u0001..."` printed the name in clear. A line
		# break toml_string writes raw (CUT_TOML_BREAKS: U+0085, U+2028, U+2029) is also spelled escaped
		# (CUT_TOML_BREAKS_ESCAPED), the raw form kept, as _toml_spellings aliases it (B13 round 41 R41-B1)
		local brk
		brk="$(printf '%b' "${CUT_TOML_BREAKS:-}")"
		case "$1" in
		*[[:cntrl:]\"\\]* | *$'\302\205'* | *$'\342\200\250'* | *$'\342\200\251'*) # a class, never a byte range, which bash collates by the locale (VT and FF fell out)
			while IFS= read -r v; do
				[ -z "$v" ] || [ "$v" = "$1" ] || emit_pair "$v" "$2" "$(spelled_flag "$v" "${3:-}")" utf8
			done <<<"$(TOML_NAME="$1" DEL_FORMS="$CUT_DEL_ESCAPED" BREAKS="$brk" BREAKS_ESC="${CUT_TOML_BREAKS_ESCAPED:-}" LC_ALL=C awk '
			function dels(o,    k, t, r, x) {
				if (!index(o, "\177")) { print o; return }
				for (k = 1; k <= nd; k++) { # DEL in each spelling, by concatenation: a gsub would read its backslash
					t = ""; r = o
					while ((x = index(r, "\177")) > 0) { t = t substr(r, 1, x - 1) d[k]; r = substr(r, x + 1) }
					print t r
				}
			}
			BEGIN {
				for (k = 1; k < 32; k++) e[sprintf("%c", k)] = sprintf("\\u%04x", k)
				e["\b"] = "\\b"; e["\f"] = "\\f"; e["\n"] = "\\n"; e["\r"] = "\\r"; e["\t"] = "\\t"
				e["\\"] = "\\\\"; e["\""] = "\\\""
				s = ENVIRON["TOML_NAME"]; o = ""
				for (k = 1; k <= length(s); k++) { c = substr(s, k, 1); o = o ((c in e) ? e[c] : c) }
				nd = split(ENVIRON["DEL_FORMS"], d, "|")
				dels(o)
				# every break in its escaped spelling (one each today; `,` would part a second), DEL in each of its
				nb = split(ENVIRON["BREAKS"], br, "|"); split(ENVIRON["BREAKS_ESC"], be, "|"); o2 = o
				for (k = 1; k <= nb; k++) {
					split(be[k], sp, ","); t = ""; r = o2
					while (br[k] != "" && sp[1] != "" && (x = index(r, br[k])) > 0) { t = t substr(r, 1, x - 1) sp[1]; r = substr(r, x + length(br[k])) }
					o2 = t r
				}
				if (o2 != o) dels(o2)
			}')"
			;;
		esac
		# B13 round 49 C3609: an ASCII name with a space at a part's edge has the list's `\040` spelling too,
		# so it takes list_alias; any other ASCII name has no list spelling and spawns no awk for one
		case "$1" in
		*[!"$ascii"]*) ;;
		*)
			emit_pair "$@" || return
			case "/$1/" in */\ * | *\ /*) list_alias "$1" "$2" "${3:-}" ;; esac
			return 0
			;;
		esac
		emit_pair "$1" "$2" "${3:-}" utf8
		nfd="$(printf '%s' "$1" | LC_ALL=C /usr/bin/iconv -f UTF-8 -t UTF-8-MAC 2>/dev/null)" || nfd=""
		nfc="$(printf '%s' "$1" | LC_ALL=C /usr/bin/iconv -f UTF-8-MAC -t UTF-8 2>/dev/null)" || nfc=""
		# And without its accents ("Cafe Plans" for "Café Plans", B13 R115): the NFD form without its combining
		# marks, U+0300-U+036F (bytes CC 80-BF, CD 80-AF). Text that mixes NFC and NFD letters is the Python
		# report's alone: a value with k accents would need 2^k pairs here.
		bare="$(printf '%s' "$nfd" | LC_ALL=C sed "s/$(printf '\314')[$(printf '\200')-$(printf '\277')]//g;s/$(printf '\315')[$(printf '\200')-$(printf '\257')]//g")"
		[ "$bare" != "$nfd" ] || bare=""
		[ "$nfc" != "$nfd" ] || nfc=""
		for v in "$nfd" "$nfc" "$bare"; do
			[ -z "$v" ] || [ "$v" = "$1" ] || emit_pair "$v" "$2" "${3:-}" utf8
		done
		list_alias "$1" "$2" "${3:-}"
		# and as text.safe_text prints it, its blanks at either end gone, as setup_report._alias_escaped aliases
		# it (B13 round 38 C1439, ruling 126): one word that is a generic folder or product word (C1635, checked
		# first: the report stays public) or a report word (fallback_redaction makes it private only) is no pair
		v="$(safe_shown "$1")"
		case "$v" in
		"$1" | ? | "") return 0 ;;
		*[\ _-]*) ;;
		*) if generic_folder "$v" || agent_words_name "$v" || report_word "$(recase lower "$v")"; then return 0; fi ;;
		esac
		emit_pair "$v" "$2" "${3:-}" utf8
	}
	# A folder's or an organisation's pair is matched as the Python report's fuzzy mode matches it (B13 round 10
	# L66): in any case and with any separator or none between its words, as a whole word (redact_stream's flag
	# f). Flag j for a name of two or more words that run together spell a report word ("Ho Me"): only with a
	# separator or a CamelCase boundary between them, as setup_report's joined mode. Sets FUZZY.
	fuzzy_flag() { # VALUE
		local low
		FUZZY=f
		case "$1" in
		*[\ _-]* | *[[:lower:]][[:upper:]]* | *[[:digit:]][[:upper:]]*) ;;
		*) V="$1" CUT_SEP_ERE="${CUT_SEP_ERE:-}" LC_ALL=C awk "$SEP_RUN_AWK"'BEGIN { m = sepmb(); exit !(m != "" && match(ENVIRON["V"], m)) }' || return 0 ;; # a multibyte blank (C3405)
		esac
		low="$(V="$1" CUT_SEP_ERE="${CUT_SEP_ERE:-}" LC_ALL=C awk 'BEGIN { v = ENVIRON["V"]; e = ENVIRON["CUT_SEP_ERE"]
			if (e != "" && (k = index(e, "]|"))) gsub(substr(e, k + 2, length(e) - k - 2), "", v); printf "%s", v }' |
			LC_ALL=C tr -d ' \t_\\-' | LC_ALL=C tr '[:upper:]' '[:lower:]')"
		! report_word "$low" || FUZZY=j
	}
	recase() { # upper|lower TEXT, as Python's str.upper and str.lower write it ("ÅL" for "Ål"): tr in UTF-8,
		# byte-wise for TEXT that is not UTF-8 (where tr in UTF-8 stops). bash 3.2 has no ${x^^}.
		local from='[:lower:]' to='[:upper:]' out
		[ "$1" = upper ] || { from='[:upper:]' && to='[:lower:]'; }
		out="$(printf '%s' "$2" | LC_ALL=en_US.UTF-8 tr "$from" "$to" 2>/dev/null)" && printf '%s' "$out" && return 0
		printf '%s' "$2" | LC_ALL=C tr "$from" "$to"
	}
	capital() { # WORD: its first letter as written, the rest lower case ("Doe" for "DOE"), as str.capitalize
		printf '%s%s' "${1:0:1}" "$(recase lower "${1:1}")"
	}
	name_forms() { # $@: words, joined by a space, -, _ or nothing; as written, lower and upper case, and each
		# word capitalised ("Jane Li" for "LI, JANE", as the Python report's case-insensitive forms match): <name>
		local s v c x
		local -a caps=()
		for x in "$@"; do caps+=("$(capital "$x")"); done
		for s in ' ' - _ ''; do
			v=""
			c=""
			for x in "$@"; do v="${v:+$v$s}$x"; done
			for x in "${caps[@]}"; do c="${c:+$c$s}$x"; done
			if [ -z "$s" ] && [ "$#" -ge 2 ] && report_word "$(recase lower "$v")"; then
				# run together they spell a report word: only a CamelCase join is the name (B13 round 4 Q72)
				for x in "$v" "$c"; do
					case "$x" in *[[:lower:]][[:upper:]]*) add_pair "$x" "<name>" w ;; esac
				done
				continue
			fi
			add_pair "$v" "<name>" w
			add_pair "$(recase lower "$v")" "<name>" w
			add_pair "$(recase upper "$v")" "<name>" w
			add_pair "$c" "<name>" w
		done
	}
	if [ -n "${TMPDIR:-}" ] && [ -d "$TMPDIR" ]; then # this account's per-user temp folder links reports
		add_pair "$(cd "$TMPDIR" && pwd -P)" "<tmp>"
		add_pair "${TMPDIR%/}" "<tmp>"
	fi
	# the home as pwd -P gives it (/private/tmp/... for a /tmp home) is ~ too, as in the Python report: the $HOME
	# pair alone matched inside it and left `/private~/` (B13 round 32 C658's (a))
	# This home's literal wins only where the home ends (flag t, Python's trail: `/Users/dana.old`, `-1` and `_x`
	# are another home), and a home under /Users/ only where a `/`, the line end, `\"` or a byte of
	# setup_report._CUT_BYTES follows (flag u: `/Users/dana\ 1`, printf %q's form, `/Users/dana:x` and a no-break
	# space after it are another home; a blank still ends it; a home elsewhere keeps t, so it never prints whole), as
	# setup_report.Redactor._compile trails it (B13 round 35 ruling 102, C939, C941; round 36 ruling 112, C1017)
	hp="$(cd "$HOME" 2>/dev/null && pwd -P || true)"
	[ -z "$hp" ] || [ "$hp" = "$HOME" ] || add_pair "$hp" "~" "$(home_flag "$hp")"
	add_pair "$HOME" "~" "$(home_flag "$HOME")"
	# a config path other than the default (AGENTSYNC_CONFIG, relative under --cwd or absolute, under the cwd or
	# not) reads as _cut_path cuts its ~-form on every line that echoes it, `- config:`, `Not run:` and `debug:
	# config` included: as written, as ~ and as debug_path's escaped form (B13 round 41 ruling 142, C2063), each
	# to its path token's end (flag c; B13 round 42 ruling 147, C2290)
	if [ -n "${CONFIG:-}" ] && [ "$CONFIG" != "$HOME/agent-context/sources.toml" ]; then
		tilde='~' cfg_cut="$(config_shown "$CONFIG")"
		if [ -n "$cfg_cut" ]; then
			add_pair "$CONFIG" "$cfg_cut" c
			case "$CONFIG" in "$HOME"/*) add_pair "$tilde/${CONFIG#"$HOME"/}" "$cfg_cut" c ;; esac
			add_pair "$(LC_ALL=C && debug_path "$CONFIG")" "$cfg_cut" c
			add_pair "$(LC_ALL=en_US.UTF-8 && debug_path "$CONFIG")" "$cfg_cut" c # as a UTF-8 run writes it (C2671)
		fi
	fi
	# a configured [convert] pandoc_path strictly under this home (as HOME gives it, or pwd -P) reads as the config
	# path does, ~/<path>, in every spelling the pandoc line and doctor write or an agent pastes: as written, both
	# absolute forms, ~/, debug_path and doctor._shell_path's ~/'..', ~/".." and '\'' splice; one elsewhere
	# (/opt/homebrew/bin/pandoc) names no person and stays, as setup_report._add_pandoc_cut cuts it (B13 round 43
	# ruling 157, C2432)
	# (as written, and as pathlib reads it: a // or /./ in it is one /, which every printer writes)
	while IFS=$'\t' read -r k v; do
		# the reader wrote the value escaped (its third word): tv is the value as tomllib reads it, decoded once
		# here (never printf %b), and v the copy whose TAB and newline are a space, as the pair format carries it
		# and every plain and quoted spelling below is registered from (B13 round 45 ruling 189, C2880 with C2914)
		tv="$(V="$v" LC_ALL=C awk 'BEGIN {
			v = ENVIRON["V"]; o = ""
			while ((i = index(v, "\\")) > 0) {
				e = substr(v, i + 1, 1); o = o substr(v, 1, i - 1) (e == "t" ? "\t" : e == "n" ? "\n" : e); v = substr(v, i + 2)
			}
			printf "%s.", o v
		}')"
		tv="${tv%.}"
		v="${tv//$'\t'/ }"
		v="${v//$'\n'/ }"
		# as written, for the echo pairs, its blanks off both ends (a multi-line value's closing newline is one, a
		# pair ending in a blank ate the one after the path, and the agentsync report keeps a padded echo's lead);
		# then as config._str strips it, then pathlib (C2698)
		raw="${v%"${v##*[! ]}"}"
		raw="${raw#"${raw%%[! ]*}"}"
		v="$(py_strip "$v")"
		[ -n "$v" ] || continue
		v="$(path_norm "$v")"
		u="$v"
		case "$u" in \~) u="$HOME" ;; \~/*) u="$HOME/${u#\~/}" ;; esac
		case "$u" in
		"$HOME"/?*) rw="${u#"$HOME"/}" ;;
		*) if [ -n "$hp" ] && [ "$hp" != / ]; then case "$u" in "$hp"/?*) rw="${u#"$hp"/}" ;; *) continue ;; esac; else continue; fi ;;
		esac
		[ "$HOME" != / ] || continue
		tilde='~' cfg_cut="$(config_shown "$HOME/$rw")"
		[ -n "$cfg_cut" ] || continue
		x="'" sep="'\\''"
		# debug_path as a C run and a UTF-8 run write it, bash 3.2's %q following the locale (C2671)
		for w in "$raw" "$v" "$HOME/$rw" ${hp:+"$hp/$rw"} "$tilde/$rw" "$(LC_ALL=C && debug_path "$HOME/$rw")" \
			"$(LC_ALL=en_US.UTF-8 && debug_path "$HOME/$rw")" "$tilde/'$rw'" "$tilde/\"$rw\"" \
			"$tilde/'${rw//$x/$sep}'"; do
			add_pair "$w" "$cfg_cut" c
		done
		# the true value as debug_path writes it under each locale, a TAB or newline in it an escape of its $'..'
		# (never a raw byte in a pair), as setup_report._dollar_q_forms registers it from the real path: a folder
		# whose blanks mix a TAB and a space matched neither guess below (C2880 with C2914)
		t="$(py_strip "$tv")"
		t="$(path_norm "$t")"
		case "$t" in \~) t="$HOME" ;; \~/*) t="$HOME/${t#\~/}" ;; esac
		case "$t" in
		"$HOME"/?*) t="${t#"$HOME"/}" ;;
		*) if [ -n "$hp" ] && [ "$hp" != / ]; then case "$t" in "$hp"/?*) t="${t#"$hp"/}" ;; *) t="" ;; esac; else t=""; fi ;;
		esac
		if [ -n "$t" ] && [ "$t" != "$rw" ]; then
			for w in "$(LC_ALL=C && debug_path "$HOME/$t")" "$(LC_ALL=en_US.UTF-8 && debug_path "$HOME/$t")"; do
				add_pair "$w" "$cfg_cut" c
			done
		fi
		# the reader made a TAB a space (the pair format), so a TAB at a blank, as doctor and debug_path write it
		# ($'..\t..', escaped, never a raw TAB in a pair), is registered too; flag c matches a raw TAB at a blank
		# (redact_stream's tsp) (B13 round 44 ruling 171, C2671)
		case "$rw" in *" "*)
			t="$HOME/${rw// /$'\t'}"
			for w in "$(LC_ALL=C && debug_path "$t")" "$(LC_ALL=en_US.UTF-8 && debug_path "$t")"; do
				case "$w" in *$'\t'*) ;; *) add_pair "$w" "$cfg_cut" c ;; esac
			done
			;;
		esac
	done < <(agentsync_dir_values convert pandoc_path esc)
	for w in ${loose[@]+"${loose[@]}"}; do # only as the argument: a short relative name is also a common word
		v="$(printf '%q' "$w")"
		printf '%s\t%s\t\n' "--source-local $v" "--source-local <path>"
		u="$(LC_ALL=en_US.UTF-8 && printf '%q' "$w")" # as a UTF-8 run logged it (emit_pair, B13 R111)
		[ "$u" = "$v" ] || printf '%s\t%s\t\n' "--source-local $u" "--source-local <path>"
		u="$(shown_arg "$w")" # as a NEXT's re-run shows it (B13 round 16 T35)
		[ "$u" = "$v" ] || printf '%s\t%s\t\n' "--source-local $u" "--source-local <path>"
	done
	if [ -d "$cs" ] || [ "${#cfgpaths[@]}" -gt 0 ]; then # a configured tenant with no CloudStorage left (C1862)
		# The organisation, team or account after the app's name ("<app>-<domain>", as setup_report._org_of
		# reads it): not a bare app name, Personal, Business or Work, nor a name repeating the app's (Box-Box).
		# An account's email address too (GoogleDrive-<address>): the shell has no email pattern. An organisation
		# already registered takes no second number (OneDrive-X and OneDrive-SharedLibraries-X; B13 round 3
		# R44), nor another spelling of it (B13 round 10 L66: its pair is matched as Python's fuzzy mode).
		# OneDrive's entries first, so <org-1> is the OneDrive organisation, and a symlink is no organisation: its
		# own name is registered whole, after the organisations, as a <link-N>, a dangling one too (B13 round 17
		# U61, as setup_report._build_redactor since round 16 T40)
		orgs_seen=$'\n'
		links=() walked=$'\n'
		org_entry() { # ENTRY: one provider folder's name, on disk or a configured source's
			local e="$1"
			case "$e" in
			*-*) ;;
			*) return 0 ;;
			esac
			org="${e#*-}"
			org="${org#SharedLibraries-}"
			case "$org" in
			"${e%%-*}" | "" | [Pp]ersonal | [Pp]ersonal\ * | [Bb]usiness | [Ww]ork) return 0 ;;
			esac
			if [ -L "$cs/$e" ]; then
				links+=("$e")
				return 0
			fi
			low="$(recase lower "$org")"
			if [ "${org#* }" = "$org" ] && context_org_word "$low"; then
				# a word the report prints ("Link"): in each entry's own name (and its %q form) and the domains
				# only, never the word in the report's own sentences (B13 round 5 F42, F55), as setup_report's
				# context mode. Every entry gets its pair; only the number is shared (OneDrive-X, -SharedLibraries-X)
				x="$(printf '%s' "$orgs_seen" | O="$org" LC_ALL=C awk -F '\t' '$1 == ENVIRON["O"] && NF == 2 { print $2; exit }')"
				if [ -z "$x" ]; then
					n=$((n + 1))
					x="$n"
					orgs_seen+="$org	$n"$'\n'"$org"$'\n'
					for c in .sharepoint.com -my.sharepoint.com .onmicrosoft.com; do add_pair "$low$c" "<org-$n>$c"; done
				fi
				add_pair "$e" "${e%"$org"}<org-$x>"
				return 0
			fi
			case "$orgs_seen" in *$'\n'"$org"$'\n'*) return 0 ;; esac
			# another spelling of one (GoogleDrive-CONTOSO beside Box-Contoso) takes the number it has, as the
			# Python report's _norm key (B13 round 10 L66), and still a pair of its own: an accented spelling
			# or one with other separators is no match of the first one's pattern
			k="~$(id_key "$org")"$'\t'
			case "$orgs_seen" in
			*$'\n'"$k"*)
				x="${orgs_seen#*$'\n'"$k"}"
				x="${x%%$'\n'*}"
				;;
			*)
				n=$((n + 1))
				x="$n"
				;;
			esac
			orgs_seen+="$org"$'\n'"$k$x"$'\n'
			fuzzy_flag "$org"
			# flag o: an organisation matched everywhere is also cut out of a longer word at a CamelCase, digit or
			# leading-capital boundary (ContosoGroup, Contoso2026, AcmeContoso), as setup_report's org mode (B13
			# round 11 M50); a report word too, which then makes the report private only (round 18 V1: one left
			# whole-word printed in clear inside a longer word, MyStatusTeam). A joined name (flag j) stays as it is
			[ "$FUZZY" != f ] || FUZZY=o
			add_pair "$org" "<org-$x>" "$FUZZY"
		}
		for e in "$cs"/OneDrive-* "$cs"/*; do
			[ -e "$e" ] || [ -L "$e" ] || continue
			case "$walked" in *$'\n'"$e"$'\n'*) continue ;; esac
			walked+="$e"$'\n'
			org_entry "$(basename "$e")"
		done
		# then each configured source's provider folder, from sources.toml, in config order, whether or not it
		# is on disk, as setup_report._build_redactor registers _org_of of every configured source under
		# CloudStorage: a signed-out tenant (its provider folder gone) printed in clear in every line that
		# named it, where the agentsync report numbered it (B13 round 40 C1862). Same body, same numbering:
		# what is on disk first, OneDrive first
		for e in ${cfgpaths[@]+"${cfgpaths[@]}"}; do
			case "$e" in \~/*) e="$HOME/${e#\~/}" ;; esac
			case "$e" in "$cs"/?*) e="${e#"$cs"/}" ;; *) continue ;; esac
			e="$cs/${e%%/*}"
			case "$walked" in *$'\n'"$e"$'\n'*) continue ;; esac
			walked+="$e"$'\n'
			org_entry "${e##*/}"
		done
		# a link named as an organisation is that organisation's (OneDrive-Contoso (1) beside OneDrive-Contoso): a
		# word-named one is matched only in its entries' names, so the link's name takes its pair (F42, F55)
		lk=0
		for e in ${links[@]+"${links[@]}"}; do
			org="${e#*-}"
			org="${org#SharedLibraries-}"
			case "$orgs_seen" in *$'\n'"~$(id_key "$org")"$'\t'*) continue ;; esac
			x="$(printf '%s' "$orgs_seen" | O="$org" LC_ALL=C awk -F '\t' '$1 == ENVIRON["O"] && NF == 2 { print $2; exit }')"
			if [ -n "$x" ]; then
				add_pair "$e" "${e%"$org"}<org-$x>"
				continue
			fi
			lk=$((lk + 1))
			add_pair "$e" "<link-$lk>"
		done
	fi
	# VALUE PLACEHOLDER [fuzzy]: the value as setup_report.Redactor._known finds it again for a later id (B13
	# round 42 ruling 149, C2233): its folded form, and its fuzzy key (id_key) when it was registered fuzzily
	# with 3 or more characters, a two-letter word in capitals neither (it is matched as written, C2071)
	# VALUE: its fuzzy key as setup_report._norm reads it, every CUT_SEP byte (a control byte too) dropped
	fuzzy_key() {
		id_key "$(V="$1" CUT_SEP="$CUT_SEP" CUT_SEP_ERE="${CUT_SEP_ERE:-}" LC_ALL=C awk "$SEP_RUN_AWK"'BEGIN { v = ENVIRON["V"]; gsub(sepere(), "", v); printf "%s", v }')"
	}
	# PLACEHOLDER KEY: a two-letter word that is no library but lands on a <library-N> (a folder part `it` or
	# `IT` under library IT, a source id `it`) is a short value there, as setup_report.Redactor.add marks it:
	# where that placeholder shows, fallback_redaction makes the report private, the library alone never
	# (B13 round 44 ruling 172, C2670). A subshell's variable never reaches it, so the mark is a file.
	lib_short_mark() {
		case "$1" in "<library-"*) ;; *) return 0 ;; esac
		[ "${#2}" -eq 2 ] && two_letter_word "$(recase lower "$2")" || return 0
		[ -z "${LIB_SHORT_FILE:-}" ] || printf '%s\n' "$1" >>"$LIB_SHORT_FILE"
	}
	# PLACEHOLDER: a configured project folder's <folder-N> registered fuzzily (flag f, as a cloud folder's), which
	# the legend's project-folder clause reads from the same file, tagged so lib_short_has never matches it (B13
	# round 47 ruling 207, C3289): its flag no longer tells it from a cloud folder's
	project_mark() { [ -z "${LIB_SHORT_FILE:-}" ] || printf 'project\t%s\n' "$1" >>"$LIB_SHORT_FILE"; }
	# VALUE PLACEHOLDER [fuzzy] [lib]: lib for a library's own registration, whose folded value Python's _folded
	# holds whatever its length, so a later id or folder `it` finds <library-N> (B13 round 44 ruling 172, C2670)
	hidden_by() {
		local low
		low="$(recase lower "$1")"
		case "$1" in [[:upper:]][[:upper:]]) [ "${4:-}" = lib ] || ! two_letter_word "$low" || return 0 ;; esac
		case "$folded_vals" in *$'\n'"$low"$'\t'*) ;; *) folded_vals+="$low"$'\t'"$2"$'\n' ;; esac
		[ "${3:-}" = fuzzy ] && [ "${#1}" -ge 3 ] || return 0
		case "$1" in */*) return 0 ;; esac
		low="$(fuzzy_key "$1")"
		[ "${#low}" -ge 3 ] || return 0
		case "$fuzzy_keys" in *$'\n'"$low"$'\t'*) ;; *) fuzzy_keys+="$low"$'\t'"$2"$'\n' ;; esac
	}
	# The configured folders first, then the listed ones, as the Python report registers them. One number per
	# folder (B13 round 9 K4): a name found in two places (configured and listed), a parent counted again by a
	# nested listed path, or another spelling of it (id_key, setup_report._norm's sharing) takes the number it
	# has; each spelling still gets its own pair, all matched in any case and with any separator (flag f, B13
	# round 10 L66). A listed name skipped takes no number. folder_keys maps each key to the placeholder it took.
	# The first part under a OneDrive-SharedLibraries-<org> folder is a SharePoint library, <library-N> from a
	# counter of its own, as setup_report numbers a configured, a listed (depth 2) and a vanished source's
	# library; the first registration of a name wins whichever kind it took, as Redactor._known finds it, so a
	# library and a folder of one name read one placeholder in both reports (B13 round 43 ruling 159, C2471). A
	# LATE path (the --source-local words of install.log) is numbered by both reports after every other value
	# (setup_report._logged_cloud_folders, B13 round 44 C2668), its first part a library only when the path is a
	# folder on disk, the same rule on both sides (C2471; B13 round 45 C2916)
	folder_parts() { # listed|late|"" PATH...: listed for step 1's list, late for install.log's words
		local only="$1" f rel part whole k lib first new
		shift
		for f in "$@"; do
			case "$f" in
			"$cs"/*/*) rel="${f#"$cs"/*/}" ;;
			*) continue ;;
			esac
			lib=""
			case "$only:${f#"$cs"/}" in
			late:OneDrive-SharedLibraries-*/*) [ ! -d "$f" ] || lib=1 ;;
			late:*) ;;
			*:OneDrive-SharedLibraries-*/*) lib=1 ;;
			esac
			while [ -n "$rel" ]; do
				part="${rel%%/*}"
				[ "$part" = "$rel" ] && rel="" || rel="${rel#*/}"
				first="$lib" lib=""
				# a listed or late name that every drive has or that is coding-agent product words only takes no
				# number, under report_cuts' one skip, as the agentsync report registers install.log's words (B13
				# round 44 ruling 172, C2668: the shell numbered `Copilot` and `Documents` from install.log)
				[ "$only" = "" ] || ! { generic_folder "$part" || agent_words_name "$part"; } || continue
				k="$(id_key "$part")" new=""
				case "$folder_keys" in
				*$'\n'"$k"$'\t'*)
					m="${folder_keys#*$'\n'"$k"$'\t'}"
					m="${m%%$'\n'*}"
					[ -n "$first" ] || lib_short_mark "$m" "$k"
					;;
				*)
					new=1
					if [ -n "$first" ]; then
						lib_n=$((lib_n + 1))
						m="<library-$lib_n>"
					else
						n=$((n + 1))
						m="<folder-$n>"
					fi
					folder_keys+="$k"$'\t'"$m"$'\n'
					;;
				esac
				fuzzy_flag "$part"
				whole="$FUZZY"
				if generic_folder "$part"; then whole=w; fi # "Documents" is kept inside "MyDocuments", byte for byte
				add_pair "$part" "$m" "$whole"
				part_names+="$part"$'\t'"$m"$'\n' # C3526: a name esc_flush gives its number to
				# a library new here is registered fuzzily, so in any case, a two-letter one too: setup_report
				# applies the two-letter-word rule to a folder, never a library, so a library `IT` is cut in any
				# case where a folder `IT` keeps the pronoun `it` (B13 round 43 C2471)
				if [ -n "$first" ] && [ -n "$new" ]; then
					[ "${#part}" -ne 2 ] || add_forms "$part" "$m" i
				else
					short_pair "$part" "$m"
				fi
				hidden_by "$part" "$m" fuzzy ${first:+${new:+lib}}
			done
		done
	}
	n=0
	esc_defer=1
	folder_parts "" ${known[@]+"${known[@]}"}
	folder_parts listed ${listed[@]+"${listed[@]}"}
	esc_flush
	# A folder outside CloudStorage (a project checkout), configured or a vanished source's, as
	# setup_report._project_values registers it (B13 round 18 V46: the shell printed both in clear): below the
	# home folder, the path from its first part that names something, and that part alone, each in any case
	# and as a whole word (flag i); leading parts that are generic_home_dir, start with a dot, or are
	# agent_words_name with more parts after them are skipped, so "Projects" stays a word. Anywhere else, the
	# whole path. Never agentsync's own: the inbox and the folder beside the docs repo (unless that folder is a
	# generic one, or the home itself), as the Python report's "own".
	hp="$(cd "$HOME" 2>/dev/null && pwd -P || true)"
	own_state="" own_docs="" own_cache="" own_logs=""
	# each as pathlib reads it (path_norm), as doctor and status print it and the Python report registers it
	while IFS=$'\t' read -r k v; do
		sv="$(py_strip "$v")"
		v="$(path_norm "$sv")" # as config._str strips it, then pathlib (C2698)
		# a value naming another account's home (~name) paths.expand refuses: its default stands in, as
		# setup_report._unloaded_config's folder() gives it, and the value is cut below (B13 round 46 ruling 198)
		case "$sv" in \~[!/]*)
			case "$k" in state_dir) ref_state="$sv" ;; docs_repo) ref_docs="$sv" ;; cache_dir) ref_cache="$sv" ;; log_dir) ref_logs="$sv" ;; esac
			continue
			;;
		esac
		case "$k" in state_dir) own_state="$v" ;; docs_repo) own_docs="$v" ;; cache_dir) own_cache="$v" ;; log_dir) own_logs="$v" ;; esac
	done < <(agentsync_dir_values)
	# sources.toml's state with its source table, read once: the id registry and the docs repo below read it
	cts="$(config_toml_state sources)"
	# the docs repo whose git remotes the report reads, as setup_report reads cfg.docs_repo: the configured one,
	# in place of the default and never beside it, so a leftover ~/agent-context/docs of another host moves no
	# number (B13 round 46 ruling 199, C3054); the default where the agentsync report reads it, for a config that
	# does not parse (_RawConfig) or a value naming another account's home (ruling 198)
	# one docs value for every docs-derived read (B13 round 47 ruling 206, C3324): the configured one, or the
	# default for a file that does not parse, as setup_report reads it; the remotes, the folder beside it and the
	# C2430 block below each read it, and the own_docs registrations keep the configured value
	eff_docs="$own_docs"
	[ "${cts%%$'\n'*}" != unparsed ] || eff_docs=""
	remote_docs="${eff_docs:-$HOME/agent-context/docs}"
	case "$remote_docs" in \~) remote_docs="$HOME" ;; \~/*) remote_docs="$HOME/${remote_docs#\~/}" ;; \~*) remote_docs="$HOME/agent-context/docs" ;; esac
	remote_docs="${remote_docs%/}"
	beside="${eff_docs:-$HOME/agent-context/docs}"
	case "$beside" in \~) beside="$HOME" ;; \~/*) beside="$HOME/${beside#\~/}" ;; esac
	beside="${beside%/}"
	beside="${beside%/*}"
	own_folder() { # PATH: agentsync's own
		case "$1" in "$beside/inbox" | "$beside/inbox/"*) return 0 ;; esac
		[ "$beside" != "$HOME" ] && [ "$beside" != "$hp" ] || return 1
		generic_home_dir "$(recase lower "${beside##*/}")" && return 1
		case "$1" in "$beside" | "$beside/"*) return 0 ;; esac
		return 1
	}
	resolved_into() { # PATH: into resolved_out, as os.path.realpath reads it, not strict (B13 round 47 ruling 206,
		# C3245): pwd -P where `cd -P` enters it; else the path under its parent resolved the same way, a last part
		# `..` dropped by text against that parent as pathlib drops it, and a link there read with readlink, a
		# relative target taken against the link's own resolved folder, and walked again. A link seen again in the
		# walk, or the 40 hops resolved() allows (ELOOP's cap) spent, is a loop: its first hop's target stands, that
		# hop's folder resolved and its last part kept, as lane RA reads it. One budget for every nested walk, so
		# two links that each name the other's folder end too.
		local p="$1" d b q t first="" seen=$'\n' hops=0
		while :; do
			resolved_out="$(cd -P "$p" 2>/dev/null && pwd -P || true)"
			[ -z "$resolved_out" ] || return 0
			case "$p" in */*) d="${p%/*}" b="${p##*/}" ;; *) d=. b="$p" ;; esac
			[ -n "$d" ] || d=/
			if [ "$d" = "$p" ]; then
				resolved_out="$p"
				return 0
			fi
			resolved_into "$d"
			case "$b" in
			"" | .) return 0 ;;
			..)
				q="${resolved_out%/*}"
				resolved_out="${q:-/}"
				return 0
				;;
			esac
			q="${resolved_out%/}/$b"
			[ "$hops" -ne 1 ] || [ -n "$first" ] || first="$q"
			resolved_out="$q"
			[ -L "$q" ] || return 0
			case "$seen" in *$'\n'"$q"$'\n'*) resolved_out="${first:-$q}" && return 0 ;; esac
			if [ "$resolved_hops" -le 0 ]; then
				resolved_out="${first:-$q}"
				return 0
			fi
			resolved_hops=$((resolved_hops - 1)) hops=$((hops + 1))
			seen+="$q"$'\n'
			t="$(readlink "$q" 2>/dev/null || true)"
			[ -n "$t" ] || return 0
			case "$t" in /*) p="$t" ;; *) p="${q%/*}/$t" ;; esac
		done
	}
	resolved() { # PATH: resolved_into's path, printed
		resolved_hops=40
		resolved_into "$1"
		printf '%s\n' "$resolved_out"
	}
	# The kept inbox's targets that are not agentsync's own, as setup_report._build_redactor reads them (B13 round
	# 46 ruling 199, C3055 with lane RA's review rows): ~/agent-context/inbox resolved, the kept inbox only (an
	# inbox source elsewhere stays a project); inside the folder beside the docs repo it is agentsync's own, unless
	# that folder is a generic container or the home, where the person's own folders live; one under CloudStorage is
	# left to its cloud parts. A configured folder under one is no project (the loop below), and each is
	# registered through own_folder_values after the own folders and the inbox block (makes worse True for
	# registering every source's resolved path, which cut the bare `inbox` of a link to ~/Documents/inbox).
	local -a inbox_targets=()
	gb=0
	{ generic_home_dir "$(recase lower "${beside##*/}")" || [ "$beside" = "$HOME" ] || [ "$beside" = "$hp" ]; } && gb=1
	bx="$(resolved "$beside")" # as the target is read, so a folder beside that no cd enters still matches
	while IFS= read -r cand; do
		[ -n "$cand" ] || continue
		case "$cand" in "$cs" | "$cs"/* | "$hp/Library/CloudStorage" | "$hp/Library/CloudStorage/"*) continue ;; esac
		if [ "$gb" -eq 0 ]; then
			case "$cand" in "$beside" | "$beside"/* | "${bx:-$beside}" | "${bx:-$beside}"/*) continue ;; esac
		fi
		# never the home, its physical path or a generic container (~/Documents, ~/Desktop): every configured
		# folder there is the person's project, registered as if no inbox linked there (B13 round 47 ruling 206,
		# C3242), as setup_report skips such a kept target
		[ "$cand" != "$HOME" ] && [ "$cand" != "$hp" ] || continue
		! generic_home_dir "$(recase lower "${cand##*/}")" || continue
		for x in ${inbox_targets[@]+"${inbox_targets[@]}"}; do [ "$x" != "$cand" ] || continue 2; done
		inbox_targets+=("$cand")
	done < <(resolved "$beside/inbox")
	under_inbox_target() { # PATH: 0 when it lies under one of inbox_targets, as written (~ expanded) or resolved;
		# inbox_at then 1 when it is the inbox itself: a target, or beside/inbox as written (B13 round 47 C3242)
		local p="$1" r t
		inbox_at=0
		case "$p" in \~) p="$HOME" ;; \~/*) p="$HOME/${p#\~/}" ;; esac
		while [ "${p%/}" != "$p" ] && [ "$p" != / ]; do p="${p%/}"; done
		[ "$p" != "$beside/inbox" ] || inbox_at=1
		[ "${#inbox_targets[@]}" -gt 0 ] || return 1
		r="$(resolved "$p")"
		for t in "${inbox_targets[@]}"; do
			case "$p" in "$t") inbox_at=1 && return 0 ;; "$t"/*) return 0 ;; esac
			case "$r" in "$t") inbox_at=1 && return 0 ;; "$t"/*) return 0 ;; esac
		done
		return 1
	}
	folder_value() { # VALUE [fuzzy] [FLAG]: its <folder-N>, the placeholder another spelling has (folder_keys),
		# matched by FLAG (default i: a whole word in any case); the escaped and shlex-quoted aliases stay i
		k="$(id_key "$1")"
		case "$folder_keys" in
		*$'\n'"$k"$'\t'*)
			m="${folder_keys#*$'\n'"$k"$'\t'}"
			m="${m%%$'\n'*}"
			;;
		*)
			n=$((n + 1))
			m="<folder-$n>"
			folder_keys+="$k"$'\t'"$m"$'\n'
			;;
		esac
		add_pair "$1" "$m" "${3:-i}"
		hidden_by "$1" "$m" "${2:-}"
		# and as a double-quoted word shows it, \ " $ and ` escaped (shown_arg, cycle._shown_arg), and as
		# shlex.quote's single-quoted one does, each ' written '"'"' (a name holding !): a vanished source's
		# re-add folder is printed so, which the Python report cuts by structure (B13 round 19 W34)
		case "$1" in
		*[\\\"\$\`]*)
			fe="$1" fe="${fe//\\/\\\\}" fe="${fe//\"/\\\"}" fe="${fe//\$/\\\$}" fe="${fe//\`/\\\`}"
			add_pair "$fe" "$m" i
			;;
		esac
		fe="'\"'\"'" # in a variable: bash 3.2 keeps a replacement's backslashes
		case "$1" in *\'*) add_pair "${1//\'/$fe}" "$m" i ;; esac
	}
	# PATH [configured]: configured, from the configured-sources loop alone, registers the path's rel and first
	# part with fuzzy_flag's flag, as setup_report registers a configured folder fuzzily: f, or i for a joined
	# name (its mode j, which Python keeps literal), and i for any value holding `/`; the own folders and a path
	# outside the home stay i (B13 round 47 ruling 207, C3289). Since B13 round 48 ruling 217 (C3471) the
	# vanished-source loop passes configured too, as setup_report registers a vanished root's values.
	project_flag() { # VALUE MODE: sets FUZZY to the flag project_values registers VALUE with
		FUZZY=i
		[ "$2" = configured ] || return 0
		case "$1" in */*) return 0 ;; esac
		fuzzy_flag "$1"
		[ "$FUZZY" = f ] || FUZZY=i
	}
	project_values() { # PATH [configured]
		local rel first rest
		# the mode kept: `set --` replaced every argument, so a ~ or ~/ folder lost `configured` and was cut by
		# its exact name alone (B13 round 49 C3668 with C3670; the stored value is never trimmed, ruling 209)
		case "$1" in \~) set -- "$HOME" "${2:-}" ;; \~/*) set -- "$HOME/${1#\~/}" "${2:-}" ;; esac
		own_folder "$1" && return 0
		case "$1" in
		"$HOME"/*) rel="${1#"$HOME"/}" ;;
		"$hp"/*) rel="${1#"$hp"/}" ;;
		"$HOME" | "$hp") return 0 ;;
		*) folder_value "$1" && return 0 ;;
		esac
		rel="${rel%/}"
		while [ -n "$rel" ]; do
			first="${rel%%/*}"
			[ "$first" = "$rel" ] && rest="" || rest="${rel#*/}"
			if generic_home_dir "$(recase lower "$first")" || [ "${first#.}" != "$first" ] ||
				{ [ -n "$rest" ] && agent_words_name "$first"; }; then
				rel="$rest"
				continue
			fi
			project_flag "$rel" "${2:-}"
			folder_value "$rel" fuzzy "$FUZZY"
			[ "$FUZZY" = i ] || project_mark "$m"
			if [ -n "$rest" ]; then
				project_flag "$first" "${2:-}"
				folder_value "$first" fuzzy "$FUZZY"
				[ "$FUZZY" = i ] || project_mark "$m"
			fi
			return 0
		done
	}
	# own_folder_values and its word test, defined before the configured-sources loop calls it for a folder below a
	# kept inbox target (B13 round 47 C3242); the own folders themselves are registered after that loop, below
	own_word_folder() { # NAME: made only of this report's words, product words, digits and words under 3 letters
		local w low
		local -a ws=()
		# its own split class, digits apart from letters; no process substitution (B13 round 40 C1836): a
		# here-string, whose read takes the first line as the process substitution's did
		low="$(printf '%s' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]' |
			LC_ALL=C sed -E 's/([a-z])([0-9])/\1 \2/g; s/([0-9])([a-z])/\1 \2/g; s/[^0-9a-z]+/ /g')" || true
		read -r -a ws <<<"$low" || true
		for w in ${ws[@]+"${ws[@]}"}; do
			[ "${#w}" -ge 3 ] || continue
			case "$w" in *[!0-9]*) ;; *) continue ;; esac
			case "$w" in claude | codex | copilot | cursor | gemini | github) continue ;; esac
			report_word "$w" || return 1
		done
		return 0
	}
	own_folder_values() { # PATH DEFAULT
		local p="$1" d="$2" f g rel first rest low
		case "$p" in \~) p="$HOME" ;; \~/*) p="$HOME/${p#\~/}" ;; esac
		while [ "${p%/}" != "$p" ] && [ "$p" != / ]; do p="${p%/}"; done
		for f in "$p" "$(cd "$p" 2>/dev/null && pwd -P || true)" "${p/#"$HOME"/$hp}"; do
			for g in "$d" "$(cd "$d" 2>/dev/null && pwd -P || true)" "${d/#"$HOME"/$hp}"; do
				[ -z "$f" ] || [ "$f" != "$g" ] || return 0
			done
		done
		case "$p" in
		"$HOME" | "$hp") return 0 ;;
		"$HOME"/*) rel="${p#"$HOME"/}" ;;
		"$hp"/*) rel="${p#"$hp"/}" ;;
		*)
			folder_value "$p"
			return 0
			;;
		esac
		while [ -n "$rel" ]; do
			first="${rel%%/*}"
			[ "$first" = "$rel" ] && rest="" || rest="${rel#*/}"
			low="$(recase lower "$first")"
			case "$low" in
			library | "application support" | caches | logs | agent-context | .*) rel="$rest" ;;
			*)
				if generic_home_dir "$low" || own_word_folder "$first"; then
					rel="$rest"
					continue
				fi
				folder_value "$rel"
				[ -z "$rest" ] || folder_value "$first"
				return 0
				;;
			esac
		done
	}
	if [ -f "$CONFIG" ]; then
		while IFS= read -r line; do
			case "$line" in "$cs"/* | \~/Library/CloudStorage/* | "$hp/Library/CloudStorage/"* | \~[!/]*) continue ;; esac
			case "$(py_strip "$line")" in \~[!/]*) continue ;; esac # stripped as Python strips it (C3303)
			# the inbox itself is registered below, after the own folders (C3055); a configured folder strictly
			# below a kept target is the person's own, registered here through own_folder_values, whose filter
			# keeps a bare `inbox` uncut (B13 round 47 ruling 206, C3242; never tested against the inbox
			# source's resolved path, which would drop the locked row's target)
			if under_inbox_target "$line"; then
				[ "$inbox_at" -eq 1 ] || own_folder_values "$line" /
				continue
			fi
			project_values "$line" configured
			placed+=("$line")
		done < <(config_path_values)
	fi
	# agentsync's own folders where sources.toml moves them, as setup_report._own_folder_values registers them
	# (B13 round 22 Z21, Z28; round 23 A41: Doctor's chmod fix named a moved state folder in clear here): after
	# the source folders, so theirs keep their numbers, in the Python report's order (state, docs, cache, log),
	# each a whole-word literal in any case (folder_value), never through project_values, which would register
	# agent-context or Application Support alone. Nothing at its default (as given, or as pwd -P gives either);
	# below the home folder, the path from its first part that names something, and that part alone, after the
	# leading generic_home_dir, dot, own-container and own-word parts; anywhere else, the whole path.
	own_dirs_values() { # the four, in that order
		[ -z "$own_state" ] || own_folder_values "$own_state" "$HOME/Library/Application Support/agentsync"
		[ -z "$own_docs" ] || own_folder_values "$own_docs" "$HOME/agent-context/docs"
		[ -z "$own_cache" ] || own_folder_values "$own_cache" "$HOME/Library/Caches/agentsync"
		[ -z "$own_logs" ] || own_folder_values "$own_logs" "$HOME/Library/Logs/agentsync"
	}
	# for a file that does not parse the agentsync report reads every folder at its default, so the four line-scan
	# values are registered after the kept inbox's targets, the cuts kept and the targets' numbers its own (B13
	# round 47 ruling 206, C3324)
	[ "${cts%%$'\n'*}" = unparsed ] || own_dirs_values
	# With a docs repo outside the home, the inbox setup keeps beside it, whole, after the four, so theirs keep
	# their numbers: status and the Configuration print it, the docs path's own cut one line above no use. Never at
	# its default, never under a / parent (/inbox would cut ~/agent-context/inbox), never the parent itself (/tmp
	# would cut every temporary path); inside the home the parent's own part is registered already, as
	# setup_report._build_redactor registers it (B13 round 43 ruling 157, C2430). Whenever the typed parent lies
	# outside the home, wherever it resolves: a link from outside the home into it named the inbox outside in
	# clear (B13 round 44 ruling 172, C2637); skipped for a file that does not parse, whose default parent the
	# agentsync report reads (eff_docs, B13 round 47 C3324)
	if [ -n "$eff_docs" ] && [ -n "$beside" ]; then
		h="${hp:-$HOME}"
		case "$beside" in "$HOME" | "$HOME"/* | "$h" | "$h"/*) ;; *) own_folder_values "$beside/inbox" "$HOME/agent-context/inbox" ;; esac
	fi
	# then the kept inbox's targets read above, through own_folder_values' filter, so a container, an own word or
	# `inbox` is never cut alone (B13 round 46 ruling 199, C3055)
	for x in ${inbox_targets[@]+"${inbox_targets[@]}"}; do own_folder_values "$x" /; done
	[ "${cts%%$'\n'*}" != unparsed ] || own_dirs_values
	# Each config value paths.expand refuses (a ~name head: another account's home), stripped as written, in
	# setup_report._register_refused's order: the [[source]] paths, whatever each table's id (B13 round 47 ruling
	# 207, C3244: config_source_records' paths mode), then (where the file parses) docs_repo,
	# state_dir, cache_dir and log_dir, then [convert] pandoc_path. Each cut whole to ~<user>/<path> (or ~<user>),
	# its head to ~<user>, both to their path token's end (flag c, as add_cut), the name after ~ a <user> unless
	# it is a report word, and the folder parts after the head through own_folder_values, so a container or an
	# own word alone is never registered and the report stays public (B13 round 46 ruling 198, C3099 with C3033,
	# C3037 and C3110). After the inbox above and before the source ids, as there.
	while IFS= read -r v; do
		case "$v" in \~[!/]*) ;; *) continue ;; esac
		head="${v%%/*}" rest=""
		[ "$head" = "$v" ] || rest="${v#*/}"
		while [ "${rest#/}" != "$rest" ]; do rest="${rest#/}"; done
		while [ "${rest%/}" != "$rest" ]; do rest="${rest%/}"; done
		add_pair "$v" "~<user>${rest:+/<path>}" c
		# and each parent folder of it under the head, longest first, as _register_refused cuts them: the head and
		# the parts before each `/`, empty parts dropped, so a quoted parent never reads `~<user> Quarry` (B13
		# round 47 ruling 207, C3285); also for a head holding a blank, since each opens with `/`
		pre="" x="$rest" parents=()
		while [ "${x#*/}" != "$x" ]; do
			[ -z "${x%%/*}" ] || { pre="${pre:+$pre/}${x%%/*}" && parents=("$pre" ${parents[@]+"${parents[@]}"}); }
			x="${x#*/}"
		done
		for x in ${parents[@]+"${parents[@]}"}; do add_pair "$head/$x" "~<user>/<path>" c; done
		# a head holding a blank names no account: cut only inside the whole value, never alone (lane RA's review)
		# (C3304: a blank as Python's isspace names it, under any locale)
		# C3247: a head of any length, anchored on its ~ (add_forms, no 3-character floor), and the name alone
		# from 3 characters, or of 2 as written past the report words and the two-letter word list, as
		# _register_refused registers them; one character alone never
		# B13 round 48 ruling 217 (C3402; privacy): the head and the name are no pairs, which ran before
		# foreign_home_cut and turned `/Users/name/...` into `/Users/<user>/...` (skipped as this account's) and
		# `~name/Wombat Ledger/x` into `~<user> Ledger/x`: each is a line foreign_home_cut reads (flag L, a login
		# read after `~`, whatever its characters, so `~name/...` is cut whole and the bare head only at a path
		# end; flag W, the name alone cut as a word after its cuts), in NFC and NFD as add_forms gives them
		py_has_space "${head#\~}" || {
			x="${head#\~}"
			for v in "$x" "$(printf '%s' "$x" | LC_ALL=C /usr/bin/iconv -f UTF-8 -t UTF-8-MAC 2>/dev/null)" \
				"$(printf '%s' "$x" | LC_ALL=C /usr/bin/iconv -f UTF-8-MAC -t UTF-8 2>/dev/null)"; do
				[ -z "$v" ] || printf '%s\t~<user>\tL\n' "$v"
			done
			if [ "${#x}" -ge 3 ]; then
				report_word "$(recase lower "$x")" || printf '%s\t<user>\tW\n' "$x"
			elif [ "${#x}" -eq 2 ] && ! report_word "$(recase lower "$x")" && ! two_letter_word "$(recase lower "$x")"; then
				printf '%s\t<user>\tW\n' "$x"
			fi
		}
		# under Library/CloudStorage/<entry>, the folders after the entry: CloudStorage itself is no folder
		case "$rest" in Library/CloudStorage/*/*) x="${rest#Library/CloudStorage/}" && rest="${x#*/}" ;; Library/CloudStorage/*) rest="" ;; esac
		[ -z "$rest" ] || own_folder_values "$HOME/$rest" /
	done < <(
		while IFS= read -r f; do py_strip "$f" && echo; done < <(config_source_records "$cts" paths)
		[ "${cts%%$'\n'*}" = unparsed ] || printf '%s\n' "$ref_docs" "$ref_state" "$ref_cache" "$ref_logs"
		while IFS=$'\t' read -r k v; do py_strip "$v" && echo; done < <(agentsync_dir_values convert pandoc_path)
	)
	# Every configured source id, as <source-N> numbered in config order among the ids that take a number of their
	# own (B13 round 5 F6; round 41 C2071; round 42 C2238): an id is its
	# folder's name in slug form ("project-beta---general"), and the empty-folder wait an agent quotes names it.
	# A whole word, where "-" is no word character, so "exclude-empty <id>" is matched. An id that is one of
	# agentsync's own words is kept unless its source is a cloud folder (setup_report._GENERIC_IDS), so "the
	# docs repo" and "inbox" stay readable. Only ids inside [[source]] tables: the graph and policy ones are not.
	# A cloud folder's id that is its folder's name in another spelling (setup_report._norm: lower case, no
	# blanks, "_", "\" or "-") shares that folder's <folder-N>, as in the Python report, so the wait an agent
	# quotes reads as the folder it is about (B13 round 6 G8). Matched by the id's spelling, not its path: of
	# two folders "Reports" under two organisations, "reports-2" keeps its own <source-N>.
	# ID: sets ph to the placeholder a value registered before it holds, as setup_report.Redactor._known finds it
	# (an organisation's or a fuzzily registered folder's key of 3 or more, else a folded folder value, a
	# two-letter word in capitals only as written), else to nothing, and k to the id's fuzzy key. One lookup for
	# all three source-id loops: configured, vanished and hold scopes (B13 round 42 ruling 149, C2233; round 43
	# ruling 159, C2501 with C2433: the other two numbered a hidden id, so later ids read one apart from Python)
	id_known() {
		ph="" k="$(fuzzy_key "$1")"
		case "$orgs_seen" in
		*$'\n'"~$k"$'\t'*) x="${orgs_seen#*$'\n'"~$k"$'\t'}" ph="<org-${x%%$'\n'*}>" ;;
		esac
		if [ -z "$ph" ] && [ "${#k}" -ge 3 ]; then
			case "$fuzzy_keys" in *$'\n'"$k"$'\t'*) x="${fuzzy_keys#*$'\n'"$k"$'\t'}" ph="${x%%$'\n'*}" ;; esac
		fi
		if [ -z "$ph" ]; then
			x="$(recase lower "$1")"
			case "$folded_vals" in *$'\n'"$x"$'\t'*) x="${folded_vals#*$'\n'"$x"$'\t'}" ph="${x%%$'\n'*}" ;; esac
		fi
		[ -z "$ph" ] || lib_short_mark "$ph" "$k" # an id `it` on library IT (C2670)
	}
	# ID PLACEHOLDER KEY: a source id's pairs, as written (flag w), then the 2-character case decided by KEY, the
	# separator-free fuzzy key id_known leaves in k, as setup_report.Redactor.add tests len(_norm(value)) == 2:
	# an id longer as written whose key is 2 characters (`q-3`, `i-t`) is a whole word in any case (flag i), and
	# fallback_redaction judges its two-letter word on that key; any other goes to short_pair, which tests the
	# written length, its folder-part callers unchanged (B13 round 43 ruling 159, C2434; makes worse True for
	# measuring the raw length in both reports, which stopped the agentsync report cutting `Q-3`)
	id_pairs() {
		add_pair "$1" "$2" w
		if [ "${#3}" -eq 2 ] && [ "${#1}" -ne 2 ]; then add_forms "$1" "$2" i; else short_pair "$1" "$2"; fi
	}
	if [ -f "$CONFIG" ]; then
		while IFS=$'\t' read -r i v f; do
			ids="$ids$v "
			case " $GENERIC_SOURCE_IDS " in
			*" $v "*) case "$f" in "$cs"/* | \~/Library/CloudStorage/*) ;; *) continue ;; esac ;;
			esac
			# an id under 2 characters takes no number and no pair, as setup_report.Redactor.add ignores it; any
			# other keeps the placeholder id_known finds; only a miss takes the next <source-N>, and its pair is
			# always registered (B13 round 42 ruling 149, C2233)
			[ "${#v}" -ge 2 ] || continue
			id_known "$v"
			# numbered in config order among the ids that take a number of their own, as the Python report
			# numbers them: one that shares its folder's <folder-N> takes none (C2071)
			[ -n "$ph" ] || { tables=$((tables + 1)) && ph="<source-$tables>"; }
			id_pairs "$v" "$ph" "$k"
		done < <(config_source_records "$cts")
	fi
	cfg_ids="$ids" # the configured ids alone, before the vanished ones join (C3471)
	# A source still mirrored whose [[source]] block is gone is in no table above, yet doctor's
	# config.vanished_sources [FAIL] and the sync's refusal quote its id ("source 'x' (3 files) is mirrored but
	# no longer in sources.toml"): the ids those lines quote, registered after the configured ones (B13 round
	# 16 T42), numbered after the configured ones on the same counter (B13 round 42 C2238),
	# so a number is this report's own (round 18 V51). As the configured ones: an id under 2 characters is skipped
	# before it counts, and one id_known finds keeps that placeholder (B13 round 43 ruling 159, C2501 with C2433).
	while IFS= read -r v; do
		case "$ids" in *" $v "*) continue ;; esac
		case " $GENERIC_SOURCE_IDS " in *" $v "*) continue ;; esac
		[ "${#v}" -ge 2 ] || continue
		id_known "$v"
		[ -n "$ph" ] || { tables=$((tables + 1)) && ph="<source-$tables>"; }
		ids="$ids$v "
		id_pairs "$v" "$ph" "$k" # a 2-character id, as the configured ones (B13 round 42 ruling 149, C2287)
	done < <({
		[ -z "$DOCTOR_LOG" ] || [ ! -f "$DOCTOR_LOG" ] || LC_ALL=C grep -E '^\[FAIL\] config\.vanished_sources ' "$DOCTOR_LOG"
		[ ! -f "$INSTALL_OUT" ] || LC_ALL=C grep -E '(^configuration error: |config\.vanished_sources ).*mirrored but no longer in sources\.toml' "$INSTALL_OUT"
	} 2>/dev/null | LC_ALL=C sed 's/ mirrored but no longer in sources\.toml.*//' |
		LC_ALL=C grep -oE "'[a-z0-9][a-z0-9-]*' \([0-9]+ file(s|\(s\))?\)" | LC_ALL=C sed "s/^'//; s/' .*//" | LC_ALL=C sort -u)
	# and the folder each vanished id is added back from: doctor's fix and the sync's refusal end with
	# cycle.vanished_add_back_tail, "... install.sh --source-local "<folder>" [--source-local ...]" under
	# install.sh and "... add-source "<folder>"[, then ... add-source "<folder>"]" elsewhere, each folder
	# double-quoted with \ " $ and ` escaped (cycle._shown_arg), single-quoted by shlex.quote for a name holding
	# ! or a character that does not print, and bare or single-quoted in an older build's log (B13 round 19 W34),
	# as the Python report registers each vanished id's scope_root (B13 round 17 U46; round 18 V46): one in
	# CloudStorage by its parts, any other as a project folder. Numbered in byte order, as the Python report
	# numbers them (round 19 W73). B13 round 48 ruling 217 (C3471; privacy): and the root the manifest records
	# for each such source (manifest_vanished_roots), as the agentsync report reads it, so no log need name the
	# folder; only where sources.toml parses, as setup_report reads them only with its config loaded. No comment
	# goes inside the process substitution below: bash 3.2 runs its words as commands there.
	while IFS= read -r v; do
		case "$v" in
		\~/Library/CloudStorage/*) folder_parts "" "$cs/${v#\~/Library/CloudStorage/}" ;;
		"$cs"/* | "$hp/Library/CloudStorage/"*) folder_parts "" "$cs/${v#*/Library/CloudStorage/}" ;;
		?*)
			# as the configured loop: the inbox itself skipped, a folder strictly below a kept inbox target
			# registered through own_folder_values (B13 round 47 ruling 206, C3242)
			# fuzzily as a configured one, a joined name and a value holding `/` literal (B13 round 48 ruling
			# 217, C3471: ruling 207 kept it literal, so `Kestrel Alder` printed beside a cut KestrelAlder)
			if under_inbox_target "$v"; then
				[ "$inbox_at" -eq 1 ] || own_folder_values "$v" /
			else
				project_values "$v" configured
			fi
			placed+=("$v")
			;;
		esac
	done < <({
		{
			[ -z "$DOCTOR_LOG" ] || [ ! -f "$DOCTOR_LOG" ] || LC_ALL=C grep -E '^\[FAIL\] config\.vanished_sources ' "$DOCTOR_LOG"
			[ ! -f "$INSTALL_OUT" ] || LC_ALL=C grep -E '(^configuration error: |config\.vanished_sources ).*mirrored but no longer in sources\.toml' "$INSTALL_OUT"
		} 2>/dev/null | LC_ALL=C awk -v q="'" '{
		s = $0
		for (;;) {
			i = index(s, " add-source "); k = index(s, " --source-local ")
			if (i == 0 && k == 0) break
			if (k > 0 && (i == 0 || k < i)) s = substr(s, k + 16); else s = substr(s, i + 12)
			v = ""
			if (substr(s, 1, 1) == "\"") { # double-quoted, each \\ \" \$ and \` its own character
				s = substr(s, 2)
				while (s != "") {
					c = substr(s, 1, 1); s = substr(s, 2)
					if (c == "\"") break
					if (c == "\\" && s != "" && index("\\\"$`", substr(s, 1, 1)) > 0) { c = substr(s, 1, 1); s = substr(s, 2) }
					v = v c
				}
			} else if (substr(s, 1, 1) == q) { # a quoted one, with each of its own quotes written as q "\"" q "\"" q
				s = substr(s, 2)
				while ((j = index(s, q)) > 0) {
					v = v substr(s, 1, j - 1); s = substr(s, j + 1)
					if (substr(s, 1, 4) == "\"" q "\"" q) { v = v q; s = substr(s, 5) } else break
				}
			} else {
				v = s; sub(/ .*/, "", v); sub(/\)$/, "", v); sub(/,$/, "", v) # "<folder>, then" or "<folder>)"
			}
			if (v != "") print v
		}
	}'
		[ "${cts#loaded}" = "$cts" ] || manifest_vanished_roots "$cfg_ids"
	} | LC_ALL=C sort -u)
	# Every hold scope no source above names (hold_scopes: the hold list, the audit trail and the hold record), as
	# a source id after them: a scope is free text in an id's shape, so a matter name can stand there, and status's
	# HOLD: line and the lost-hold FAIL print it (B13 round 30 ruling 39, C386, as setup_report registers lane RA's
	# pairs). An id that is one of agentsync's own words or a word this report prints stays readable, as setup_report
	# keeps it (U62); "all" is never one. In byte order, after the vanished ids and their add-back folders, as the
	# Python report registers them, so a scope that spells such a folder reads its <folder-N>; as the vanished ids, an
	# id under 2 characters is skipped before it counts and one id_known finds keeps that placeholder (B13 round 43
	# ruling 159, C2501 with C2433).
	while IFS= read -r v; do
		case "$ids" in *" $v "*) continue ;; esac
		case " $GENERIC_SOURCE_IDS " in *" $v "*) continue ;; esac
		! report_word "$v" || continue
		[ "${#v}" -ge 2 ] || continue
		id_known "$v"
		[ -n "$ph" ] || { tables=$((tables + 1)) && ph="<source-$tables>"; }
		ids="$ids$v "
		id_pairs "$v" "$ph" "$k" # as the vanished ids' loop (B13 round 42 ruling 149, C2287)
	done < <(hold_scopes)
	# The CloudStorage folders only install.log's --source-local words (and this run's) name, after every value the
	# Python report numbers, which never numbers them: configured and listed folders and one outside CloudStorage
	# then read one <folder-N> in both reports, and a product word such as Copilot stays unnumbered (B13 round 42
	# ruling 149, C2202; makes worse True for numbering it in both, which turned `GitHub Copilot CLI` into
	# `GitHub <folder-N> CLI`)
	folder_parts late ${logged_late[@]+"${logged_late[@]}"}
	# A ~/ or absolute --source-local argument in install.log outside CloudStorage that is no folder placed
	# above (configured, or a removed source's add-back folder): a failed run's, or a source whose [[source]]
	# block is gone (B13 round 22 Z2, Z13, Z29, Z42, Z77: the shell printed it in clear beside the public
	# link). A folder beside the docs repo is cut too, configured or not, as _source_local_shown cuts it: the
	# placed folders that are no own_folder are the only arguments it leaves (B13 round 23 A42: own_folder's
	# skip printed ~/agent-context/<name>). Cut as setup_report._source_local_shown cuts it, as the argument only, so no
	# bare word of it is replaced anywhere else: kept up to its first part that is not ~, a fixed macOS folder
	# (_PATH_COMPONENTS), a folder every drive has (generic_folder) or one every home has (generic_home_dir),
	# then <path>. Its home as ~; each spelling of it (as logged, its home as $HOME, as pwd -P gives it, and
	# as ~), so no pair that runs before it matters. One inside a placed folder is cut the same way.
	for w in ${rooted[@]+"${rooted[@]}"}; do
		case "$w" in \~/*) w="$HOME/${w#\~/}" ;; esac
		case "$w" in *Library/CloudStorage/*) continue ;; esac
		x=""
		for f in ${placed[@]+"${placed[@]}"}; do
			case "$f" in \~) f="$HOME" ;; \~/*) f="$HOME/${f#\~/}" ;; esac
			# a placed folder that is agentsync's own (beside the docs repo, the inbox) is no project folder:
			# no pair names it, and the agentsync report cuts it too (B13 round 23 A42's review)
			[ "${f%/}" != "${w%/}" ] || own_folder "$f" || x=1
		done
		[ -z "$x" ] || continue
		v="$w"
		case "$v" in "$HOME" | "$HOME"/*) v="~${v#"$HOME"}" ;; "$hp" | "$hp"/*) v="~${v#"$hp"}" ;; esac
		u=""
		rel="$v"
		while :; do
			part="${rel%%/*}"
			top="$part"
			k=""
			case "$part" in "" | \~ | . | ..) ;; *) k="$(id_key "$part")" ;; esac
			# a folder registered above reads as its placeholder, as the Python report redacts it first
			if [ -n "$k" ]; then
				case "$folder_keys" in
				*$'\n'"$k"$'\t'*)
					m="${folder_keys#*$'\n'"$k"$'\t'}"
					top="${m%%$'\n'*}"
					;;
				esac
			fi
			case "$top" in
			"" | \~ | . | .. | Users | Library | Application | Support | CloudStorage | Volumes | Applications | "<folder-"*">" | "<library-"*">") ;;
			*) generic_folder "$part" || generic_home_dir "$(recase lower "$part")" || {
				u="$u<path>"
				break
			} ;;
			esac
			u="$u$top"
			[ "$part" != "$rel" ] || break
			rel="${rel#*/}"
			u="$u/"
		done
		[ "$u" != "$v" ] || continue # nothing to cut: every part is a common one
		segs=("$w")
		case "$v" in \~/*) segs+=("$HOME${v#\~}" "${hp:-$HOME}${v#\~}" "$v") ;; esac
		seen=$'\n'
		for x in "${segs[@]}"; do
			case "$seen" in *$'\n'"$x"$'\n'*) continue ;; esac
			seen+="$x"$'\n'
			k="$(printf '%q' "$x")"
			printf '%s\t%s\ta\n' "--source-local $k" "--source-local $u"
			m="$(LC_ALL=en_US.UTF-8 && printf '%q' "$x")" # as a UTF-8 run logged it (emit_pair, B13 R111)
			[ "$m" = "$k" ] || printf '%s\t%s\ta\n' "--source-local $m" "--source-local $u"
			m="$(shown_arg "$x")" # as a NEXT's re-run shows it, in its quotes, as the Python report keeps them
			case "$m" in \"*) printf '%s\t%s\ta\n' "--source-local $m" "--source-local \"$u\"" ;; esac
			# add-source's note, `added source '<id>' to <file> (<typed>, stored as <stored>):`, is cut by its structure
			# after every pair (typed_note_cut, B13 round 32 C666), so no pair names its typed form here
		done
	done
	# The login before the name's joined forms: of two equal values the first pair wins, and a login that is the
	# name run together ("janedoe" for "Jane Doe") is <user>, as in the Python report.
	user="$(id -un 2>/dev/null || true)"
	[ -z "$user" ] || add_pair "$user" "<user>" w
	name="$(id -F 2>/dev/null || true)"
	if [ -n "$name" ]; then
		add_pair "$name" "<name>"
		# Every word as written ("(JJ)" too) and without its brackets ("Doe, Jane (Contoso)"): macOS keeps the
		# comma. read, not an unquoted for: a part with * ? or [ would glob.
		# A hyphenated part in pieces ("Jean", "Luc"; the loop after this one keeps "Jean-Luc"), each in its
		# upper case and, all capitals ("DOE"), capitalised ("Doe"), as setup_report does (B13 R71).
		read -r -a toks <<<"${name//[,-]/ }" || true
		for tok in ${toks[@]+"${toks[@]}"}; do
			add_pair "$tok" "<name>" w
			tok="${tok%.}"
			u="$(recase upper "$tok")"
			c=""
			[ "$u" != "$tok" ] || c="$(capital "$tok")"
			if [ "${#tok}" -ge 3 ]; then
				[ "$u" = "$tok" ] || add_pair "$u" "<name>" w
				add_pair "$c" "<name>" w
			elif [ "${#tok}" -eq 2 ] && case "$tok" in [[:upper:]][[:alpha:]]) true ;; *) false ;; esac; then
				# A two-letter part ("Li", "LI") too, each form that is no word of the report's (short_name), as
				# setup_report does: add_forms has no 3-character floor (B13 R72). A part written in lower case
				# is a particle ("de"): alone it names no one, in no case.
				kept=" "
				for v in "$tok" "$u" "$c"; do
					case "$kept" in *" $v "*) continue ;; esac
					kept="$kept$v "
					[ -z "$v" ] || ! short_name "$v" || add_forms "$v" "<name>" w
				done
			fi
		done
		read -r -a toks <<<"$(printf '%s' "$name" | LC_ALL=C sed 'y/,()[]{}/       /')"
		for tok in ${toks[@]+"${toks[@]}"}; do
			tok="${tok%.}"
			tok="${tok#.}"
			add_pair "$tok" "<name>" w
			u="$(recase upper "$tok")"
			[ "$u" = "$tok" ] || add_pair "$u" "<name>" w
			[ "$u" != "$tok" ] || add_pair "$(capital "$tok")" "<name>" w
		done
		# Without its bracketed part, in the order the name is said ("Jane Q. Doe" for "Doe, Jane Q."): the
		# words joined, and every two words in either order, the later of 2 or more characters and the earlier
		# the first word or of 2 or more, so a suffix ("Jane Doe, Jr.") or a title ("Dr. Jane Doe") hides no
		# pair; each as written, lower and upper case and joined by a space, -, _ or nothing ("JaneDoe").
		core="$(printf '%s' "$name" | LC_ALL=C sed -e ':a' -e 's/[[:space:]]*[([{][^]()[{}]*[])}]//' -e 'ta')" # innermost first (R73)
		IFS=, read -r -a segs <<<"$core"
		[ "${#segs[@]}" -lt 2 ] || segs=("${segs[1]}" "${segs[0]}" ${segs[2]+"${segs[@]:2}"})
		read -r -a toks <<<"${segs[*]-}"
		words=()
		for tok in ${toks[@]+"${toks[@]}"}; do
			tok="${tok%.}"
			[ -z "${tok#.}" ] || words+=("${tok#.}")
		done
		if [ "${#words[@]}" -ge 2 ]; then
			name_forms "${words[@]}"
			for ((i = 0; i < ${#words[@]} - 1; i++)); do
				[ "$i" -eq 0 ] || [ "${#words[i]}" -ge 2 ] || continue
				for tok in "${words[@]:i+1}"; do
					[ "${#tok}" -lt 2 ] || { name_forms "${words[i]}" "$tok" && name_forms "$tok" "${words[i]}"; }
				done
			done
		fi
	fi
	# A hosted MDM's host can name the company, spelled unlike the OneDrive organisation.
	mdm="$(with_timeout 5 /usr/bin/profiles status -type enrollment 2>/dev/null </dev/null |
		sed -n 's|.*MDM server: [A-Za-z]*://\([^/@]*@\)\{0,1\}\([^/:;?#@[:space:]]*\).*|\2|p' | head -n 1 || true)"
	case "$mdm" in *.*) add_pair "$mdm" "<mdmhost>" ;; esac
	# Proxy values, as the Python report registers them (B13 H19): the system PAC URL after its scheme (a cloud
	# proxy's path can name the customer: /<domain>/proxy.pac), and the host of it and of every proxy URL:
	# scutil's, the proxy environment variables, [network] proxy and git's config files (read as files: the
	# logged git error names git's proxy, and step 1 may have stopped with no git). status's network.proxy lines
	# print them. scutil by name (on every Mac's PATH), so a test can stand in for it. Numbered in the Python
	# report's order (B13 round 8 J78), so one Mac's two reports give a value the same <proxy-N>: the hosts of
	# the environment, of the system proxy where its Enable flag is 1 and of the PAC URL, and [network] proxy's,
	# then the PAC value, git's proxies, each rewrite's host, value and path, and the LaunchAgent's; one number
	# for a value in any case, as Python lower-cases a host and matches a value in any case. A system proxy host
	# whose flag is 0, which Python never registers, comes last: still redacted, and no shared number moves.
	n=0
	seen=" "
	keys=""
	while IFS= read -r u; do
		pac=""
		tail=""
		rw=""
		# a value that names no proxy ([network] proxy = "direct"), which Python skips, takes no number
		case "$(printf '%s' "$u" | LC_ALL=C tr '[:upper:]' '[:lower:]')" in direct | none | off) continue ;; esac
		case "$u" in
		pacv=*)
			# the PAC URL's value alone: its host came with the URL itself, before [network] proxy
			u="${u#pacv=}"
			pac="${u#*://}"
			u=""
			# A PAC URL that is only a generic host ("http://wpad") is that host, matched only after // or @ or as host:port.
			case "$pac" in */*) ;; *) ! generic_proxy_host "${pac%%:*}" || pac="" ;; esac
			;;
		rw=*)
			# A URL rewrite's base (B13 round 7 H20), a URL or git's scp form (git@host:path): its host, then
			# an scp base as host:path, as the Python report registers them, in their written and lower case
			# forms (git prints the host as configured, a resolver error in lower case); the path too, unless it
			# is a server's generic layout (git, scm, repos) or words the report prints. A URL base after its
			# scheme is no value of its own: it gave the host a second number, so git's error read as naming two
			# hosts (B13 round 8 J1, J20). The path is matched with an end boundary only, no letter or digit
			# after it, as setup_report.Redactor matches a rewrite path (pair flag e): its own ":" or "/" marks the
			# start, and before it in any URL is the last letter of a host or a port's digit, which a whole-word
			# match refused, so the pair never matched (B13 round 8 J37). A ".git" or a "-tools" may follow it
			# (B13 round 9 K46). GitHub's own host is skipped, so the repository locator and the issue link stay.
			rw=1
			u="${u#rw=}"
			case "$u" in *://*) h="${u#*://}" sep="/" ;; *) h="$u" sep=":" ;; esac
			auth="${h%%"$sep"*}"
			case "$h" in *"$sep"*) tail="$sep${h#*"$sep"}" ;; esac
			while :; do case "$tail" in */ | *:) tail="${tail%?}" ;; *) break ;; esac; done
			auth="${auth##*@}"
			case "$(printf '%s' "${auth%%:*}" | LC_ALL=C tr '[:upper:]' '[:lower:]')" in "" | github.com) continue ;; esac
			[ "$sep" = / ] || auth="${auth%%:*}"
			pac=""
			[ "$sep" = / ] || [ "$auth$tail" = "$auth" ] || pac="$auth$tail"
			u="rw://$auth/"
			k=""
			b=" git scm repo repos mirror mirrors src source code gh gitlab bitbucket homebrew npm node pypi artifactory vendor " # setup_report._GENERIC_PATH_WORDS
			# a word of the report's own (docs, tools) is no company word either, as in the Python report: a
			# /docs path would cut ~/agent-context/docs (B13 round 8 J20)
			for w in $(printf '%s' "$tail" | LC_ALL=C tr -c 'A-Za-z0-9' ' ' | LC_ALL=C tr '[:upper:]' '[:lower:]'); do
				case "$b" in *" $w "*) ;; *) report_word "$w" || k=1 ;; esac
			done
			[ -n "$k" ] || tail=""
			;;
		esac
		h="${u#*://}"
		h="${h%%[/?#]*}"
		h="${h##*@}"
		port=""
		case "$h" in *:*) port="${h#*:}" ;; esac
		h="${h%%:*}"
		for v in "$h" "$pac" "$tail"; do
			[ -n "$v" ] || continue
			case "$seen" in *" $v "*) continue ;; esac
			seen="$seen$v "
			# the number of this value in any case, else a new one (tab and \001 cannot be in a value)
			key="$(printf '%s' "$v" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
			case "$keys" in
			*$'\t'"$key"$'\001'*)
				m="${keys#*$'\t'"$key"$'\001'}"
				m="${m%%$'\n'*}"
				;;
			*)
				n=$((n + 1))
				m="$n"
				keys="$keys"$'\t'"$key"$'\001'"$m"$'\n'
				;;
			esac
			case "$v" in
			"$tail")
				# flag e: no letter or digit may follow, as in Python; a ".git" or a "-tools" may. Matched with
				# its own "/" or ":", which anchors the start and keeps a two-letter path over add_pair's floor,
				# and that separator is written back before the placeholder, so the host and the path read as two
				# (https://<proxy-1>/<proxy-2>/...; B13 round 9 K2, K27), as setup_report's keep_lead
				add_pair "$v" "${v:0:1}<proxy-$m>" e
				add_pair "$key" "${key:0:1}<proxy-$m>" e
				;;
			"$pac" | *.*)
				add_pair "$v" "<proxy-$m>"
				[ -z "$rw" ] || add_pair "$key" "<proxy-$m>"
				;;
			*)
				# A host with no dot (B13 R42, R67): a generic word (proxy, wpad) only after // or @ or as host:port
				# with its own port, so
				# the report's HTTPS_PROXY and network.proxy stay; any other (contosogw) can name the company and
				# is a whole word, as git and curl print it ("Could not resolve proxy: contosogw"). A word the
				# report prints is matched as a generic one: "Could not resolve host: the proxy was down" made
				# every "the" a placeholder (B13 round 12 N43), and so is one of one or two letters ("an"), which
				# no report word is
				if generic_proxy_host "$v" || [ "${#v}" -lt 3 ] || report_word "$(printf '%s' "$v" | LC_ALL=C tr '[:upper:]' '[:lower:]')"; then
					add_pair "//$v" "//<proxy-$m>" t
					add_pair "@$v" "@<proxy-$m>" t
					[ -z "$port" ] || add_pair "$v:$port" "<proxy-$m>:$port" w
				else
					add_pair "$v" "<proxy-$m>" w
				fi
				;;
			esac
		done
	done < <(
		{
			sp="$(with_timeout 5 "$(command -v scutil || printf /usr/sbin/scutil)" --proxy 2>/dev/null </dev/null || true)"
			printf '%s\n' "${HTTPS_PROXY:-}" "${https_proxy:-}" "${ALL_PROXY:-}" "${all_proxy:-}" \
				"${HTTP_PROXY:-}" "${http_proxy:-}"
			# the top-level keys, as net.parse_scutil_proxy reads them: the HTTPS host, then the HTTP host, each
			# where its Enable flag is 1, then the PAC URL for its host (P lines: a per-interface one is not read)
			top="$(printf '%s\n' "$sp" | LC_ALL=C awk '
				/[{][[:space:]]*$/ { d++; next }
				/^[[:space:]]*[}]/ { d--; next }
				d == 1 && $2 == ":" { a[$1] = $3 }
				END {
					if (a["HTTPSEnable"] == "1" && a["HTTPSProxy"] != "") print "H" a["HTTPSProxy"]
					if (a["HTTPEnable"] == "1" && a["HTTPProxy"] != "") print "H" a["HTTPProxy"]
					if (a["ProxyAutoConfigURLString"] != "") print "P" a["ProxyAutoConfigURLString"]
				}' || true)"
			printf '%s\n' "$top" | LC_ALL=C sed -n 's/^[HP]//p'
			[ ! -f "$CONFIG" ] || LC_ALL=C sed -n 's/^[[:space:]]*proxy[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$CONFIG"
			printf '%s\n' "$top" | LC_ALL=C sed -n 's/^P/pacv=/p'
			git_proxy_values
			git_rewrite_bases | LC_ALL=C sed 's/^/rw=/'
			# The LaunchAgent environment (launchctl setenv) that the doctor network.proxy.job line prints (B13 R68); a
			# read, as launchd_print is, and none when launchd is simulated (no launchctl call at all).
			[ "$SIMULATE" -eq 1 ] || for k in HTTPS_PROXY https_proxy ALL_PROXY all_proxy HTTP_PROXY http_proxy; do
				with_timeout 5 "$LAUNCHCTL" getenv "$k" </dev/null || true
			done
			# a host that a resolver message in an earlier friction line names, then the proxy-hosts that the
			# --log lines of the agent kept: after the LaunchAgent proxies, in the order of the Python report, so no
			# shared number moves (B13 round 11 M29)
			friction_proxy_hosts
			# none beside a refused or unread friction log, as setup_report._recorded_proxy_hosts (B13 round 49 C3603)
			f="$(friction_read_path)"
			[ -z "$f" ] || f="${f%/*}/proxy-hosts"
			[ -z "$f" ] || [ ! -f "$f" ] || LC_ALL=C sed -n 's/^\([A-Za-z0-9._-][A-Za-z0-9._-]*\)$/\1/p' "$f"
			# the hosts of the git remotes, after them, as the Python report registers them, so no number moves
			# (B13 round 16 T88; no apostrophe in a comment here: bash 3.2 reads one as a quote inside this block),
			# each URL as a rewrite base, so a company word in its path is redacted too (B13 round 17 U15)
			git_remote_urls "$remote_docs" | LC_ALL=C sed 's/^/rw=/'
			# every other system proxy host (a flag of 0, or below the top level) and PAC URL (a per-interface one,
			# by host and by value): redacted still, numbered last
			printf '%s\n' "$sp" | LC_ALL=C sed -n -e 's/^[[:space:]]*HTTPS\{0,1\}Proxy : //p' \
				-e 's/^[[:space:]]*ProxyAutoConfigURLString : \(.*\)$/\1\
pacv=\1/p' || true
		} 2>/dev/null
	)
	# Each hold's reason and owner (hold_values) is <value>, matched in any case as a whole word (flag i), as
	# setup_report registers each with ignore_case (B13 round 24 B51: hold_cut works a line at a time, so the
	# lines of a reason of several lines printed in clear). Last, as Python registers them, so a value another
	# pair holds keeps that pair's placeholder. A value under 2 characters is left out. A one-word one the report
	# prints (report_word, output_word: "page") is a pair of flag h: cut as flag i cuts, and where it cut, the
	# report is for a private copy only, since its <value> in the report's own text reads back as the word, as a
	# one-word folder's does (B13 round 25 D80: it was left out, so a one-word owner quoted on another line
	# printed in clear in one report and was cut in the other, whose lists differ); the word is tested without its
	# accents, as Python tests _norm ("Détail" is "detail"). A two-letter one in capitals that is such a word
	# ("IT") is flag H, matched as written, so the report's own "it" stays (lane RA's round 28 I7, the shell
	# half). A value holding a TAB, which a pair cannot hold, also
	# gives each of its parts of 3 characters or more: a shorter one would cut a common word ("it") from every
	# line.
	while IFS= read -r v; do
		w="$v"
		case "$v" in *$'\t'*) w="$v"$'\n'"$(printf '%s\n' "$v" | LC_ALL=C tr '\t' '\n' | LC_ALL=C awk '{ s = $0; gsub(/^[ ]+|[ ]+$/, "", s); if (length(s) >= 3) print s }' || true)" ;; esac
		while IFS= read -r v; do
			v="${v#"${v%%[![:space:]]*}"}"
			v="${v%"${v##*[![:space:]]}"}"
			[ "${#v}" -ge 2 ] || continue
			low="$(printf '%s' "$v" | LC_ALL=C /usr/bin/iconv -f UTF-8 -t UTF-8-MAC 2>/dev/null |
				LC_ALL=C sed "s/$(printf '\314')[$(printf '\200')-$(printf '\277')]//g;s/$(printf '\315')[$(printf '\200')-$(printf '\257')]//g" |
				LC_ALL=C tr '[:upper:]' '[:lower:]')" || low=""
			fl=i
			case "${low:-$v}" in *[!A-Za-z]*) ;; *)
				if report_word "$low" || output_word "$low" || { [ "${#low}" -eq 2 ] && two_letter_word "$low"; }; then fl=h; fi
				# a two-letter initialism written all in capitals ("IT", "RM") is cut as written, flag H, so the
				# pronoun "it" stays; a quoted "IT" is still cut and still makes the report private only, as
				# setup_report registers it case-sensitively since lane RA's round 28 I7. The test is a class,
				# not a range: under the Mac's UTF-8 locale a range follows the collation order, so [A-Z][A-Z]
				# also matched "It", "it" and "Rm" and left their other forms in clear (B13 round 29 C160)
				case "$v" in [[:upper:]][[:upper:]]) [ "$fl" != h ] || ! two_letter_word "$low" || fl=H ;; esac
				;;
			esac
			# a word flag h or H cuts carries its accentless lower-case form as a 4th field: redact_stream counts
			# the distinct words cut by it, as Python counts value_words_shown, so the NFC and NFD forms of
			# one word are one (B13 round 30 C339)
			if [ "$fl" = i ]; then
				add_forms "$v" "<value>" "$fl"
			else
				add_forms "$v" "<value>" "$fl" | LC_ALL=C sed "s/\$/	$low/"
			fi
		done <<<"$w"
	done < <(hold_values)
	# its status is its own, never the last loop body's: a reader takes a non-zero one, a crash past bash
	# 3.2's process-substitution limit included, as pairs it never got (B13 round 40 C1836)
	return 0
}
# The values a governance or policy error quotes, as setup_report.Redactor matches them by pattern (B13 round 16
# T3, round 17 U93): the remote URL in "remote <name> (<url>) exists but [governance] allow_remote", "... is not
# under a tenant-owned prefix" and push's "refused: remote <name> (<url>) is not tenant-owned per
# remote_url_prefixes" (any host: the path names the company too), a label id or name after
# exclude_label_ids: or exclude_label_names:, and a URL prefix after remote_url_prefixes:. Before every pair,
# so a folder or organisation pair never cuts the URL first.
# The [governance] keys whose type error quotes the value after "got ": setup_report._GOVERNANCE_TYPED_KEYS (a
# test keeps them equal).
GOVERNANCE_TYPED_KEYS="history_days|compaction_slack_days|allow_remote|hold|hold_reason|hold_owner|purge_on_upstream_delete|archive"
gov_value_sed() {
	# The value a [governance] type error quotes ("got ['Jane Contoso']") is <value>, as the Python report's
	# _GOVERNANCE_VALUE_RE writes it (B13 round 17 U103; round 18 V44, V72): a Python repr's own shape when one
	# ends at a blank, ";", ",", ".", ")", "|", " (fix: " or the line's end, so the words after it stay (a
	# second refusal, a friction line's " | " fix column); else up to the first " (fix: " or the line's end.
	# sed -E has no lazy match and no lookahead, so each " (fix: " is a byte no report text carries (\001)
	# while the value is cut, each value's start is marked (\003), and the shape is tried once per delimiter,
	# which is put back, "." last ("1.5;" is 1.5, not 1); a value the shape does not cover takes the wide cut.
	# The shape is _repr_shape(1), one level of brackets, not Python's two: two levels make a pattern over
	# BSD sed's 2048 bytes, which then prints nothing at all; a deeper value takes the wide cut, which covers
	# more, never less (B13 round 19 W69). A blank is any byte or UTF-8 sequence Python's \s matches (\r, \v,
	# \f, \034-\037, U+0085, the no-break and other Unicode spaces), else "1.5<no-break space>z" kept ".5" in
	# clear (B13 round 20 X82). The sequences are written out as literals: d1 holds more than nine groups, so
	# sed's \1-\9 cannot reach a capture after it.
	local soh stx a items d1 c seq
	soh="$(printf '\001')" stx="$(printf '\003')"
	a='('"'"'([^'"'"'\\]|\\.)*'"'"'|"([^"\\]|\\.)*"|-?[0-9]+(\.[0-9]+)?|True|False|None)'
	items="($a( *[,:] *$a)*( *,)?)?"
	d1="($a|\\[ *$items *\\]|\\{ *$items *\\}|\\( *$items *\\))"
	printf 's/ \\(fix: /%s/g\n' "$soh"
	printf 's/(\\[governance\\]\\.(%s): expected (a non-empty string|true\\/false|an integer >= [0-9]), got )/\\1%s/g\n' \
		"$GOVERNANCE_TYPED_KEYS" "$stx"
	printf 's/%s%s$/<value>/g\n' "$stx" "$d1"
	for c in ' ' "$(printf '\t')" ';' ',' ')' '|' "$soh" "$(printf '\r')" "$(printf '\v')" "$(printf '\f')" \
		"$(printf '\034')" "$(printf '\035')" "$(printf '\036')" "$(printf '\037')"; do
		printf 's/%s%s[%s]/<value>%s/g\n' "$stx" "$d1" "$c" "$c"
	done
	for seq in '\302\205' '\302\240' '\341\232\200' '\342\200\200' '\342\200\201' '\342\200\202' \
		'\342\200\203' '\342\200\204' '\342\200\205' '\342\200\206' '\342\200\207' '\342\200\210' \
		'\342\200\211' '\342\200\212' '\342\200\250' '\342\200\251' '\342\200\257' '\342\201\237' \
		'\343\200\200'; do
		seq="$(printf '%b' "$seq")"
		printf 's/%s%s%s/<value>%s/g\n' "$stx" "$d1" "$seq" "$seq"
	done
	printf 's/%s%s[.]/<value>./g\n' "$stx" "$d1"
	printf 's/%s[^%s]+/<value>/g\n' "$stx" "$soh"
	printf 's/%s//g\n' "$stx"
	printf 's/%s/ (fix: /g\n' "$soh"
	cat <<'SED'
s/\(([^()]+)\) (exists but \[governance\] allow_remote|is not under a tenant-owned prefix|is not tenant-owned per remote_url_prefixes)/(<remote>) \2/g
s/(exclude_label_(ids|names): )('([^'\\]|\\.)*'|"([^"\\]|\\.)*")/\1<label>/g
s/(remote_url_prefixes: )('([^'\\]|\\.)*'|"([^"\\]|\\.)*")( is not a remote URL| carries a password)/\1<remote>\5/g
s/(remote_url_prefixes: )[[:blank:]]*[^[:space:]'"]*(:\/\/|@)[^[:space:]'"]*/\1<remote>/g
SED
}
repo_slug() { # owner/repo of ISSUE_URL: redact_stream holds this repository's own locator
	local s="${ISSUE_URL#https://github.com/}"
	printf '%s' "${s%%/issues/*}"
}
# A reader of redaction_pairs that did not get every pair fails closed (B13 round 40 C1836): it marks
# REDACT_FAILED_FILE, which write_fallback_report sets, and that report is refused rather than written with the
# names no pair covered in clear. A pipeline stage cannot set a flag its parent reads, so the mark is a file.
redact_failed() { [ -z "${REDACT_FAILED_FILE:-}" ] || : >"$REDACT_FAILED_FILE"; }
# The shell twin of setup_report.Redactor.redact_agent (B13 round 19 W17; round 20 X40, X81): where the report
# prints an agent's name, a configured folder or source id made only of coding-agent product words
# (agent_words_name) stays as written where it stands as a word of that name, so "GitHub Copilot CLI" beside a
# configured Copilot folder does not read "GitHub <folder-N> CLI", whose placeholder the name around it decodes;
# everywhere else it is <folder-N> as before. The places: the friction log's Agent: header line in any form
# parse_friction reads, a step 1 line's stated "prompt vN, <agent>:" prefix and the Summary's " · agent: "
# field (the issue link's agent field is read from them after redaction). A word of its own: on each side the
# span's edge, a blank, sentence punctuation, "-" or "_", never a word character, and no "/", "~" or "\" in
# its blank-delimited token, so ~/Development/Copilot or CopilotX is still replaced. agent_protect hides such
# a run from redact_stream as \004, two bytes from \016-\035 per byte of it, \005 (no pair holds those bytes,
# and gov_value_sed's own markers are \001 and \003); agent_restore puts it back and, when it did, creates
# the file $AGENT_KEPT_FILE for the legend's clause.
agent_word_values() { # "a<TAB>value" for each configured folder or source value agent_protect keeps, "o<TAB>value" for every other
	local v p raw
	raw="$(redaction_pairs 2>/dev/null)" || {
		redact_failed
		return 1
	}
	while IFS=$'\t' read -r v p _; do
		case "$p" in "<folder-"*">" | "<source-"*">") if agent_words_name "$v"; then printf 'a\t%s\n' "$v"; else printf 'o\t%s\n' "$v"; fi ;; esac
	done <<<"$raw"
}
agent_protect() {
	local vals
	vals="$(agent_word_values | LC_ALL=C sort -u)"
	case $'\n'"$vals" in
	*$'\n'a$'\t'*) ;;
	*)
		cat
		return 0
		;;
	esac
	VALS="$vals" CUT_SEP="$CUT_SEP" CUT_SEP_ERE="${CUT_SEP_ERE:-}" LC_ALL=C awk "$SEP_RUN_AWK"'
		function rx(v,    m, j, r) { # its words in lower case, any run of CUT_SEP but the markers, or none, between them
			m = split(tolower(v), W, sepere() "+"); r = ""
			for (j = 1; j <= m; j++) if (W[j] != "") r = r (r == "" ? "" : sep) W[j]
			return r
		}
		BEGIN {
			sep = seprun() "*"
			m = split(ENVIRON["VALS"], L, "\n")
			for (i = 1; i <= m; i++) {
				v = substr(L[i], 3)
				if (substr(L[i], 1, 1) == "a") V[++n] = v; else O[++no] = v
			}
			for (i = 2; i <= n; i++) { x = V[i]; for (j = i - 1; j > 0 && length(V[j]) < length(x); j--) V[j + 1] = V[j]; V[j + 1] = x }
			for (i = 1; i <= n; i++) R[i] = rx(V[i])
			# a longer value of another kind ("Claude Code" beside "Claude") is matched first by the pairs, as the
			# agentsync report matches the longest value first: its matches are left to redact_stream whole
			for (i = 1; i <= no; i++) Q[i] = rx(O[i])
			for (i = 1; i < 256; i++) ord[sprintf("%c", i)] = i
			nib = "\016\017\020\021\022\023\024\025\026\027\030\031\032\033\034\035"
		}
		function enc(s,    i, b, o) {
			o = "\004"
			for (i = 1; i <= length(s); i++) { b = ord[substr(s, i, 1)]; o = o substr(nib, int(b / 16) + 1, 1) substr(nib, b % 16 + 1, 1) }
			return o "\005"
		}
		function edge(c) { return c == "" || c ~ /[ \t]/ || index(",;:()[]\047\"`.-_", c) > 0 }
		function pathy(s, a, b) { # whether the blank-delimited token around s[a..b] holds a path sign
			while (a > 1 && substr(s, a - 1, 1) !~ /[ \t]/) a--
			while (b < length(s) && substr(s, b + 1, 1) !~ /[ \t]/) b++
			return substr(s, a, b - a + 1) ~ /[\/~\\]/
		}
		function protect(span,    low, i, j, k, p, s, l, ok, out) {
			low = tolower(span); split("", cov); split("", take)
			for (i = 1; i <= no; i++) {
				if (Q[i] == "") continue
				p = 1
				while (p <= length(low) && match(substr(low, p), Q[i])) {
					s = p + RSTART - 1; l = RLENGTH
					# no substr(span, 0, 1): BSD awk gives the first character for it
					if (l > 0 && (s == 1 || substr(span, s - 1, 1) !~ /[A-Za-z0-9]/) && substr(span, s + l, 1) !~ /[A-Za-z0-9]/)
						for (j = s; j < s + l; j++) cov[j] = 1
					p = s + 1
				}
			}
			for (i = 1; i <= n; i++) {
				if (R[i] == "") continue
				p = 1
				while (p <= length(low) && match(substr(low, p), R[i])) {
					s = p + RSTART - 1; l = RLENGTH
					ok = l > 0 && edge(s > 1 ? substr(span, s - 1, 1) : "") && edge(substr(span, s + l, 1)) && !pathy(span, s, s + l - 1)
					for (j = s; ok && j < s + l; j++) if ((j in cov) || (j in held)) ok = 0
					if (ok) { take[s] = l; for (j = s; j < s + l; j++) held[j] = 1; p = s + l } else p = s + 1
				}
				split("", held)
				for (j in take) for (k = j; k < j + take[j]; k++) held[k] = 1
			}
			split("", held)
			out = ""; j = 1
			while (j <= length(span)) {
				if (j in take) { out = out enc(substr(span, j, take[j])); j += take[j] } else { out = out substr(span, j, 1); j++ }
			}
			return out
		}
		# the friction log copy is fenced: a "## " line inside it is the log, not a section of the report
		fence && index($0, "~~~") == 1 { fence = 0; print; next }
		!fence && /^## / { sec = $0 }
		sec == "## Agent friction log" && !fence && $0 == "~~~text" { fence = 1; print; next }
		fence && match($0, /^[-* \t]*\**[Aa][Gg][Ee][Nn][Tt]\**[ \t]*:[ \t]*\**[ \t]*/) {
			h = substr($0, 1, RLENGTH); v = substr($0, RLENGTH + 1); t = ""
			if (match(v, /[ \t]+$/)) { t = substr(v, RSTART); v = substr(v, 1, RSTART - 1) }
			print h protect(v) t; next
		}
		fence && match($0, /[|] step 1 [|][^|]*[|] /) {
			h = substr($0, 1, RSTART + RLENGTH - 1); w = substr($0, RSTART + RLENGTH); f = ""
			# the what-text ends at the last "|", as parse_friction cuts the fix column off
			if ((c = match(w, /[|][^|]*$/))) { f = substr(w, c); w = substr(w, 1, c - 1) }
			if (match(w, /^([ \t\047"]|\342\200[\230\231])*/)) { h = h substr(w, 1, RLENGTH); w = substr(w, RLENGTH + 1) }
			if (tolower(substr(w, 1, 8)) == "prompt v" && match(substr(w, 9), /^[0-9][0-9]?[0-9]?/) && substr(w, 9 + RLENGTH, 1) !~ /[A-Za-z0-9_]/) {
				k = 8 + RLENGTH; r = substr(w, k + 1)
				if (match(r, /^[ ,:;-]+/) && (c = index(substr(r, (rl = RLENGTH) + 1), ":")) > 0) {
					# rl, not RLENGTH: protect() runs match() itself
					print h substr(w, 1, k) substr(r, 1, rl) protect(substr(r, rl + 1, c - 1)) substr(r, rl + c) f; next
				}
			}
		}
		sec == "## Summary" && (k = index($0, " · agent: ")) > 0 {
			k += length(" · agent: "); r = substr($0, k); t = ""
			if ((c = index(r, " · ")) > 0) { t = substr(r, c); r = substr(r, 1, c - 1) }
			print substr($0, 1, k - 1) protect(r) t; next
		}
		{ print }'
}
agent_restore() {
	LC_ALL=C awk '
		BEGIN { for (i = 1; i < 256; i++) chr[i] = sprintf("%c", i); for (i = 0; i < 16; i++) val[sprintf("%c", 14 + i)] = i }
		{
			out = ""
			while (match($0, "\004[\016-\035]*\005")) {
				s = substr($0, RSTART + 1, RLENGTH - 2); w = ""
				for (i = 1; i < length(s); i += 2) w = w chr[val[substr(s, i, 1)] * 16 + val[substr(s, i + 1, 1)]]
				out = out substr($0, 1, RSTART - 1) w; $0 = substr($0, RSTART + RLENGTH); kept = 1
			}
			print out $0
		}
		END { if (kept && ENVIRON["AGENT_KEPT_FILE"] != "") printf "" > ENVIRON["AGENT_KEPT_FILE"] }'
}
# A legal/records hold as Hold.describe() prints it, "hold <scope> (<config|state>): <reason> — set by <owner>[ since
# <iso>]", in doctor's governance.hold line, status's HOLD: line and a refusal's "suspended by legal/records hold:
# <hold>; <hold>", and the log line "hold <scope> released by <owner>": the reason and owner are free text (a
# matter, a person's name) that no pair names, so they are cut by the fixed words, as setup_report._HOLD_SET_RE,
# _HOLD_MORE_RE and _HOLD_RELEASED_RE cut them (B13 round 23 A8). Fail-safe: from the first hold that a " — set by "
# follows to the line's end, keeping only the time and a fixed ending the line closes on (". Release it first
# (records owner)." or " (purge and compaction suspended)"), so a stop phrase inside a reason or owner hides more,
# never less: "hold <scope> (<origin>)[ since <iso>]: reason and owner not shown[<ending>]"; a refusal joining N
# more reads "hold <scope> (<origin>) and N more hold(s): reasons and owners not shown[<ending>]"; the release
# "hold <scope> released (owner not shown)". agentsync status still prints both. Before the pairs, as the Python
# report cuts them before its pass. A hold the hold list lost (origin "audit", governance.lost_holds, or "record"
# when only hold-record.json keeps it: B13 round 30 ruling 42, C313) is cut too, keeping agentsync's fixed reason:
# "hold <scope> (audit|record)[ since <iso>]: lost from the hold list, owner not shown[<ending>]"; and its
# governance.hold FAIL ("... no longer lists the hold on <scope> set by <owner>[ at <iso>] (kept by <records>)
# ...") reads "... on <scope> (owner not shown)" and then the line from its last fixed
# anchor (the last record clause, " (kept by " or the older " (audit.jsonl", with the " at <iso>" right before it;
# with no record clause, nothing),
# so an owner holding one hides more, never less, as setup_report._LOST_HOLD_RE cuts it (lane RA's round 29
# ruling 23 patterns: C101, C119, C156, C187).
hold_cut() {
	LC_ALL=C awk '
		function word(s, at) { return at > 1 && substr(s, at - 1, 1) ~ /[A-Za-z0-9_]/ } # no word boundary before at
		function ends(s, e) { return length(s) >= length(e) && substr(s, length(s) - length(e) + 1) == e }
		# the lost hold FAIL: the owner, cut through the last fixed anchor on the line (ruling 23)
		function lostcut(s,    out, at, rest, r, k, cut, iso, pre) {
			out = ""
			iso = " at [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9](\\.[0-9]+)?(Z|[+-][0-9][0-9]:?[0-9][0-9])?"
			while (match(s, /no longer lists the hold on [^ \t\r\f\v]+ set by /)) {
				if (word(s, RSTART)) { out = out substr(s, 1, RSTART); s = substr(s, RSTART + 1); continue }
				at = RSTART + RLENGTH; out = out substr(s, 1, at - 9) " (owner not shown"
				rest = substr(s, at); cut = ""
				# the last record clause, with the time only when it stands right before it (lane RA after a
				# cross-vendor review: the last time first leaked "Avery at <iso> Quill" on a line with no set time)
				for (r = rest; (k = index(r, " (")); r = substr(r, k + 1)) if (substr(r, k, 10) == " (kept by " || substr(r, k, 13) == " (audit.jsonl") cut = substr(r, k)
				# with no record clause, which agentsync never writes, nothing after it: the whole rest goes
				# one bracket when no time stands between (B13 round 33 C710; setup_report lost())
				if (cut == "") return out ")"
				pre = substr(rest, 1, length(rest) - length(cut))
				if (match(pre, iso "$")) return out ")" substr(pre, RSTART) cut
				return out "; " substr(cut, 3)
			}
			return out s
		}
		{
			s = lostcut($0); out = ""; set = " \342\200\224 set by "; held = ""
			while (match(s, /hold [^ \t\r\f\v]+ \((config|state|audit|record)\): /)) {
				at = RSTART; len = RLENGTH
				if (word(s, at) || !index(substr(s, at + len), set)) { out = out substr(s, 1, at); s = substr(s, at + 1); continue }
				head = substr(s, at, len - 2); whole = substr(s, at); out = out substr(s, 1, at - 1)
				tail = substr(s, at + len)
				while ((j = index(tail, set))) tail = substr(tail, j + length(set)) # after the last " — set by "
				sub(/[ \t]*$/, "", tail)
				end = ""
				if (ends(tail, ". Release it first (records owner).")) end = ". Release it first (records owner)."
				else if (ends(tail, " (purge and compaction suspended)")) end = " (purge and compaction suspended)"
				tail = substr(tail, 1, length(tail) - length(end)); when = ""
				reason = substr(s, at + len); j = 0
				for (r = reason; (k = index(r, set)); r = substr(r, k + length(set))) j += k + length(set) - 1
				reason = substr(reason, 1, j - length(set))
				if (match(tail, / since [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9](\.[0-9]+)?(Z|[+-][0-9][0-9]:?[0-9][0-9])?$/)) when = substr(tail, RSTART)
				more = 0; w = substr(whole, len + 1)
				while (match(w, /; hold [^ \t\r\f\v]+ \((config|state|audit|record)\): /)) { more++; w = substr(w, RSTART + RLENGTH) }
				if (more) held = head " and " more " more hold" (more > 1 ? "s" : "") ": reasons and owners not shown" end
				else if (head ~ / \((audit|record)\)$/ && reason == "lost from the hold list") held = head when ": lost from the hold list, owner not shown" end
				else held = head when ": reason and owner not shown" end
				s = ""
				break
			}
			s = out held s; out = ""
			while (match(s, /hold [^ \t\r\f\v]+ released by /)) {
				if (word(s, RSTART)) { out = out substr(s, 1, RSTART); s = substr(s, RSTART + 1); continue }
				head = substr(s, RSTART, RLENGTH); sub(/ released by $/, "", head)
				s = substr(s, 1, RSTART - 1) head " released (owner not shown)"
				break
			}
			print out s
		}'
}
redact_stream() {
	# Longest value first, as the Python report does: "Plans Archive" before "Plans", a folder before its org.
	# Every stage byte-wise: under a UTF-8 locale macOS cut and sort stop at the first pair that is not UTF-8
	# (printf %q writes one for a curly apostrophe or an NFD accent) and every pair after it is lost. A $'..'
	# word (install.log's args, a re-run line in the friction log) is <path> first: its octal bytes match no
	# pair, so it would show the escaped folder name. awk too: macOS awk's index and substr are byte-wise, but a
	# regex match (the placeholder match, the word test) under UTF-8 exits at a byte that is not UTF-8 on its
	# own ("Jane" + U+2019), and the placeholder match runs on every line. A by-hand purge's id (governance's
	# queue_lost fix rebuilds `purge id=<guid>:<file number>`) is <its id>, its words kept, as
	# setup_report._PURGE_ID_RE writes it: the id runs to a blank, backtick or quote, and one already a
	# placeholder stays (B13 round 30 ruling 35, lane RA's report half). The pairs are read once, before the
	# stream, and typed_note_cut takes them with the configured folders' CloudStorage parts (B13 round 39 C1601).
	local pairs="" cfg raw allcfg listed refused_logins="" refused_words=""
	# read whole first, so a crash part way through is a failure, never a shorter list (B13 round 40 C1836)
	raw="$(redaction_pairs </dev/null)" || {
		redact_failed
		cat >/dev/null
		return 1
	}
	# a refused ~name value's login and name (flags L and W, C3402) go to foreign_home_cut, never to the pairs
	refused_logins="$(printf '%s\n' "$raw" | LC_ALL=C awk -F '\t' '$3 == "L" { print length($1) "\t" $1 }' |
		LC_ALL=C sort -t "$(printf '\t')" -k1,1nr -k2,2 -u | LC_ALL=C cut -f 2-)" || refused_logins=""
	refused_words="$(printf '%s\n' "$raw" | LC_ALL=C awk -F '\t' '$3 == "W" { print $1 }' | LC_ALL=C sort -u)" || refused_words=""
	raw="$(printf '%s\n' "$raw" | LC_ALL=C awk -F '\t' '$3 != "L" && $3 != "W"')" || raw=""
	[ -z "$raw" ] || pairs="$(printf '%s\n' "$raw" | CUT_SEP="$CUT_SEP" CUT_SEP_ERE="${CUT_SEP_ERE:-}" LC_ALL=C awk -F '\t' "$SEP_RUN_AWK"'{ k = $1; if ($3 == "f" || $3 == "j" || $3 == "o") gsub(sepere(), "", k); print length(k) "\t" $0 }' |
		LC_ALL=C sort -t "$(printf '\t')" -k1,1nr -s | LC_ALL=C cut -f 2-)"
	cfg="$({ [ -f "$CONFIG" ] && config_path_values; } </dev/null 2>/dev/null | LC_ALL=C sed -n 's#^.*/Library/CloudStorage/[^/]*/##p')" || cfg=""
	# the names step 1's list gave and every configured path, so the cut tells a listed-only placeholder (C2062)
	allcfg="$({ [ -f "$CONFIG" ] && config_path_values; } </dev/null 2>/dev/null)" || allcfg=""
	listed="$(listed_folder_names </dev/null 2>/dev/null | LC_ALL=C sed -n 's/^keep	//p')" || listed=""
	# a config or pandoc path pair (flag c) written as a $'..' word (debug_path under LC_ALL=C, a TAB in the
	# path under either locale) takes its own cut, ~/<path>, before every other $'..' word is <path>, as the
	# agentsync report's alias for it matches first (B13 round 44 ruling 171, C2671)
	REDACT_PAIRS="$pairs" LC_ALL=C awk 'BEGIN {
			n = split(ENVIRON["REDACT_PAIRS"], L, "\n")
			for (i = 1; i <= n; i++) if (split(L[i], f, "\t") >= 3 && f[3] == "c" && index(f[1], "$\047")) { m++; v[m] = f[1]; p[m] = f[2] }
		}
		{ for (i = 1; i <= m; i++) { s = $0; o = ""; while ((j = index(s, v[i])) > 0) { o = o substr(s, 1, j - 1) p[i]; s = substr(s, j + length(v[i])) } $0 = o s } print }' |
		LC_ALL=C sed -E "s/\\\$'([^'\\\\]|\\\\.)*'?/<path>/g" |
		LC_ALL=C sed -E "s/(^|[^A-Za-z0-9_-])(purge (--queue --forget )?id=)[^<[:space:]\`'\"][^[:space:]\`'\"]*/\\1\\2<its id>/g" |
		LC_ALL=C sed -E -f <(gov_value_sed) | hold_cut |
		REDACT_PAIRS="$pairs" REPO_SLUG="$(repo_slug)" \
		FIXED_PHRASES="$FIXED_CAPS_PHRASES|$FIXED_VALUE_PHRASES" AGENTSYNC_VERBS="$AGENTSYNC_VERBS" CUT_SEP="$CUT_SEP" CUT_SEP_ERE="${CUT_SEP_ERE:-}" LC_ALL=C awk "$SEP_RUN_AWK"'
	function tsp(x) { gsub(/\t/, " ", x); return x } # each TAB a space, one byte for one (C2671)
	# The line is kept as pieces, plain text or a placeholder (held): a later pair never matches inside a
	# placeholder an earlier one wrote ("<name>" stays whole beside a folder named "name"), as in the Python
	# report, which replaces in one pass. A held piece ends in ">" or "~", or is followed by no word character,
	# as the line it stood in did. A placeholder already in the text (the friction log of an earlier report; an
	# agent may copy one from either report or from it-request.md, whose <org>, <Org>, <team> and <TEAMID>
	# are template fields) is held from the start: only these names, since "<jdoe>" may be the login itself.
	# So is the locator of this repository (github.com/ or github.com: and the owner/repo of ISSUE_URL, any case,
	# not followed by a word character): on a Mac whose full name run together is its public owner, the name
	# pairs cut the issue link and the source URL to github.com/<name>/..., as setup_report.Redactor holds it.
	# So are the fixed names of agentsync itself (B13 round 8 J71, the shell twin of H74): agent-context, agent-context-sync
	# and agent-context-sync.git right after a "/", and not followed by a word character, a hyphen or a dot and a
	# word character; and the word agentsync. A one-word organisation named agent or context cut them otherwise
	# (~/<org-1>-context/setup, <org-1>sync, com.<org-1>sync.poll), which the Python report keeps whole. A name
	# is held only where no longer pair covers it, as the Python report checks for a longer value: else a folder
	# named "agent-context Fabrikam" lost its first words to the hold and printed the rest in clear.
	# A heading of the report itself is never redacted, as in the Python report.
	# A pair flagged f or j (a folder or an organisation) is matched as setup_report.Redactor matches a fuzzy
	# value (B13 round 10 L66): a regex of its words, each ASCII letter in either case, any run of blanks, "_",
	# "-" or "\" (printf %q) or none between words (j: at least one, or a CamelCase boundary with the case as
	# written there), a "\" allowed before any other ASCII sign, as %q writes it; a match only where no ASCII
	# letter or digit is right before or after it (when the value starts or ends with a letter, a digit or a
	# byte outside ASCII). Sorted by its length without separators, as Python sorts by _norm. The NFC, NFD and
	# accentless forms stay pairs of their own (add_forms).
	function letters(t, up, low, i, c, out) { # one word; up: its first letter in upper case only, low: its last in lower
		out = ""
		for (i = 1; i <= length(t); i++) {
			c = substr(t, i, 1)
			if (c ~ /[A-Za-z]/) out = out ((i == 1 && up) ? toupper(c) : (i == length(t) && low) ? tolower(c) : "[" toupper(c) tolower(c) "]")
			else if (c ~ /[0-9]/ || c ~ "[\200-\377]") out = out c
			else out = out "\\\\?" (c == "^" || c == "]" ? "\\" c : "[" c "]")
		}
		return out
	}
	function fuzzy(k, v, jn, i, c, p, q, nt, tok, cur, a, b) {
		nt = 0; cur = ""
		for (i = 1; i <= length(v); i++) { # its words: split at separators and at CamelCase boundaries (_tokens)
			c = substr(v, i, 1)
			if (c ~ SEPC) { if (cur != "") tok[++nt] = cur; cur = ""; continue } # CUT_SEP (C1890)
			# a non-line-breaking blank, several bytes, splits too (C3405)
			if (SEPM != "" && match(substr(v, i), "^(" SEPM ")")) { if (cur != "") tok[++nt] = cur; cur = ""; i += RLENGTH - 1; continue }
			p = substr(v, i - 1, 1); q = substr(v, i + 1, 1)
			# a byte outside ASCII before the capital is read as a small letter ("CaféPlans")
			if (cur != "" && c ~ /[A-Z]/ && (p ~ /[a-z0-9]/ || p ~ "[\200-\377]" || (p ~ /[A-Z]/ && q ~ /[a-z]/))) { tok[++nt] = cur; cur = "" }
			cur = cur c
		}
		if (cur != "") tok[++nt] = cur
		if (!nt) return
		a = ""
		# the list spelling\047s \t, \n and \r between words are separators too, as the TAB, newline or return they
		# stand for (B13 round 38 C1414: a whitespace escape in sources.toml is read as a space)
		for (i = 1; i <= nt; i++) a = a (i > 1 ? (jn ? "(" SEPR "|\\\\[tnr])+" : "(" SEPR "|\\\\[tnr])*") : "") letters(tok[i], 0, 0)
		if (jn && nt >= 2) { # "HoMe": a small letter, then the next word\047s capital, as written
			b = ""
			for (i = 1; i <= nt; i++) {
				if ((i < nt && substr(tok[i], length(tok[i]), 1) !~ /[A-Za-z]/) || (i > 1 && substr(tok[i], 1, 1) !~ /[A-Za-z]/)) { b = ""; break }
				b = b letters(tok[i], i > 1, i < nt)
			}
			if (b != "") a = "(" a ")|(" b ")"
		}
		rx[k] = a
		key[k] = tolower(tok[1]); sub(/[^a-z0-9].*$/, "", key[k]) # a word every match holds, in lower case
		lead[k] = substr(v, 1, 1) ~ /[A-Za-z0-9]/ || substr(v, 1, 1) ~ "[\200-\377]"
		trail[k] = substr(v, length(v), 1) ~ /[A-Za-z0-9]/ || substr(v, length(v), 1) ~ "[\200-\377]"
		for (i = 1; i < k; i++) if ((i in rx) && rx[i] == a && ph[i] == ph[k]) delete rx[k] # one form of many
	}
	function keep(text, isheld) { if (text != "") { m++; tx[m] = text; th[m] = isheld } }
	# Flag o (B13 round 11 M50): an organisation is cut out of a longer word where a small letter or a digit comes
	# before a capital it starts with (AcmeContoso), or a capital before a capital and a small letter it starts
	# with (ITContoso), and where a capital and a small letter (ContosoGroup) or a digit (Contoso2026) follow it,
	# or any capital when it ends in a small letter (ContosoHQ); never where the text before or after it, as
	# written, completes one of the identifiers hw (an organisation Drive after One, or One before Drive):
	# setup_report._org_edges, case for case.
	function org_lead(k, before, hit,    i, h, p, n, b) {
		b = substr(before, length(before), 1)
		if (!og[k] || !((b ~ /[a-z0-9]/ && substr(hit, 1, 1) ~ /[A-Z]/) || (b ~ /[A-Z]/ && substr(hit, 1, 2) ~ /^[A-Z][a-z]/))) return 0
		n = length(okey[k])
		for (i = 1; i <= nw; i++) {
			h = hw[i]
			if (length(h) <= n || tolower(substr(h, length(h) - n + 1)) != okey[k]) continue
			p = substr(h, 1, length(h) - n)
			if (length(before) >= length(p) && substr(before, length(before) - length(p) + 1) == p) return 0
		}
		return 1
	}
	function org_trail(k, hit, after,    i, h, r, n) {
		if (!og[k] || (substr(after, 1, 1) !~ /[0-9]/ && substr(after, 1, 2) !~ /^[A-Z][a-z]/ && !(substr(hit, length(hit), 1) ~ /[a-z]/ && substr(after, 1, 1) ~ /[A-Z]/))) return 0
		n = length(okey[k])
		for (i = 1; i <= nw; i++) {
			h = hw[i]
			if (length(h) <= n || tolower(substr(h, 1, n)) != okey[k]) continue
			r = substr(h, n + 1)
			if (substr(after, 1, length(r)) == r && substr(after, length(r) + 1, 1) !~ /[a-z]/) return 0
		}
		return 1
	}
	function covered(s, c, L, k, v, t, i, off, rs, rl, hit) { # 1: a pair longer than L spans s from c on, for L chars or more
		for (k = 1; k <= np; k++) {
			if (k in rx) { # a fuzzy pair by its pattern, as Python checks a longer value (B13 round 10 L66);
				# RSTART and RLENGTH of the caller, set before this runs, are kept
				rs = RSTART; rl = RLENGTH; t = s; off = 0; hit = 0
				while (!hit && match(t, rx[k])) {
					if (RLENGTH > L && off + RSTART <= c && off + RSTART + RLENGTH >= c + L) hit = 1
					off += RSTART; t = substr(t, RSTART + 1)
				}
				RSTART = rs; RLENGTH = rl
				if (hit) return 1
				continue
			}
			v = val[k]
			if (length(v) <= L) continue
			t = s; off = 0
			while ((i = (k in lv) ? index(tolower(t), lv[k]) : index(t, v)) > 0) {
				if (off + i <= c && off + i + length(v) >= c + L) return 1
				off += i; t = substr(t, i + 1)
			}
		}
		return 0
	}
	# 1: a pair whose value begins with one of agentsync\047s verbs (vpair) matches s from c on, its own edge
	# after it (setup_report keep_verb\047s guard, one for every verb: B13 round 39 C1625). RSTART and RLENGTH
	# of the caller are kept
	function verb_pair_at(s, c,    k, t, n, rs, rl, hit) {
		rs = RSTART; rl = RLENGTH; hit = 0; t = substr(s, c)
		for (k = 1; k <= np && !hit; k++) {
			if (!(k in vpair)) continue
			if (k in rx) {
				if (match(t, "^(" rx[k] ")") && !(trail[k] && substr(t, RLENGTH + 1, 1) ~ /[A-Za-z0-9]/)) hit = 1
				continue
			}
			if (fz[k]) continue # one form of many: its twin pattern is tried
			n = length(val[k])
			if ((k in lv) ? substr(tolower(t), 1, n) == lv[k] : substr(t, 1, n) == val[k])
				hit = substr(val[k], n, 1) !~ /[A-Za-z0-9]/ || substr(t, n + 1, 1) !~ /[A-Za-z0-9]/
		}
		RSTART = rs; RLENGTH = rl
		return hit
	}
	function own_at(s, best, t, i, off, c, n, x, ok) { # where an own name to hold starts in s (0: none); OL its length
		best = 0; t = s; off = 0
		while ((i = index(t, "/agent-context")) > 0) {
			c = off + i + 1; ok = 0
			for (x = 1; x <= 3 && !ok; x++) {
				n = (x == 1 ? 22 : x == 2 ? 18 : 13)
				if (n > 13 && substr(s, c + 13, n - 13) != substr("-sync.git", 1, n - 13)) continue
				ok = substr(s, c + n, 1) !~ /[A-Za-z0-9_-]/ && !(substr(s, c + n, 1) == "." && substr(s, c + n + 1, 1) ~ /[A-Za-z0-9_]/)
			}
			if (ok && !covered(s, c, n)) { best = c; OL = n; break }
			off += i; t = substr(t, i + 1)
		}
		t = s; off = 0
		while ((i = index(t, "agentsync")) > 0 && (!best || off + i < best)) {
			# a pair of the word itself (a folder named agentsync) is no hold either, as in the Python report
			if (!covered(s, off + i, 8)) {
				best = off + i; OL = 9
				# and agentsync\047s own verb after it, whole, unless a pair whose value begins with one of
				# the verbs matches right there: then no verb is held and the pair is cut as before
				# (setup_report keep_verb\047s one guard, B13 round 38 C1425, round 39 C1625)
				if (substr(s, best + 9, 1) == " " && !verb_pair_at(s, best + 10)) for (x = 1; x <= nv; x++) {
					n = length(verb[x])
					if (substr(s, best + 10, n) == verb[x] && substr(s, best + 10 + n, 1) !~ /[A-Za-z0-9_-]/) { OL = 10 + n; break }
				}
				break
			}
			off += i; t = substr(t, i + 1)
		}
		return best
	}
	function repo_at(s, low, best, k, p, t, i, off, n) { # where the locator starts in s (0: nowhere); RL its length
		best = 0
		for (k = 1; k <= 2; k++) {
			p = "github.com" (k == 1 ? "/" : ":") slug; t = low = tolower(s); off = 0
			while (slug != "" && (i = index(t, p)) > 0) {
				n = length(p)
				if (substr(t, i + n, 4) == ".git" && substr(t, i + n + 4, 1) !~ /[A-Za-z0-9_-]/) n += 4
				if (substr(t, i + n, 1) !~ /[A-Za-z0-9_-]/) {
					if (!best || off + i < best) { best = off + i; RL = n }
					break
				}
				off += i; t = substr(t, i + 1)
			}
		}
		return best
	}
	# whether the bytes at..at+n-1 of t stand wholly inside one of the fixed phrases of agentsync written out in t
	# (FIXED_PHRASES; setup_report._in_fixed_phrase): case as written, byte-wise, "#" a count
	function sysdata(t) { return length(t) >= 20 && tolower(substr(t, length(t) - 19)) == "/system/volumes/data" } # C947, C1018
	function in_fixed(t, at, n,    q, u, off) {
		for (q = 1; q <= nfp; q++) {
			u = t; off = 0
			while (u != "" && match(u, fpx[q])) {
				if (off + RSTART <= at && at + n <= off + RSTART + RLENGTH) return 1
				off += RSTART; u = substr(u, RSTART + 1)
			}
		}
		return 0
	}
	BEGIN {
		SEPC = ENVIRON["CUT_SEP"] # a separator byte, the block\047s class (B13 round 40 C1890 with C1837)
		SEPR = seprun() # the run between a value\047s words: CUT_SEP but agent_protect\047s delimiters
		SEPM = sepmb() # and the multibyte blanks, each a separator (C3405)
		SEPE = sepere() # one separator of either kind, for a value\047s key
		STOP = " \t\r\f\v\"\047`()[]{},;" # foreign_home_cut\047s: setup_report._CUT_BYTES less the newline (ruling 112)
		slug = tolower(ENVIRON["REPO_SLUG"])
		n = split(ENVIRON["FIXED_PHRASES"], fp, "|"); nfp = 0
		for (q = 1; q <= n; q++) { # each phrase as a regex: its signs escaped, "#" one or more digits; none empty
			if (fp[q] == "") continue
			fpx[++nfp] = ""
			for (i = 1; i <= length(fp[q]); i++) {
				c = substr(fp[q], i, 1)
				fpx[nfp] = fpx[nfp] (c == "#" ? "[0-9]+" : index("\\^$.[]|()*+?{}/", c) ? "\\" c : c)
			}
		}
		np = split(ENVIRON["REDACT_PAIRS"], rows, "\n")
		for (k = 1; k <= np; k++) {
			split(rows[k], f, "\t"); val[k] = f[1]; ph[k] = f[2]
			# a proxy value is matched in any ASCII case, as setup_report registers it (ignore_case or url mode):
			# under LC_ALL=C tolower keeps every byte where it is, so the offsets found in the lower-cased text cut
			# the line as written (B13 round 13 O2, O67). Its kind is in its placeholder: no other pair writes one
			if ((index(f[2], "<proxy-") || index(f[2], "<link-")) && !(f[3] == "f" || f[3] == "j" || f[3] == "o")) lv[k] = tolower(f[1]) # a link: ignore_case (B13 round 17 U61)
			if (f[3] == "i" || f[3] == "h") lv[k] = tolower(f[1]) # a project folder: ignore_case, a whole word (B13 round 18 V46)
			if (f[3] == "f" || f[3] == "j" || f[3] == "o") { fz[k] = 1; fuzzy(k, f[1], f[3] == "j"); og[k] = f[3] == "o" }
			if (og[k]) { okey[k] = tolower(f[1]); gsub(SEPE, "", okey[k]) }
		}
		nv = split(ENVIRON["AGENTSYNC_VERBS"], verb, "|") # longest first, as setup_report.agentsync_verbs
		for (k = 1; k <= np; k++) { # the pairs whose value begins with any verb, as keep_verb\047s verb_longer
			pn = tolower(val[k]); gsub(SEPE, "", pn)
			for (x = 1; x <= nv; x++) { vn = verb[x]; gsub(/-/, "", vn); if (index(pn, vn) == 1) { vpair[k] = 1; break } }
		}
		nh = split("# agentsync setup report|## Summary|## Agent friction log|## Environment|## Installer|" \
			"## Configuration|## Doctor|## Status|## Background runs|## Recent errors", hd, "|")
		for (k = 1; k <= nh; k++) heading[hd[k]] = 1
		# the identifiers of agentsync itself, held whole beside an organisation of flag o ("One", "Cloud"):
		# setup_report._HELD_IDENTIFIERS, a test keeps them equal (B13 round 11 M50); and CamelCase words the
		# report prints itself, FluidAudio and LaunchAgent(s) (B13 round 12 N57), the plist keys and the doctor
		# words (B13 round 13 O54, O68: "environment" is a report word here, not in the Python report)
		nw = split("OneDrive GoogleDrive SharedLibraries Dropbox Box Egnyte CloudStorage SharePoint GitHub FluidAudio LaunchAgent LaunchAgents ProgramArguments EnvironmentVariables StandardOutPath StandardErrorPath StartInterval StartCalendarInterval RunAtLoad ProcessType LowPriorityIO ThrottleInterval LimitLoadToSessionType MaterializeDatalessFiles AgentSyncLauncher CodeDirectory CodeRequirement SystemPolicyAllFiles TeamIdentifier TeamID sharedRepository OpenDocument insteadOf macOS iTerm", hw, " ")
	}
	# and the opener of the friction fence, a line the report itself writes (a "~~~" in the log is broken up
	# before it gets here): a folder or a source id named "text" does not turn it into a placeholder (B13 round 7 H41)
	$0 in heading || $0 == "~~~text" { print; next }
	{
		m = 0; s = $0
		while (1) {
			if (!match(s, /<(name|user|host|mdmhost|tmp|path|serial|label|remote|value|org|Org|team|TEAMID|its id|(org|folder|library|source|email|guid|hash|commit|proxy|link)-([0-9]+|N))>/)) RSTART = 0
			if ((r = repo_at(s)) && (!RSTART || r < RSTART)) { RSTART = r; RLENGTH = RL }
			if ((r = own_at(s)) && (!RSTART || r < RSTART)) { RSTART = r; RLENGTH = OL }
			if (!RSTART) break
			keep(substr(s, 1, RSTART - 1), 0)
			keep(substr(s, RSTART, RLENGTH), 1)
			s = substr(s, RSTART + RLENGTH)
		}
		keep(s, 0)
		ns = m
		for (j = 1; j <= m; j++) { seg[j] = tx[j]; held[j] = th[j] }
		low = tolower($0)
		for (k = 1; k <= np; k++) {
			if (split(rows[k], f, "\t") < 2) continue
			v = f[1]
			if (k in fz) {
				if (!(k in rx) || (key[k] != "" && !index(low, key[k])) || !match($0, rx[k])) continue
				m = 0
				for (j = 1; j <= ns; j++) {
					if (held[j]) { keep(seg[j], 1); continue }
					s = seg[j]; acc = ""
					while (match(s, rx[k])) {
						i = RSTART; n = RLENGTH
						pre = (i > 1) ? substr(s, i - 1, 1) : substr(acc, length(acc), 1)
						post = substr(s, i + n, 1)
						if ((lead[k] && pre ~ /[A-Za-z0-9]/ && !org_lead(k, acc substr(s, 1, i - 1), substr(s, i, n))) ||
							(trail[k] && post ~ /[A-Za-z0-9]/ && !org_trail(k, substr(s, i, n), substr(s, i + n)))) {
							acc = acc substr(s, 1, i); s = substr(s, i + 1); continue
						}
						keep(acc substr(s, 1, i - 1), 0); acc = ""
						keep(f[2], 1)
						s = substr(s, i + n)
					}
					keep(acc s, 0)
				}
				ns = m
				for (j = 1; j <= m; j++) { seg[j] = tx[j]; held[j] = th[j] }
				continue
			}
			# a flag-c pair with a blank matches a TAB or a space at each blank (tsp: the line with each TAB a space,
			# byte for byte), as doctor prints a TAB in a configured pandoc_path raw (B13 round 44 ruling 171, C2671)
			tb = (f[3] == "c" && index(v, " ") > 0)
			if ((k in lv) ? !index(low, lv[k]) : !index(tb ? tsp($0) : $0, v)) continue # every plain piece is a piece of the input line
			n = length(v); word = (f[3] == "w" || f[3] == "i" || f[3] == "h" || f[3] == "H"); tail = (f[3] == "t"); alnum = (f[3] == "e"); m = 0
			arg = (f[3] == "a") # a --source-local argument: only where it ends, never a prefix of a longer one (B13 round 22 Z77)
			# a home under /Users/: it ends only where STOP (setup_report._CUT_BYTES) ends a component, a `/` or the
			# line end, or before `\"` (B13 round 36 ruling 112, C1017: a no-break space, a `+` or a `:` after it is
			# another home; round 35 C941: printf %q\047s `\ ` too), and never right after a letter, a digit, `_`, `.`
			# or `-` but in /System/Volumes/Data, in any case (C1018), so a same-login home behind a volume reaches
			# foreign_home_cut as /Volumes/.../Users/<user>/ and is cut (C947)
			esc = (f[3] == "u")
			# a whole config path (flag c) runs on to its path token\047s end, a sentence-final `.` and every
			# terminator kept, as setup_report._CUT_TOKEN_END does: `sources.toml-PrivateBackup` keeps no suffix (B13
			# round 42 ruling 147, C2290; makes worse True for a boundary-only match)
			cf = (f[3] == "c")
			hv = (f[3] == "h" || f[3] == "H"); line = ""
			if (hv) for (j = 1; j <= ns; j++) line = line seg[j] # the line as it stands, for in_fixed
			at = 0 # the bytes of the line before s
			for (j = 1; j <= ns; j++) {
				if (held[j]) { keep(seg[j], 1); at += length(seg[j]); continue }
				s = seg[j]; acc = ""
				while ((i = (k in lv) ? index(tolower(s), lv[k]) : index(tb ? tsp(s) : s, v)) > 0) {
					pre = (i > 1) ? substr(s, i - 1, 1) : substr(acc, length(acc), 1)
					post = substr(s, i + n, 1)
					nn = n
					if (cf) {
						# a printf-%q \x whose x is not " sits inside the token; \" or a line-final \ ends it,
						# and a . before either is a sentence end, as setup_report._CUT_TOKEN_END reads them
						# (B13 round 43 ruling 158, C2496)
						q = i + n; ls = length(s)
						while (q <= ls) {
							ch = substr(s, q, 1)
							if (ch == "\\" && q < ls && substr(s, q + 1, 1) != "\"") { q += 2; continue }
							if (ch == "\\" || ch ~ /[] \t\r\f\013\047"),;:|]/) break
							if (ch == ".") {
								after = substr(s, q + 1, 1)
								if (q == ls || after ~ /[] \t\r\f\013\047"),;:|]/ || (after == "\\" && (q + 1 == ls || substr(s, q + 2, 1) == "\""))) break
							}
							q++
						}
						nn = q - i
					}
					if ((word && (pre ~ /[A-Za-z0-9_]/ || post ~ /[A-Za-z0-9_]/)) || (tail && post ~ /[A-Za-z0-9_.-]/) || (esc && !(post == "" || post == "/" || index(STOP, post) || (post == "\\" && substr(s, i + n + 1, 1) == "\""))) || (esc && pre ~ /[A-Za-z0-9_.-]/ && !sysdata(acc substr(s, 1, i - 1))) || (alnum && post ~ /[A-Za-z0-9]/) || (arg && post != "" && post !~ /[ \t"\047),;\]]/)) {
						acc = acc substr(s, 1, i + n - 1)
					} else if (hv && in_fixed(line, at + i, n)) {
						acc = acc substr(s, 1, i + n - 1) # a fixed phrase of agentsync, not the value (ruling 39, C338, C397)
					} else {
						keep(acc substr(s, 1, i - 1), 0); acc = ""
						keep(f[2], 1)
						if (hv) { # a hold value that is a report word was cut (D80); each word once (C339)
							hk = (f[4] != "") ? f[4] : tolower(f[1])
							if (!(hk in hseen)) { hseen[hk] = 1; hn++ }
						}
						n2 = nn
					}
					if (n2 == "") n2 = n
					at += i + n2 - 1; s = substr(s, i + n2); n2 = ""
				}
				at += length(s)
				keep(acc s, 0)
			}
			ns = m
			for (j = 1; j <= m; j++) { seg[j] = tx[j]; held[j] = th[j] }
		}
		line = ""
		for (j = 1; j <= ns; j++) line = line seg[j]
		print line
	}
	END { if (hn && ENVIRON["HOLD_WORD_FILE"] != "") print hn > ENVIRON["HOLD_WORD_FILE"] } # the words cut, each once' |
		REFUSED_LOGINS="$refused_logins" REFUSED_WORDS="$refused_words" foreign_home_cut |
		typed_note_cut "$pairs" "$cfg" "$listed" "$allcfg"
}
# A path in another home (a moved home's install.log source= or args=, a --source in another account's folder) is
# cut whole to /Users/<path>, the form a --source-local argument already gets, uncounted, as setup_report.Redactor
# cuts it (B13 round 34 ruling 91, C822): after the pairs pass, so this home is already ~ and the login <user>,
# and before typed_note_cut's head cuts, as setup_report's red.redact cuts other homes before its head cuts, so
# a head's value reads /Users/<path> or /Volumes/<path>, which cut() keeps: after them, a head ended the value
# at its first blank and the later words of a name with a blank printed (B13 round 43 ruling 158, C2468).
# `/users` in any case and one or more `/` (B13 round 35 ruling 102, C947), not right after a letter, a digit, `_`,
# `.` or `-`, and its next component neither `Shared` nor `<user>` nor an already-cut `<path>`, each whole: any
# other placeholder an earlier pass made, or one a component opens with (`<value>`, `<org-1>`, `<name>`,
# `<user>.old`, `<user>\ 1`), is cut, never kept by a prefix test (C901, C992). A volume in front is cut with it,
# found by looking back from that `/users/` (C947, C979), its prefix in any case (B13 round 36 C1018):
# `/System/Volumes/Data` right before it prints `/Users/<path>`, the login still kept; the first `/Volumes/` before
# it on the line that no letter, digit, `_`, `.` or `-` precedes (any depth, over every byte between, blanks,
# quotes, backticks, brackets, `,` and `;` included, as setup_report does: C1016, C1064; the `/users/` not right
# after a blank or a `/`) prints `/Volumes/<path>`, the login cut too; the guard reads the byte before the volume.
# Right after a quote or a backtick the path runs to the same mark's next one on the line; else one component, a
# `\` taking the byte after it (printf %q), then each `/` component, a component after `CloudStorage` or opening
# `OneDrive - ` (either in any case: B13 round 37 ruling 120, C1285) running to the next `/` when one follows, never
# past a quote, a backtick, `):` or `, stored as ` (C912, C1069), each other one up to a byte of STOP: a blank, an end
# or a stop of setup_report._CUT_BYTES, one
# table for both reports (ruling 112, C1017). After an unquoted blank the cut goes on over each blank-separated
# word that holds a `/`, has no `=` or `://`, does not open with `-`, `/` or `~` and is not digits and `/` alone
# (C981); the first other word, and anything after a quote, a backtick, a bracket, `,` or `;`, is left as it is
# (the legend's limit, C946). Byte-wise, no regex lookahead (BSD has none). A skipped `/users/` stays in the text the
# next one's volume look-back reads, from an offset each cut resets, so a volume before a skipped `Shared`, `<user>`
# or `<path>` is found and one an earlier cut used never is, as setup_report's matches never overlap (B13 round 37
# ruling 120, C1253). With `recut` (report_recut, over a report agentsync rendered): a `/Volumes/<path>` an older
# cut left followed by a path byte (not STOP, `/` or the end) is cut on as a cut's tail is, a `/Users/<path>` so
# followed being a component other than `<path>` already; a current render has neither, so it comes back byte for
# byte (C1210, C1237).
foreign_home_cut() {
	LC_ALL=C RECUT="${1:-}" QUANTITY="${CUT_TILDE_QUANTITY_WORDS:-}" awk '
	function upto(s, k, slash,    ch) { # the first byte at or after k that ends the path (slash: "/" ends it too)
		while (k <= length(s)) {
			ch = substr(s, k, 1)
			if (ch == "\\" && k < length(s)) { k += 2; continue }
			if (index(STOP, ch) || (slash && ch == "/")) break
			k++
		}
		return k
	}
	function volume(s, i,    j, at, v, low) { # where a /Volumes/ prefix of the /users/ at i starts, else 0
		if (i < 2 || substr(s, i - 1, 1) ~ /[ \t\/]/) return 0
		at = 1; low = tolower(s)
		# recut: a /Volumes/<path> a cut printed is no volume, and none before it is looked back to
		if (recut) while ((j = index(substr(low, at, i - at), "/volumes/<path>")) > 0) at += j + 14
		while ((j = index(substr(low, at, i - at), "/volumes/")) > 0) {
			v = at + j - 1
			if (!(v > 1 && substr(s, v - 1, 1) ~ /[A-Za-z0-9_.-]/)) return v
			at = v + 1
		}
		return 0
	}
	# B13 round 48 ruling 217 (C3435; privacy): where a quoted path closes, as setup_report\047s quoted patterns
	# read it, `(?:[^q\n\\]|\\.)+(?=q)`: the first p at or after k that no backslash escapes, a backslash
	# taking the byte after it, else 0, so `"~login/a\" b/c"` is cut to its last quote, not its first.
	function qend(s, k, p,    ch) {
		while (k <= length(s)) {
			ch = substr(s, k, 1)
			if (ch == "\\") { if (k == length(s)) return 0; k += 2; continue }
			if (ch == p) return k
			k++
		}
		return 0
	}
	function more(w) { # C981: a word after an unquoted blank that carries the cut on
		return w != "" && index(w, "/") && !index(w, "=") && !index(w, "://") && substr(w, 1, 1) !~ /[-\/~]/ && w !~ /^[0-9\/]+$/
	}
	function rest(s, k, last,    c, r, q, e) { # where a cut whose first part ends at k ends: its / parts, then C981
		while (substr(s, k, 1) == "/") {
			c = k + 1; r = substr(s, c)
			if ((tolower(last) == "cloudstorage" || tolower(substr(r, 1, 11)) == "onedrive - ") && (q = index(r, "/")) && substr(r, 1, q - 1) !~ /["\047`]/ &&
				!index(substr(r, 1, q - 1), "):") && !index(substr(r, 1, q - 1), ", stored as ")) {
				last = substr(r, 1, q - 1); k = c + q - 1; continue
			}
			k = upto(s, c, 1); last = substr(s, c, k - c)
		}
		while (substr(s, k, 1) ~ /[ \t]/) {
			c = k
			while (substr(s, c, 1) ~ /[ \t]/) c++
			e = upto(s, c, 0)
			if (!more(substr(s, c, e - c))) break
			k = e
		}
		return k
	}
	function older(s,    out, j, b, k) { # recut: a /Volumes/<path> an older cut left before a path byte, cut on
		out = ""
		while ((j = index(tolower(s), "/volumes/<path>")) > 0) {
			b = substr(s, j + 15, 1)
			if (b == "" || b == "/" || index(STOP, b) || (j > 1 && substr(s, j - 1, 1) ~ /[A-Za-z0-9_.-]/)) {
				out = out substr(s, 1, j + 14); s = substr(s, j + 15); continue
			}
			k = rest(s, upto(s, j + 15, 1), "")
			out = out substr(s, 1, j + 14); s = substr(s, k); ncut++
		}
		return out s
	}
	# B13 round 47 ruling 207 (C3224; privacy): a ~login path, another account\047s home written with its login, as
	# setup_report._other_login_re cuts it, after the /Users/ cuts: a ~ that no letter, digit, `_`, `.`, `-` or ~
	# precedes (never HEAD~1 or a ~~~ fence), then a login-shaped word or a placeholder an earlier pass made
	# (`<org-1>`, never `<user>`, which this account\047s login is by now, nor `<path>`). Right after a quote or a
	# backtick with a `/` and a byte after it, to the same mark\047s next one; else with a `/` and a component, its
	# parts and the words after a blank as rest() reads a /Users/ path\047s, `~<user>/<path>`; else, at a `/`, a
	# STOP byte or the end, `~<user>` alone. ~/, ~+ and ~- hold no login.
	function quantity(w) { # one of report_cuts.TILDE_QUANTITY_WORDS in any case, a single trailing dot allowed
		w = tolower(w)
		if (index(QW, "|" w "|")) return 1
		return (w ~ /[^.]\.$/ && index(QW, "|" substr(w, 1, length(w) - 1) "|"))
	}
	# B13 round 48 ruling 217 (C3402): a refused value\047s name alone, a word, after every other cut: no
	# letter, digit, underscore or byte outside ASCII on either side, as the agentsync report\047s user value is cut
	function words(s,    j, out, x, w, a, z) {
		for (j = 1; j <= nrw; j++) {
			w = RW[j]; out = ""
			while ((x = index(s, w)) > 0) {
				a = (x > 1) ? substr(s, x - 1, 1) : substr(out, length(out), 1)
				z = substr(s, x + length(w), 1)
				if (a ~ /[A-Za-z0-9_]/ || a ~ "[\200-\377]" || z ~ /[A-Za-z0-9_]/ || z ~ "[\200-\377]") { out = out substr(s, 1, x); s = substr(s, x + 1); continue }
				out = out substr(s, 1, x - 1) "<user>"; ncut++; s = substr(s, x + length(w))
			}
			s = out s
		}
		return s
	}
	function tilde(s,    out, i, p, r, n, k, b, q, e, j, c, named) {
		out = ""
		while ((i = index(s, "~")) > 0) {
			p = (i > 1) ? substr(s, i - 1, 1) : substr(out, length(out), 1)
			r = substr(s, i + 1); n = 0
			if (match(r, /^[A-Za-z_][A-Za-z0-9._-]*/)) n = RLENGTH
			else if (match(r, /^<[a-z]+(-[0-9]+)?>/) && substr(r, 1, RLENGTH) != "<user>" && substr(r, 1, RLENGTH) != "<path>") n = RLENGTH
			# B13 round 48 ruling 217 (C3402): a refused value\047s login, whatever its characters, longest first,
			# before a slash, a STOP byte or the end, as setup_report reads add_tilde_login\047s names; one as long as the
			# word already read is named too, so a refused ~a is never spared as the quantity word a
			named = 0
			for (j = 1; j <= nrl; j++) {
				c = substr(r, length(RL[j]) + 1, 1)
				if (length(RL[j]) >= n && substr(r, 1, length(RL[j])) == RL[j] && (c == "" || c == "/" || index(STOP, c))) { n = length(RL[j]); named = 1; break }
			}
			k = i + 1 + n; b = substr(s, k, 1)
			if (n && p != "" && index("\"\047`", p) && b == "/" && (q = qend(s, k + 1, p)) > k + 1) {
				out = out substr(s, 1, i - 1) "~<user>/<path>"; ncut++; s = substr(s, q); continue
			}
			if (n && p !~ /[A-Za-z0-9_.~-]/) {
				if (b == "/" && (e = upto(s, k + 1, 1)) > k + 1) {
					out = out substr(s, 1, i - 1) "~<user>/<path>"; ncut++; s = substr(s, rest(s, e, substr(s, k + 1, e - k - 1))); continue
				}
				# B13 round 48 ruling 217 (C3406): a quantity word (took ~twenty seconds, ~ten.) is no login
				# at a path end, as setup_report._other_login_re spares one; a slash after it is cut as ever
				if (b != "/" && !named && quantity(substr(r, 1, n))) { out = out substr(s, 1, i); s = substr(s, i + 1); continue }
				if (b == "" || b == "/" || index(STOP, b)) { out = out substr(s, 1, i - 1) "~<user>"; ncut++; s = substr(s, k); continue }
			}
			out = out substr(s, 1, i); s = substr(s, i + 1)
		}
		return out s
	}
	BEGIN {
		STOP = " \t\r\f\v\"\047`()[]{},;"
		QW = "|" tolower(ENVIRON["QUANTITY"]) "|"
		nrl = (ENVIRON["REFUSED_LOGINS"] == "") ? 0 : split(ENVIRON["REFUSED_LOGINS"], RL, "\n")
		nrw = (ENVIRON["REFUSED_WORDS"] == "") ? 0 : split(ENVIRON["REFUSED_WORDS"], RW, "\n")
	}
	{
		recut = (ENVIRON["RECUT"] == "recut")
		s = recut ? older($0) : $0; out = ""; from = 1
		while ((i = index(tolower(substr(s, from)), "/users/")) > 0) {
			i += from - 1
			h = i + 6
			while (substr(s, h + 1, 1) == "/") h++
			k = upto(s, h + 1, 1); comp = substr(s, h + 1, k - h - 1)
			ps = i; vol = 0
			if (i > 20 && tolower(substr(s, i - 20, 20)) == "/system/volumes/data") ps = i - 20
			else if ((v = volume(s, i)) > 0) { ps = v; vol = 1 }
			pre = (ps > 1) ? substr(s, ps - 1, 1) : substr(out, length(out), 1)
			if (comp == "" || comp == "Shared" || comp == "<path>" || (comp == "<user>" && !vol) || pre ~ /[A-Za-z0-9_.-]/) {
				from = h; continue # from the run\047s last slash: a /Users/ that starts there is read (B13 round 38 C1440)
			}
			out = out substr(s, 1, ps - 1) (vol ? "/Volumes/<path>" : "/Users/<path>"); ncut++
			if (pre != "" && index("\"\047`", pre) && (q = qend(s, h + 1, pre)) > h + 1) { s = substr(s, q); from = 1; continue }
			s = substr(s, rest(s, k, comp)); from = 1
		}
		print words(tilde(out s))
	}
	# with CUT_COUNT set, how many cuts this pass made, for report_recut\047s note (B13 round 38 C1406)
	END { if (ENVIRON["CUT_COUNT"] != "") printf "%d\n", ncut > ENVIRON["CUT_COUNT"] }'
}
# The free-text provider cut, one awk function both of its readers share (B13 round 43 ruling 160, C2498):
# typed_note_cut, whose last pass it is, and report_provider_lines, which scans another build's render with it.
# freeinit reads its inputs, the block's CUT_FREE_* rows, CUT_APPS and CUT_PROVIDER_KEPT, through ENVIRON as FREE_*
# (BSD awk takes no newline in -v); a reader without the block reads an empty head, which freecut returns on.
# a `~/Library/CloudStorage/<App>-<word>` word on any line, after every other cut: one CUT_PROVIDER_KEPT
# does not keep reads `~/Library/CloudStorage/<path>`, never numbered, its trailing CUT_FREE_TRAIL signs
# kept after (B13 round 40 C1862, as setup_report._free_provider_cuts), and since B13 round 43 ruling 158
# (C2436) its trailing blanks and tabs too (fct, FREE_CUT_TRAIL), so `Toys "q"` keeps its blank. B13 round 42 ruling 146 (C2285 with
# C2235 and C2271; privacy): the keep test read the part's first word alone, so `OneDrive-Personal
# Secret/Plans` printed whole. The part's long run goes across blanks from its start to the first `/`, a
# CUT_FREE_PART_STOP, a blank before a CUT_FREE_PATH_START (an independent path start) or the line's end,
# never stopping at a blank before `-`. A first word that is kept stays to its CUT_FREE_END byte unless the
# run reaches its `/` and is not kept whole; any other part is cut whole to the run's end, and only after a
# `/` on to a CUT_FREE_END byte and each blank-led word after it that holds a `/`, no `=` or `://`, and opens
# with none of `-`, `/` or `~` (C2050 with C2032). Two residuals are named: a tenant written without the head,
# and a kept first word whose run stops before a `/` (`OneDrive-Personal Secret then ~/x` keeps `Secret`), as
# report_cuts.FREE_PART_STOP names them; no rule built on blanks tells a tenant word from prose there (C2473)
FREECUT_AWK='function freeinit() {
	fh = ENVIRON["FREE_HEAD"]; fe = ENVIRON["FREE_END"]; ft = ENVIRON["FREE_TRAIL"]
	fstop = ENVIRON["FREE_STOP"]; fpath = ENVIRON["FREE_PATH"]
	appre = "^(" ENVIRON["FREE_APPS"] ")-"; fkept = ENVIRON["FREE_KEPT"]
	# the not-kept arm\047s trail: FREE_WORD_TRAIL plus a blank and a tab (FREE_CUT_TRAIL; B13 round 43 ruling
	# 158, C2436); a block without it reads the same set
	fct = ENVIRON["FREE_CUT_TRAIL"]; if (fct == "") fct = ft " \t"
}
function freecut(l,    out, a, r, i, w, j, p, t, x, y, z, nw, e, sl) {
	if (fh == "" || fe == "") return l # as slone: an empty head never ends the loop
	out = ""
	while ((a = index(l, fh)) > 0) {
		out = out substr(l, 1, a - 1); r = substr(l, a + length(fh))
		i = 1
		while (i <= length(r) && substr(r, i, 1) !~ fe) i++
		w = substr(r, 1, i - 1); j = index(w, "/"); p = j ? substr(w, 1, j - 1) : w
		if (p !~ appre) { out = out fh; l = r; continue }
		# the long run\047s end: the first slash, stop or blank before a path start, else past the line\047s end
		e = length(r) + 1
		if ((x = index(r, "/")) > 0) e = x
		if (fstop != "" && match(r, fstop) && RSTART < e) e = RSTART
		if (fpath != "" && match(r, fpath) && RSTART < e) e = RSTART
		sl = (substr(r, e, 1) == "/")
		if (p ~ fkept && (!sl || substr(r, 1, e - 1) ~ fkept)) { out = out fh w; l = substr(r, i); continue }
		i = e
		if (sl) {
			i = e + 1
			while (i <= length(r) && substr(r, i, 1) !~ fe) i++
			while (substr(r, i, 1) == " ") {
				y = i; while (substr(r, y, 1) == " ") y++
				z = y; while (z <= length(r) && substr(r, z, 1) !~ fe) z++
				nw = substr(r, y, z - y)
				if (nw == "" || !index(nw, "/") || index(nw, "=") || index(nw, "://") || substr(nw, 1, 1) ~ /^[-\/~]/) break
				i = z
			}
		}
		w = substr(r, 1, i - 1)
		t = w
		while (t != "" && index(fct, substr(t, length(t), 1))) t = substr(t, 1, length(t) - 1)
		out = out fh "<path>" substr(w, length(t) + 1); l = substr(r, i)
	}
	return out l
}
'
# A debug head's empty cell, one awk function the shell report's dbval and report_config_lines both read (B13
# round 43 ruling 160, C2499: the guard read every value after `| ` as empty, so `debug: config | ~/Projects/x`
# kept another build's render that printed the path, which both reports cut). dbinit takes the debug heads, the
# `debug: ` rows of CUT_HEADS_CWD and every row of CUT_HEADS_UNDER_CWD and CUT_HEADS_CONFIG; dbempty(r), for the
# text after a head, is 1 only when it opens with `| ` and another such head (the head's blank doubling as the
# separator's), as setup_report._DEBUG_RE reads it (B13 round 42 ruling 148, C2286 with C2242).
DBCELL_AWK='function dbinit(cwds, under, config,    n, k, w) {
	ndh = 0
	n = split(cwds, w, "|"); for (k = 1; k <= n; k++) if (index(w[k], "debug: ") == 1) dh[++ndh] = w[k]
	n = split(under, w, "|"); for (k = 1; k <= n; k++) if (w[k] != "") dh[++ndh] = w[k]
	n = split(config, w, "|"); for (k = 1; k <= n; k++) if (w[k] != "") dh[++ndh] = w[k]
}
function dbempty(r,    k, x) {
	if (substr(r, 1, 2) != "| ") return 0
	x = substr(r, 3)
	for (k = 1; k <= ndh; k++) if (index(x, dh[k]) == 1) return 1
	return 0
}
'
# add-source's and init's note, `added source '<id>' to <file> (<typed>, stored as <stored>):` and its inbox twin
# `added inbox source '<id>' (<typed>, stored as <stored>):`, read by its structure after every pair and the
# other-home cut (foreign_home_cut, B13 round 43 C2468) have run, as
# setup_report._ADDED_TYPED_RE reads it after red.redact (each part lazy, the `)` followed by `:`): <typed> is
# cut as _cut_path cuts it, kept up to its first part that is not "", ~, . or .., made only of placeholders, a
# fixed macOS component, a generic drive folder, a generic home dir in any case or the part after CloudStorage,
# then <path>; <stored> is left as the pairs left it. So a typed folder install.log has no argument for (a
# relative --source-local, which install.sh made absolute before add-source printed it; a lost log; an
# add-source the agent ran itself) is cut too (B13 round 32 ruling 72, C666). A note whose two forms the pairs
# left equal (a /tmp-linked home, a TMPDIR folder) is one form, cut, as setup_report shows `(<typed>)` and cuts
# it (C658's (b) with lane RA's (c)): the collapse compares the forms as the pairs left them and never prints
# one the cut has not seen. The word lists through ENVIRON
# (BSD awk takes no newline in -v; generic_folder's and generic_home_dir's words, a test keeps them equal),
# byte-wise.
# [PAIRS CONFIGURED]: redact_stream's pairs and the configured folders' CloudStorage parts (B13 round 39 C1601).
typed_note_cut() {
	TYPED_FIXED="$CUT_FIXED" TYPED_DRIVE="$CUT_DRIVE" TYPED_HOME="$CUT_HOME" TYPED_KEPT="$CUT_PROVIDER_KEPT" \
		TYPED_PAIRS="${1:-}" TYPED_CFG="${2:-}" TYPED_LISTED="${3:-}" TYPED_ALLCFG="${4:-}" CUT_SEP="$CUT_SEP" TYPED_PROVIDER="$CUT_HEADS_PROVIDER" \
		TYPED_FIRST="$CUT_HEADS_FIRST_UNKNOWN" TYPED_CWDS="$CUT_HEADS_CWD" TYPED_UNDER="$CUT_HEADS_UNDER_CWD" \
		TYPED_CWDNAME="${CUT_HEADS_CWD_NAME:-}" TYPED_CWDUSAGE="${CUT_CWD_USAGE:-}" TYPED_CONFIG="${CUT_HEADS_CONFIG:-}" \
		TYPED_CFGDEF="${CUT_CONFIG_DEFAULT:-}" TYPED_HEADS="$CUT_REFUSED_HEADS" TYPED_SLKEPT="${CUT_SOURCE_LOCAL_KEPT:-}" \
		FREE_HEAD="$CUT_FREE_HEAD" FREE_END="$CUT_FREE_END" FREE_TRAIL="$CUT_FREE_TRAIL" \
		FREE_CUT_TRAIL="${CUT_FREE_CUT_TRAIL:-}" FREE_STOP="$CUT_FREE_PART_STOP" FREE_PATH="$CUT_FREE_PATH_START" \
		FREE_APPS="$CUT_APPS" FREE_KEPT="$CUT_PROVIDER_KEPT" \
		LC_ALL=C awk "$FREECUT_AWK$DBCELL_AWK"'
	function norm(v) { v = tolower(v); gsub(ENVIRON["CUT_SEP"], "", v); return v }
	BEGIN {
		# the placeholders of configured folders: a pair whose value is a part of a configured CloudStorage path
		n = split(ENVIRON["TYPED_CFG"], w, "\n")
		for (i = 1; i <= n; i++) { m = split(w[i], cp, "/"); for (j = 1; j <= m; j++) if (cp[j] != "") cfgkey[norm(cp[j])] = 1 }
		n = split(ENVIRON["TYPED_PAIRS"], w, "\n")
		for (i = 1; i <= n; i++) { split(w[i], cp, "\t"); if (cp[2] ~ /^<(folder|library)-[0-9]+>$/ && (norm(cp[1]) in cfgkey)) cfgph[cp[2]] = 1 }
		# the placeholders only step 1\047s list gave (setup_report.Redactor.listed_only): a listed name part no
		# configured path has, in any place (B13 round 41 ruling 142, C2062)
		m = split(ENVIRON["TYPED_ALLCFG"], lw, "\n")
		for (i = 1; i <= m; i++) { k = split(lw[i], cp, "/"); for (j = 1; j <= k; j++) if (cp[j] != "") anycfg[norm(cp[j])] = 1 }
		m = split(ENVIRON["TYPED_LISTED"], lw, "\n")
		for (i = 1; i <= m; i++) if (lw[i] != "" && !(norm(lw[i]) in anycfg)) lskey[norm(lw[i])] = 1
		for (i = 1; i <= n; i++) { split(w[i], cp, "\t"); if (cp[2] ~ /^<(folder|library)-[0-9]+>$/ && !(cp[2] in cfgph) && (norm(cp[1]) in lskey)) lsph[cp[2]] = 1 }
		# the argument forms both reports read a path after, each head a row of the block (B13 round 40 ruling
		# 137): the provider rule\047s, the first-unknown one\047s (add-source), the cwd one\047s and the
		# under-cwd one\047s; the refusal heads a refused name runs to the last of (C1833); and the free-text
		# head, its word\047s end and its trailing signs (C1862)
		nhp = split(ENVIRON["TYPED_PROVIDER"], hp, "|"); nhf = split(ENVIRON["TYPED_FIRST"], hf, "|")
		nhc = split(ENVIRON["TYPED_CWDS"], hc, "|"); nhu = split(ENVIRON["TYPED_UNDER"], hu, "|")
		dbinit(ENVIRON["TYPED_CWDS"], ENVIRON["TYPED_UNDER"], ENVIRON["TYPED_CONFIG"]) # DBCELL_AWK\047s (C2499)
		# the one-shell-word heads a quote can wrap with its value (C2466): the provider, first-unknown and cwd
		# rows that open with `--` or `add-source`, each with its rule, as setup_report._WORD_HEADS takes them
		nwh = 0
		for (i = 1; i <= nhp; i++) if (hp[i] ~ /^(--|add-source)/) { wh[++nwh] = hp[i]; wr[nwh] = "provider" }
		for (i = 1; i <= nhf; i++) if (hf[i] ~ /^(--|add-source)/) { wh[++nwh] = hf[i]; wr[nwh] = "first" }
		for (i = 1; i <= nhc; i++) if (hc[i] ~ /^(--|add-source)/) { wh[++nwh] = hc[i]; wr[nwh] = "cwd" }
		# B13 round 41 ruling 142: the --cwd usage error\047s whole-name head (C2030), the words install.sh
		# itself writes after `--cwd `, kept by phrase, and `debug: config `, cut always but the default (C2063)
		nhn = split(ENVIRON["TYPED_CWDNAME"], hn, "|"); nus = split(ENVIRON["TYPED_CWDUSAGE"], us, "|")
		nhg = split(ENVIRON["TYPED_CONFIG"], hg, "|"); cfgdef = ENVIRON["TYPED_CFGDEF"]
		nh = split(ENVIRON["TYPED_HEADS"], head, "|")
		# B13 round 48 ruling 221 (C3434): install.sh\047s own --source-local phrases, the block\047s
		# CUT_SOURCE_LOCAL_KEPT rows (report_cuts.SOURCE_LOCAL_KEPT), through ENVIRON, an empty row skipped (BSD
		# awk\047s index of an empty string is 1)
		nsk = 0
		n = split(ENVIRON["TYPED_SLKEPT"], w, "|"); for (i = 1; i <= n; i++) if (w[i] != "") sk[++nsk] = w[i]
		freeinit() # the free-text pass\047s inputs, FREECUT_AWK\047s (B13 round 43 ruling 160, C2498)
		dcwd = ""
		n = split(ENVIRON["TYPED_FIXED"], w, "|"); for (i = 1; i <= n; i++) fixed[w[i]] = 1
		n = split(ENVIRON["TYPED_DRIVE"], w, "|"); for (i = 1; i <= n; i++) drive[w[i]] = 1
		n = split(ENVIRON["TYPED_HOME"], w, "|"); for (i = 1; i <= n; i++) home[w[i]] = 1
		kept = ENVIRON["TYPED_KEPT"]
		cs = "~/Library/CloudStorage/"
	}
	# each `--source-local ~/Library/CloudStorage/<provider>/...` word, bare or in quotes, after the pairs: a
	# provider folder CUT_PROVIDER_KEPT does not keep (a tenant no pair registered) is cut with the rest of
	# the word, `\ ` kept in it, its closing quote and trailing `)]}.,;:` kept after (B13 round 39 C1626); and
	# below a kept one, a folder no configured source names (a refused look-alike, a name only step 1\047s list
	# or install.log gave) is cut at the provider folder, so it reads `<Provider>-<org-N>/<path>`, never a
	# <folder-N> of its own (B13 round 39 C1601 with C1656, as setup_report.Redactor.listed_only)
	# CK set: a placeholder part must be a configured folder\047s (the provider rule); unset: any placeholder is
	# known. The part check always runs (B13 round 40 C1832: with no pairs, or after add-source, it never ran)
	function cfgonly(r, ck,    n, p, x, t, u) {
		u = "" # unquoted first, as setup_report reads the word (`My\ Drive` is the generic My Drive)
		for (x = 1; x <= length(r); x++) { t = substr(r, x, 1); if (t == "\\" && x < length(r)) t = substr(r, ++x, 1); u = u t }
		n = split(u, p, "/")
		for (x = 1; x <= n; x++) {
			if (p[x] == "" || p[x] == "." || p[x] == ".." || (p[x] in fixed) || (p[x] in drive) || (tolower(p[x]) in home)) continue
			if (p[x] !~ /^(<[a-z]+(-[0-9]+)?>)+$/) return 0
			t = p[x]
			while (ck && match(t, /<(folder|library)-[0-9]+>/)) { if (!(substr(t, RSTART, RLENGTH) in cfgph)) return 0; t = substr(t, RSTART + RLENGTH) }
		}
		return 1
	}
	# after each head the block holds, by its rule, as setup_report cuts them (B13 round 40 ruling 137): the
	# provider rule\047s `--source-local `, `--source-local=` (C1831 with C1881) and install.sh\047s `is not an
	# existing folder: `; the first-unknown rule\047s `add-source `, which keeps every placeholder and cuts at
	# its first unknown part (C1832), for a word anywhere, a bare one with no slash, backslash or quote left as
	# prose as _source_local_shown leaves it (B13 round 41 ruling 142, C2085: one outside CloudStorage printed); the cwd rule\047s `--cwd `, `--cwd=` and `debug: cwd `, the value cut as
	# _cut_path cuts it, the word --cwd kept (C1835); the under-cwd rule\047s `debug: source `, cut only under that
	# run\047s `debug: cwd ` folder; the config rule\047s `debug: config `, cut always but the default (C2063); then
	# the free-text pass (C1862; B13 round 42 C2238)
	# B13 round 43 ruling 158 (C2466; privacy): a one-word head right after a `\047` or `"` (`\047--cwd=`,
	# `"--source-local `, `\047add-source `) is a quote that wraps the whole argument, so its value runs to the
	# closing quote (a `"` not taken by a backslash) or the line\047s end, split at each later such head after a
	# blank or a tab, each piece cut by its own head\047s rule, its trailing blanks and tabs kept, before the
	# one-word heads run, as setup_report._quoted_heads_cut reads it: the one-word read ended at the first blank
	# and printed the rest of a name. Kept as written: an empty value, a blank-form `--cwd ` value install.sh\047s
	# own usage words open, and a value but a cwd one with no `/`, backslash or quote
	function whead(s, at,    k) { # the word head s holds at offset at, its index in wh, else 0
		for (k = 1; k <= nwh; k++) if (substr(s, at, length(wh[k])) == wh[k]) return k
		return 0
	}
	function hvcut(k, v,    t) {
		t = v; sub(/[ \t]+$/, "", t)
		if (t == "" || (wr[k] == "cwd" && substr(wh[k], length(wh[k])) == " " && cwdusage(t, wh[k]))) return v
		if (wr[k] != "cwd" && t !~ /[\/\\\047"]/) return v
		return cut(t, wr[k] == "provider") substr(v, length(t) + 1)
	}
	# B13 round 44 ruling 173 (C2666; privacy; amending ruling 158): any one-word head, not only one right
	# after a quote, as setup_report._quoted_value_end reads it: a head with no word character or `-` before it
	# and a `\047` or `"` anywhere earlier on the line has its value run to the nearest quote after it of a kind
	# that stands before it (a `"` not taken by a backslash), or the line\047s end, split and cut as above; a
	# value that opens with a quote of its own (`\047`, `"`, `$\047`) or a printf %q word holding an escaped
	# blank keeps the one-word read, and so does a head with no quote before it
	function qheads(l,    out, pos, h, n, k, q, e, b, x, pre, rest, sp, st, j, c, kk) {
		if (nwh == 0) return l
		out = ""; pos = 1; h = 1; n = length(l)
		while (h <= n) {
			if (!(k = whead(l, h)) || (h > 1 && substr(l, h - 1, 1) ~ /[A-Za-z0-9_-]/)) { h++; continue }
			b = h + length(wh[k])
			if (h > 1 && ((q = substr(l, h - 1, 1)) == "\047" || q == "\"")) {
				e = h # ruling 158: the quote right before the head wraps it; its close, else past the line\047s end
				while (e <= n && substr(l, e, 1) != q) e += (q == "\"" && substr(l, e, 1) == "\\") ? 2 : 1
				if (e > n) e = n + 1
			} else {
				pre = substr(l, 1, h - 1); rest = substr(l, b)
				if ((!index(pre, "\047") && !index(pre, "\"")) || rest ~ /^(\047|"|[$]\047)/ ||
					rest ~ /^([^ \t\n\r\f\013\\\047"]|\\[^ \t])*\\[ \t]/) { h = b; continue }
				# a kept phrase (one --source-local per folder) keeps the one-word read, as
				# setup_report._quoted_value_end keeps it, only where the phrase ends: the end, a blank, a
				# semicolon, a comma or a dot, so a held clause after it stays and a path after it is still cut (C3434)
				if (wh[k] == "--source-local ") {
					for (j = 1; j <= nsk; j++) {
						c = substr(rest, length(sk[j]) + 1, 1)
						if (substr(rest, 1, length(sk[j])) == sk[j] && (c == "" || c == " " || c == ";" || c == "," || c == ".")) break
					}
					if (j <= nsk) { h = b; continue }
				}
				e = n + 1
				for (j = 1; j <= 2; j++) {
					q = (j == 1) ? "\047" : "\""
					if (!index(pre, q)) continue
					x = b
					while (x <= n && substr(l, x, 1) != q) x += (q == "\"" && substr(l, x, 1) == "\\") ? 2 : 1
					if (x <= n && x < e) e = x
				}
			}
			sp = substr(l, b, e - b); st = 1
			out = out substr(l, pos, b - pos)
			for (j = 2; j <= length(sp); j++) {
				c = substr(sp, j - 1, 1)
				if ((c == " " || c == "\t") && (kk = whead(sp, j))) {
					out = out hvcut(k, substr(sp, st, j - st)) wh[kk]
					k = kk; st = j + length(wh[kk]); j = st - 1
				}
			}
			out = out hvcut(k, substr(sp, st)); pos = e; h = e
		}
		return out substr(l, pos)
	}
	function slcut(l,    k) {
		ncw = 0 # this line\047s `debug: cwd ` values; the last is the cwd the next line compares with (C2029)
		l = qheads(l)
		for (k = 1; k <= nhp; k++) l = slone(l, hp[k], "provider")
		for (k = 1; k <= nhf; k++) l = slone(l, hf[k], "first")
		for (k = 1; k <= nhn; k++) l = slone(l, hn[k], "cwd_name")
		for (k = 1; k <= nhc; k++) l = (hc[k] ~ /^debug: / ? dbcwd(l, hc[k]) : slone(l, hc[k], "cwd"))
		for (k = 1; k <= nhu; k++) l = dbunder(l, hu[k])
		for (k = 1; k <= nhg; k++) l = dbconfig(l, hg[k])
		if (ncw) dcwd = lcw[ncw]
		return freecut(l)
	}
	# where a refused name ends: the offset of the last ": <head>" of the block\047s CUT_REFUSED_HEADS, 0 for
	# none, as setup_report._SOURCE_LOCAL_REFUSED_RE and report_words_cut read it (B13 round 40 C1833)
	function lasthead(r,    k, o, x, p, best) {
		best = 0
		for (k = 1; k <= nh; k++) {
			p = r; o = 0
			while ((x = index(p, ": " head[k])) > 0) { o += x; if (o > best) best = o; p = substr(p, x + 1) }
		}
		return best
	}
	function unq(r,    x, t, u) { # a bare word unquoted: `\ ` is a blank
		u = ""
		for (x = 1; x <= length(r); x++) { t = substr(r, x, 1); if (t == "\\" && x < length(r)) t = substr(r, ++x, 1); u = u t }
		return u
	}
	# each `debug: cwd `\047s value on the line, to its next ` | ` or the line\047s end, cut as _cut_path cuts it;
	# each value as the line holds it is a folder the under-cwd heads compare with (C1835). Every occurrence,
	# as slone loops, never the first alone (B13 round 41 ruling 142, C2029)
	# a debug head\047s value: to the next ` | ` or the line\047s end, empty only before `| ` and another debug head
	# (the head\047s blank doubling as the separator\047s) or in the double-space form, as setup_report._DEBUG_RE reads
	# it: an empty cell took the next cell as its value (B13 round 42 ruling 148, C2286 with C2242; makes worse True
	# for allowing every empty value); the empty cell is DBCELL_AWK\047s dbempty, report_config_lines\047 too (B13
	# round 43 ruling 160, C2499)
	function dbval(r,    e) {
		if (dbempty(r)) return ""
		e = index(r, " | ")
		return e ? substr(r, 1, e - 1) : r
	}
	function dbcwd(l, hd,    out, a, r, e, v) {
		if (hd == "") return l
		out = ""
		while ((a = index(l, hd)) > 0) {
			out = out substr(l, 1, a + length(hd) - 1); r = substr(l, a + length(hd))
			v = dbval(r)
			if (v != "") { lcw[++ncw] = v; out = out cut(v) }
			l = substr(r, length(v) + 1)
		}
		return out l
	}
	# whether PATH is the folder CWD or lies under it
	function under(v, c) { return c != "" && (v == c || index(v, (c ~ /\/$/ ? c : c "/")) == 1) }
	# each `debug: source <kind> <path>` on the line (B13 round 42 C2238: dbconfig takes `debug: config `): the path, to its next ` | ` or
	# the line\047s end, cut only when it is the cwd an earlier line left or one on this line, or lies under it
	# (C1835); a path under neither is copied through and the loop goes on (C2029)
	function dbunder(l, hd,    out, a, r, e, v, kd, b, k, ok) {
		if (hd == "") return l
		out = ""
		while ((a = index(l, hd)) > 0) {
			out = out substr(l, 1, a + length(hd) - 1); r = substr(l, a + length(hd))
			v = dbval(r)
			l = substr(r, length(v) + 1)
			kd = ""
			if (hd == "debug: source ") { if ((b = index(v, " ")) == 0) { out = out v; continue }; kd = substr(v, 1, b); v = substr(v, b + 1) }
			ok = under(v, dcwd)
			for (k = 1; !ok && k <= ncw; k++) ok = under(v, lcw[k])
			out = out kd (ok ? cut(v) : v)
		}
		return out l
	}
	# each `debug: config <path>` on the line: the path, to its next ` | ` or the line\047s end, cut always, as
	# _cut_path cuts it, but the default config path (B13 round 41 ruling 142, C2063 with C2083)
	function dbconfig(l, hd,    out, a, r, e, v) {
		if (hd == "") return l
		out = ""
		while ((a = index(l, hd)) > 0) {
			out = out substr(l, 1, a + length(hd) - 1); r = substr(l, a + length(hd))
			v = dbval(r)
			l = substr(r, length(v) + 1)
			out = out ((v == "" || v == cfgdef) ? v : cut(v))
		}
		return out l
	}
	# whether the text after `--cwd ` opens with words install.sh itself writes there (its usage errors, the
	# whole-name head\047s rest): kept by phrase, never by one word, so `--cwd needs` alone is still a folder (C2030)
	function cwdusage(r, hd,    k) {
		for (k = 1; k <= nus; k++) if (us[k] != "" && index(r, us[k]) == 1) return 1
		for (k = 1; k <= nhn; k++) if (hn[k] != "" && index(hn[k], hd) == 1 && index(r, substr(hn[k], length(hd) + 1)) == 1) return 1
		return 0
	}
	# where a bare not-a-folder name ends: the last ` (see --help)` before the line\047s end, `;,.:`, ` | ` or
	# ` · `, else the line\047s end, as setup_report._NOT_A_FOLDER_RE and the recut\047s name_end read it
	function nfend(r,    t, o, x, p, z, e) {
		t = " (see --help)"; o = 0; p = r; e = 0
		while ((x = index(p, t)) > 0) {
			o += x; z = substr(r, o + length(t))
			if (z == "" || index(";,.:", substr(z, 1, 1)) || substr(z, 1, 3) == " | " || substr(z, 1, 4) == " \302\267 ") e = o
			p = substr(p, x + 1)
		}
		return e ? e : length(r) + 1
	}
	function slone(l, hd, rule,    out, a, q, w, i, c, e, j, x, lh, u, t, ncs, wq) {
		# an empty head ends here: awk\047s index(l, "") is 1 and consumes nothing, so the loop never ended (a
		# reader that lacks the block; B13 round 40, the joint land\047s hung gate)
		if (hd == "") return l
		out = ""
		while ((a = index(l, hd)) > 0) {
			out = out substr(l, 1, a + length(hd) - 1); l = substr(l, a + length(hd))
			q = substr(l, 1, 1); q = (q == "\"" || q == "\047") ? q : ""
			# a word outside ~/Library/CloudStorage/ takes the cut every other head\047s word takes, wherever it lives
			# (B13 round 41 ruling 142, C2062 with C2031 and C2085): skipped, it printed in clear
			ncs = (rule != "cwd" && rule != "cwd_name" && substr(l, length(q) + 1, length(cs)) != cs)
			if (rule == "cwd" && q == "" && substr(hd, length(hd)) == " " && cwdusage(l, hd)) continue
			i = length(q) + 1; w = ""; lh = 0; wq = 0
			if (q == "" && (hd == "is not an existing folder: " || rule == "cwd_name")) { # a name with blanks, taken whole
				i = nfend(l); w = substr(l, 1, i - 1)
			} else if (q != "" && (hd == "is not an existing folder: " || rule == "cwd_name") && nfend(l) <= length(l)) {
				# a quoted name that runs to install.sh\047s own ` (see --help)` end is that line\047s, taken whole, its
				# opening quote and any closing one kept outside the cut; only a name with no such end, prose that ran
				# to its line\047s end, ends at its matching quote (B13 round 42 ruling 148, C2234; makes worse True for
				# ending every quoted name there, as setup_report._quoted_cut reads it)
				i = nfend(l); w = substr(l, 2, i - 2); wq = 1
			} else if (q == "" && hd == "--source-local " && (x = lasthead(l)) > 1) { # a refused name, to its last head
				i = x; w = substr(l, 1, i - 1); lh = 1
			} else while (i <= length(l)) { # a bare word ends at a blank or a quote, a quoted one at its own
				c = substr(l, i, 1)
				if (q != "" ? c == q : (c == " " || c == "\t" || c == "\"" || c == "\047")) break
				if (q != "\047" && c == "\\") { w = w substr(l, i, 2); i += 2; continue }
				w = w c; i++
			}
			e = length(w)
			if (wq && e > 0 && substr(w, e, 1) == q) e--
			# a bare word with no slash, backslash or quote is prose, as setup_report._source_local_shown leaves it
			# (`--source-local is not an existing folder: ...` keeps its head, `add-source again` its word); a
			# not-a-folder or refused name is always a name
			if (ncs && q == "" && hd != "is not an existing folder: " && !lh && w !~ /[\/\\\047"]/) continue
			if (q == "" && hd != "is not an existing folder: " && rule != "cwd_name" && !lh) while (e > 0 && index(")]}.,;:`", substr(w, e, 1))) e--
			if (rule != "provider" || ncs) { # first-unknown, cwd and a provider word outside CloudStorage: cut as _cut_path cuts it
				# the shell word unquoted; a not-a-folder or refused name as written, as _not_a_folder_shown takes it;
				# the provider rule\047s word reads a placeholder only step 1\047s list gave as unknown (listed_only)
				u = (hd == "is not an existing folder: " || rule == "cwd_name" || lh) ? substr(w, 1, e) : unq(substr(w, 1, e)); t = cut(u, rule == "provider")
				if (u == "" || t == u) { out = out q; l = substr(l, length(q) + 1); continue }
				out = out q t substr(w, e + 1); l = substr(l, i); continue
			}
			j = index(substr(w, length(cs) + 1), "/")
			c = j ? substr(w, length(cs) + 1, j - 1) : substr(w, length(cs) + 1, e - length(cs))
			if (c == "" || (c ~ kept && (!j || cfgonly(substr(w, length(cs) + j + 1, e - length(cs) - j), 1)))) {
				out = out q; l = substr(l, length(q) + 1); continue
			}
			out = out q cs (c ~ kept ? c "/" : "") "<path>" substr(w, e + 1); l = substr(l, i)
		}
		return out l
	}
	# LO set (the provider rule): a part holding a placeholder only step 1\047s list gave is unknown, and below a
	# kept provider folder the rest must be a configured folder\047s, as _cut_path(text, listed_only,
	# configured=...) reads it; unset, every placeholder is known (B13 round 41 ruling 142, C2062)
	function cut(t, lo,    n, p, i, j, out, r, x) {
		n = split(t, p, "/")
		for (i = 1; i <= n; i++) {
			if (lo && i > 1 && p[i - 1] == "CloudStorage" && p[i] ~ kept) {
				r = ""; for (j = i + 1; j <= n; j++) r = r (j > i + 1 ? "/" : "") p[j]
				if (r != "" && !cfgonly(r, 1)) { out = ""; for (j = 1; j <= i; j++) out = out p[j] "/"; return out "<path>" }
			}
			if (p[i] == "" || p[i] == "~" || p[i] == "." || p[i] == "..") continue
			if (p[i] ~ /^(<[a-z]+(-[0-9]+)?>)+$/) {
				r = p[i]; x = 1
				while (lo && x && match(r, /<(folder|library)-[0-9]+>/)) { if (substr(r, RSTART, RLENGTH) in lsph) x = 0; r = substr(r, RSTART + RLENGTH) }
				if (x) continue
			} else if ((p[i] in fixed) || (p[i] in drive) || (tolower(p[i]) in home) || (i > 1 && p[i - 1] == "CloudStorage" && p[i] ~ kept)) continue
			out = ""
			for (j = 1; j < i; j++) out = out p[j] "/"
			return out "<path>"
		}
		return t
	}
	{
		s = $0; done = ""
		while ((a = index(s, "added ")) > 0) {
			before = a > 1 ? substr(s, a - 1, 1) : ""
			rest = substr(s, a)
			ts = 0
			# a byte outside ASCII before it is a boundary: the Python regex matches after a curly quote, a
			# no-break space or a dash, and a byte-wise awk cannot tell those from a letter, so it cuts after
			# both (the safe side: only a word that runs into it is cut where Python leaves it; C666 review)
			if (before !~ /[A-Za-z0-9_]/) {
				if (substr(rest, 1, 14) == "added source \047") {
					q = index(substr(rest, 15), "\047") # the id runs to its closing quote
					if (q && substr(rest, 15 + q, 4) == " to ") {
						b = 15 + q + 4 # the file: at least one character, then " ("
						k = index(substr(rest, b + 1), " (")
						if (k) ts = b + k + 2
					}
				} else if (substr(rest, 1, 20) == "added inbox source \047") {
					q = index(substr(rest, 21), "\047")
					if (q && substr(rest, 21 + q, 2) == " (") ts = 21 + q + 2
				}
			}
			if (ts) { # <typed>: at least one character, then ", stored as "; <stored>: one or more, then "):"
				t = index(substr(rest, ts + 1), ", stored as ")
				if (t) {
					ss = ts + t + 12
					e = index(substr(rest, ss + 1), "):")
					if (e) {
						typed = substr(rest, ts, t)
						stored = substr(rest, ss, e)
						# agentsync\047s own inbox is shown uncut after `added inbox source` (B13 round 36 C1123)
						own = (substr(rest, 1, 20) == "added inbox source \047" && typed == "~/agent-context/inbox")
						done = done substr(s, 1, a - 1) substr(rest, 1, ts - 1) (own ? typed : cut(typed)) (typed == stored ? "" : ", stored as " stored)
						s = substr(rest, ss + e)
						continue
					}
				}
			}
			done = done substr(s, 1, a)
			s = substr(s, a + 1)
		}
		print slcut(done s)
	}'
}
launchd_field() { # TEXT KEY: the value of a top-level "KEY = value" line of `launchctl print`
	printf '%s\n' "$1" | sed -n "s/^	$2 = //p" | head -1
}
launchd_print() { with_timeout 10 "$LAUNCHCTL" print "gui/$(id -u)/${1:-$POLL_LABEL}" 2>/dev/null; } # [LABEL]
# `launchctl print` reads the uid's domain, not this HOME's: the job it shows is another install's when the
# plist it was loaded from is outside this home folder, or its program or an argument is in another user's or
# a temporary folder (setup_report._background's rule, _under_home and _foreign_paths; B13 round 3 R6, R16).
# A job loaded from this home's plist path whose file is gone stays this setup's.
launchd_foreign() { # PRINT-TEXT: exit 0 when the loaded job is another install's
	local hp
	hp="$(cd "$HOME" 2>/dev/null && pwd -P || true)"
	printf '%s\n' "$1" | LC_ALL=C awk -v h="$HOME" -v hp="${hp:-$HOME}" '
		function mine(v) { return v == h || v == hp || index(v, h "/") == 1 || index(v, hp "/") == 1 }
		function homelike(v) { return v ~ /^\/(Users|private\/var\/folders|var\/folders|private\/tmp|tmp|Volumes)\// }
		/^\targuments = \{$/ { inside = 1; next }
		inside && /^\t\}$/ { inside = 0; next }
		inside { sub(/^[\t ]+/, ""); if (homelike($0) && !mine($0)) bad = 1; next }
		/^\tpath = / { v = substr($0, 9); if (v != "" && !mine(v)) bad = 1 }
		/^\tprogram = / { v = substr($0, 12); if (homelike(v) && !mine(v)) bad = 1 }
		END { exit !bad }'
}
leading_int() { # "79: ..." -> 79; "(never exited)" -> empty
	case "$1" in
	[0-9]*) printf '%s' "${1%%[!0-9]*}" ;;
	esac
}
# The last install run in install.log, as setup_report._install_line reads it: by run id, skipping a
# --list-folders run. Prints "<start time> <rc>", the rc empty when the run has no end line; nothing when there
# is no such run.
last_install_run() {
	setup_log_read || return 0
	LC_ALL=C awk '
		$2 !~ /^run=/ { next }
		{ id = substr($2, 5) }
		!(id in at) { order[++n] = id; at[id] = $1 }
		index($0 " ", " step=list-folders ") { lists[id] = 1 }
		$3 == "end" && match($0, / rc=[0-9]+/) { rc[id] = substr($0, RSTART + 4, RLENGTH - 4) }
		END {
			for (i = n; i > 0; i--) if (!(order[i] in lists)) { print at[order[i]] " " rc[order[i]]; exit }
		}' "$SETUP_LOG" 2>/dev/null || true
}
# Whether the install run just before this one, in install.log by run id as last_install_run reads it (this run
# and a --list-folders run skipped), ended on a first sync a signal stopped alone: its step=first-sync line has an
# rc of 129 to 192 that rc_signal_words names, and its end line says `end rc=1`, the signal branch's exit (a signal
# to the whole run writes the same step line through on_exit, but ends `end rc=<signal>`, and keeps its one
# re-run). When the friction log's latest attempt has a begin time, that run started at or after it; never more
# than that one run, so a stop from an older attempt never counts (B13 round 32 ruling 66: C615).
prior_signal_first_sync() {
	local rc
	setup_log_read || return 1
	rc="$(RUN_SELF="$RUN_ID" ATTEMPT_BEGIN="$(utc_stamp "$(friction_attempt_begin)")" LC_ALL=C awk '
		BEGIN { me = ENVIRON["RUN_SELF"]; lo = ENVIRON["ATTEMPT_BEGIN"] }
		$2 !~ /^run=/ { next }
		{ id = substr($2, 5) }
		id == me { next }
		!(id in at) { order[++n] = id; at[id] = $1 }
		index($0 " ", " step=list-folders ") { lists[id] = 1 }
		# a first sync stopped at its own limit (note=timeout) is no signal from outside: it keeps the next run\047s one
		# re-run (B13 round 38 C1434, lane RA\047s report words `stopped at its limit after <n>s, rc 143`)
		index($0, " step=first-sync ") && $0 !~ / note=timeout( |$)/ && match($0, / rc=[0-9]+/) { fs[id] = substr($0, RSTART + 4, RLENGTH - 4) }
		$3 == "end" && match($0, / rc=[0-9]+/) { rc[id] = substr($0, RSTART + 4, RLENGTH - 4) }
		END {
			for (i = n; i > 0; i--) if (!(order[i] in lists)) {
				id = order[i]
				if ((lo == "" || at[id] >= lo) && rc[id] == "1" && (id in fs)) print fs[id]
				exit
			}
		}' "$SETUP_LOG" 2>/dev/null || true)"
	if [ -z "$rc" ] || [ "$rc" -lt 129 ] || [ "$rc" -gt 192 ]; then return 1; fi
	case "$(rc_signal_words "$rc")" in "stopped by "*) return 0 ;; esac
	return 1
}
# The label of that run when another run of install.log started in its second, as strip_run_pids numbers
# them (first-appearance order over the whole log, the first keeping the bare stamp); nothing when none did.
# Its start time alone names two runs then (B13 round 13 O22), as setup_report._run_named says.
install_run_label() {
	setup_log_read || return 0
	LC_ALL=C awk '
		$2 !~ /^run=/ { next }
		{ id = substr($2, 5) }
		!(id in label) { st = substr(id, 1, 16); k = ++seen[st]; label[id] = k == 1 ? st : st "." k; stamp[id] = st; order[++n] = id }
		index($0 " ", " step=list-folders ") { lists[id] = 1 }
		END {
			for (i = n; i > 0; i--) if (!(order[i] in lists)) { if (seen[stamp[order[i]]] > 1) print label[order[i]]; exit }
		}' "$SETUP_LOG" 2>/dev/null || true
}
# When the friction log's latest attempt began, as parse_friction draws it (Attempt.begin): its Attempt: time,
# else its first timed line's; an attempt opens at an Attempt: line, at a step 1 error track() reads as another
# session's, and at a step 1 error dated more than NEW_SESSION_GAP after an end line. Nothing when there is no
# friction log or no time.
friction_attempt_begin() {
	local w
	w="$(friction_attempt_bounds)"
	w="${w%% *}"
	[ "$w" = - ] || printf '%s\n' "$w"
}
# "<begin> <end> <last>" of the friction log's latest attempt, "-" for one it has not: its begin (above), the
# time of its latest end line (setup_report._attempt_end) and of its latest timed line, the unbroken run of step
# 1 lines an opening line takes from the attempt before counted in it (B13 round 24 B95); then "f" when that end
# line's stamp had a fraction of a second, read at its whole second (B13 round 26 E77), else "-". Nothing when
# there is no friction log.
friction_attempt_bounds() {
	local f
	f="$(friction_read_path)"
	[ -f "$f" ] || return 0
	LC_ALL=C awk -v gap="$NEW_SESSION_GAP" -v s1="$STEP1_ERROR_RE" "$FRICTION_AWK"'
		BEGIN { stamp = "^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z" }
		function mx(a, c) { return a > c ? a : c }
		# a new attempt: its last line so far is the latest of the step 1 run it takes, else none
		function open() { hi = (late != "" && ended != "") ? lhi : ""; ended = ""; late = ""; fin = "" }
		{ q = track($0) }
		NH { NH = 0; b = ""; ended = ""; late = ""; fin = ""; hi = ""; next }
		/^Attempt:/ { b = substr($0, 10, 20); if (b !~ (stamp "$")) b = ""; open(); next }
		q { b = (late != "" && ended != "") ? late : substr($0, 1, 20); open(); hi = mx(hi, substr($0, 1, 20)); next }
		ended != "" && $0 ~ s1 && secs($0) - secs(ended) > gap { b = late != "" ? late : substr($0, 1, 20); open(); hi = mx(hi, substr($0, 1, 20)); restate($0); next }
		$0 !~ (stamp " [|]") { next }
		b == "" { b = substr($0, 1, 20) }
		{ hi = mx(hi, substr($0, 1, 20)) }
		# the unbroken run of step 1 lines at or after the end line, whatever the gap, which an opening step 1
		# error takes with it (parse_friction, B13 round 10 L26; round 12 N23: the finished session runs
		# nothing after its report, so a line 71 s after its end line is the next one)
		ended != "" {
			if ($0 ~ (stamp " [|] step 1 [|]") && secs($0) >= secs(ended)) {
				if (late == "") { late = substr($0, 1, 20); lhi = late } else lhi = mx(lhi, substr($0, 1, 20))
			} else late = ""
		}
		/\| end \| finished[[:space:]]*$/ {
			ended = substr($0, 1, 20); late = ""
			if (ended > fin) { fin = ended; ff = FRAC } else if (ended == fin) ff = ff || FRAC
		}
		END { print (b != "" ? b : "-") " " (fin != "" ? fin : "-") " " (hi != "" ? hi : "-") " " (ff ? "f" : "-") }' "$f" 2>/dev/null || true
}
# The one outcome the shell report computes (B13 round 7 H24): "<N><TAB><agent as written>" when every timed
# line of the friction log's latest attempt (friction_attempt_begin's) but its end line is a step 1 line, the
# attempt has no header, and its first step 1 error that states "prompt vN, <agent>:" (at any place: a stopping
# session may log a deviation first, B13 round 10 L26) is not the line --log-start writes for a copy it
# stopped. Nothing otherwise. With no install run and an error among events that are all
# step 1's, the agentsync report calls that attempt "failed at step 1" whichever error it picks
# (compute_outcome), and takes the version and the agent from the same line, its first stated step 1 error;
# a line of another step leaves it to that report, so the two cannot drift. A second step 1 error, or a step 1 prompt or question line, after the stated one no
# longer leaves the outcome uncomputed (B13 round 9 K14: it was the attempt's only line).
# A copy --log-start stopped has a header and a stop line that states nothing, so it was never computed, though
# the agentsync report computes "failed at step 1" for it: when the attempt's first step 1 error is that stop
# line and every timed line is step 1's, the version and the agent come from the attempt's first Prompt: and
# Agent: header lines, and a third field says so and carries what the stop line states (B13 round 11 M14,
# round 12 N44): "header:<V>:<old|new>:<fork|remote>", where V is the installer's prompt version, then which of
# its two reasons stopped the copy, then the cause its fix names; any part may be empty (B13 round 13 O46).
# Prints "<N><TAB><agent><TAB><third field>", with an empty third field for a stated step 1 error.
friction_step1_stated() {
	local f
	f="$(friction_read_path)"
	[ -f "$f" ] || return 0
	LC_ALL=C awk -v mark="| step 1 | error | $PROMPT_STOPPED " -v gap="$NEW_SESSION_GAP" -v s1="$STEP1_ERROR_RE" "$FRICTION_AWK"'
		BEGIN { stamp = "^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z" }
		function fresh() { first = ""; other = 0; ended = ""; hp = ""; ha = ""; e1 = "" }
		function value(line) { # as parse_friction: the text after the colon, less stars and blanks around it
			sub(/^[^:]*:/, "", line); gsub(/^[ \t*]+|[ \t*]+$/, "", line); return line
		}
		{ q = track($0) }
		NH { NH = 0; fresh() }
		/^Attempt:/ { fresh(); next }
		/^[-* ]*Prompt:/ { if (hp == "") hp = value($0); next }
		/^[-* ]*Agent:/ { if (ha == "") ha = value($0); next }
		q { fresh() }
		ended != "" && $0 ~ s1 && secs($0) - secs(ended) > gap { fresh(); restate($0) }
		$0 !~ (stamp " [|]") { next }
		/\| end \| finished[[:space:]]*$/ { ended = substr($0, 1, 20); next }
		e1 == "" && $0 ~ s1 { e1 = $0 }
		first == "" && $0 ~ s1 && stated($0) { first = $0 }
		$0 !~ (stamp " [|] step 1 [|]") { other = 1 }
		END {
			if (!HD && !other && first != "" && !index(first, mark) && stated(first)) printf "%s\t%s\t\n", SV, SR
			else if (HD && !other && index(e1, mark) && hp != "") {
				# and what the stop line says, as setup_report._prompt_copy_note reads it (B13 round 12 N44): the
				# version of the installer that stopped it, which of its two reasons, and the cause its fix names
				sub(/^[vV]/, "", hp); v = ""; why = ""; fix = e1
				if (match(e1, /this installer is for setup prompt v[0-9]+/)) v = substr(e1, RSTART + 36, RLENGTH - 36) + 0
				r = index(e1, ": the pasted copy is not the current one") ? "old" : index(e1, ": this checkout is older than the prompt") ? "new" : ""
				while ((i = index(fix, " | ")) > 0) fix = substr(fix, i + 3)
				if (index(fix, "so a copy newer than it came from another branch or a fork")) why = "fork"
				else if (index(fix, "point this Mac\047s checkout at main of") == 1) why = "remote"
				printf "%s\t%s\theader:%s:%s:%s\n", hp, ha, v, r, why
			}
		}' "$f" 2>/dev/null || true
}
# The step of the friction log's latest attempt's error that compute_outcome's no-install-run branch scores: the
# last error line with no later `end` line of the same step before the attempt's first `end | finished` line
# (setup_report._unresolved_error), else its last error line; nothing when it has none. The attempt boundaries are
# friction_step1_stated's (B13 round 45 ruling 193, C2824).
friction_error_step() {
	local f
	f="$(friction_read_path)"
	[ -f "$f" ] || return 0
	LC_ALL=C awk -v gap="$NEW_SESSION_GAP" -v s1="$STEP1_ERROR_RE" "$FRICTION_AWK"'
		BEGIN { stamp = "^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z" }
		function fresh() { n = 0; cut = 0; ended = "" }
		{ q = track($0) }
		NH { NH = 0; fresh() }
		/^Attempt:/ { fresh(); next }
		q { fresh() }
		ended != "" && $0 ~ s1 && secs($0) - secs(ended) > gap { fresh(); restate($0) }
		$0 !~ (stamp " [|]") { next }
		/\| end \| finished[[:space:]]*$/ { if (ended == "") cut = n; ended = substr($0, 1, 20); next }
		$0 ~ (stamp " [|] step [0-9]+ [|] [a-z]+ ") {
			k = $0; sub(stamp " [|] step ", "", k); st[++n] = k + 0
			sub(/^[0-9]+ [|] /, "", k); sub(/ .*/, "", k); kd[n] = k
		}
		END {
			m = ended != "" ? cut : n
			for (i = m; i > 0; i--) {
				if (kd[i] != "error") continue
				for (j = i + 1; j <= m; j++) if (kd[j] == "end" && st[j] == st[i]) break
				if (j > m) { print st[i]; exit }
			}
			for (i = n; i > 0; i--) if (kd[i] == "error") { print st[i]; exit }
		}' "$f" 2>/dev/null || true
}
# Whether the friction log's latest attempt holds a timed "<UTC> | step N | ..." line, with parse_friction's
# attempt boundaries: the unbroken run of step 1 lines after an end line goes to the next Attempt: header (B13
# round 13 O24), which friction_step1_stated does not carry. Its Attempt:, Prompt: and Agent: lines and its
# "| end | finished" line are no step line (B13 round 11 M15).
friction_latest_has_step() {
	local f
	f="$(friction_read_path)"
	[ -f "$f" ] || return 1
	LC_ALL=C awk -v gap="$NEW_SESSION_GAP" -v s1="$STEP1_ERROR_RE" "$FRICTION_AWK"'
		BEGIN { step = "^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z [|] step [0-9]+ [|]" }
		function fresh() { has = 0; ended = ""; late = 0 }
		{ q = track($0) }
		NH { NH = 0; fresh() }
		# the trailing step 1 lines of the finished attempt, at or after its end line, go to the next Attempt: header,
		# as parse_friction moves them (B13 round 13 O24); the attempt still begins at its Attempt: time
		/^Attempt:/ { carried = ended != "" && late; fresh(); has = carried; next }
		q { fresh() }
		ended != "" && $0 ~ s1 && secs($0) - secs(ended) > gap { fresh(); restate($0) }
		/\| end \| finished[[:space:]]*$/ { ended = substr($0, 1, 20); late = 0; next }
		# the run is unbroken when the last timed line since the end line is such a step 1 line
		ended != "" && $0 ~ step { late = $0 ~ /^[^|]*[|] step 1 [|]/ && secs($0) >= secs(ended) }
		$0 ~ step { has = 1 }
		END { exit !has }' "$f" 2>/dev/null
}
# The Prompt and Agent values of the friction log's latest attempt, as Attempt.said gives them: the attempt's
# first Prompt: and Agent: header lines, else what the step 1 error line that opened a header-less attempt
# states (the log's first line, a line track() reads as another session's, or one dated more than
# NEW_SESSION_GAP after an end line), with the attempt boundaries every other reader here takes. Reads the
# friction text on stdin (the redacted one of the report, for the link: B13 round 10 L2) and prints
# "<prompt><TAB><agent>", either possibly empty; nothing when the text holds no attempt.
friction_latest_said() {
	LC_ALL=C awk -v gap="$NEW_SESSION_GAP" -v s1="$STEP1_ERROR_RE" "$FRICTION_AWK"'
		BEGIN { stamp = "^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z [|]" }
		function fresh() { hp = ""; ha = ""; sp = ""; sa = ""; ended = "" }
		function from(line) { fresh(); if (line ~ s1 && stated(line)) { sp = "v" SV; sa = SR } }
		function value(line) { # as parse_friction: the text after the colon, less stars and blanks around it
			sub(/^[^:]*:/, "", line); gsub(/^[ \t*]+|[ \t*]+$/, "", line); return line
		}
		{ first = !SEEN; q = track($0) }
		NH { NH = 0; fresh() }
		/^Attempt:/ { fresh(); next }
		q { from($0); next }
		ended != "" && $0 ~ s1 && secs($0) - secs(ended) > gap { from($0); restate($0); next }
		first && $0 ~ stamp { from($0); next }
		# an attempt with no header and no words takes them from its first step 1 error that states them, wherever
		# it sits, as parse_friction (B13 round 10 L26)
		!HD && sp == "" && $0 ~ s1 && stated($0) { sp = "v" SV; sa = SR; next }
		/^[-* ]*Prompt:/ { if (hp == "") hp = value($0); next }
		/^[-* ]*Agent:/ { if (ha == "") ha = value($0); next }
		/\| end \| finished[[:space:]]*$/ { ended = substr($0, 1, 20) }
		END { if (SEEN) printf "%s\t%s\n", (hp != "" ? hp : sp), (ha != "" ? ha : sa) }'
}
# Whether the friction log's latest attempt has no install run of its own, by the test fallback_install_line
# makes: a --report-only run, and no install log, no install run in it, or a last one that started before the
# attempt began.
attempt_ran_no_install() {
	local last at begin
	[ "$REPORT_ONLY" -eq 1 ] || return 1
	setup_log_read || return 0
	last="$(last_install_run)"
	[ -n "$last" ] || return 0
	at="${last%% *}"
	begin="$(utc_stamp "$(friction_attempt_begin)")"
	[ -n "$begin" ] && [ -n "$(utc_stamp "$at")" ] && [[ "$at" < "$begin" ]]
}
# The step-3 sync stops agentsync logged in sync-stops.log beside install.log (cli.SYNC_STOPS_LOG, B13 round 23
# A9) inside the friction log's latest attempt, windowed as setup_report._step3_stops windows them (B13 round 24
# B95): at or after the attempt's begin, and before its end line, else before its last timed line or the friction
# log's last write, whichever is later, plus 1 s. Never open-ended: a sync run by hand days after the setup must
# not change it. None when the attempt has no begin time or its Prompt: names a version before v7, whose steps
# differ (retried_runs' guards). Only the file's last 200 lines, as _read_sync_stops reads them. One
# "<rc> <file> <owner> <kind> <F>" line each, in the file's order; a line with no
# kind= (a build before round 24) is a refused one. This shell cannot read the manifest, so it pairs none with a
# later sync that ended 0. <F> is the friction log's line number of the agent's step 3 error line the stop
# claims, "-" for none, as setup_report._stop_pairs pairs them since round 25 ruling 11 (D1, D7, D18, D24, D28,
# D35, D57, D58, D69, D75; lane RB's shell half): every stop, fixed or not, in time order, claims the first
# unclaimed step 3 error of the attempt (before its closing end line) at or after it, in the same second
# included, and before the stop after next, whose what and fix columns _claims accepts: never a "skipped: lock
# held" line; an agent's stop a line naming chmod, past the person's chmods ("chmod -N", "chmod u+rwx", "the
# person runs chmod 700 <p>"), and when it names modes, one its file takes (700 the state folder, 600 or 700 a
# governance file, 600 any other); a person's stop any other line, whatever its chmod words (round 26 ruling 11
# refined again: E66, E77). A stamp is read in every form setup_report reads, at its whole second in UTC
# (FRICTION_AWK: a fraction since round 26 E77, an offset, no zone, a blank for the T and no seconds since round
# 27 P145).
# A stop stamped in the end line's own whole second (an end line with no fraction; with one, E77 counts it
# inside) is decided after that pairing, as lane RA's rule for setup_report decides it (B13 round 30 C301): in
# time order each claims the first still-unclaimed step 3 error of the same second before the closing end line
# that claims() accepts; one that claims an error is the attempt's, its row printed after the others, and one
# that claims none is late. With "claimed", the sync-stops.log line (of the last 200) of each such stop that
# claimed one, which the late mode leaves out.
# With "late", the stops logged at or after the attempt's end line, up to its own last timed line or the end line
# itself, whichever is later, plus 1 s, each paired with the step 3 errors logged after that end line, as
# setup_report._late_stops gives them (round 25 D5; round 26 E76; round 30 C301: no later timed line needed):
# display only, never the outcome's count, and nothing when the attempt has no end line. Never the friction log's
# last write.
fallback_sync_stops() { # [late|claimed]
	local f s w v mt late="${1:-}" skip=" " snap
	f="$(friction_read_path)"
	s="${SETUP_LOG%/*}/sync-stops.log"
	# beside a setup log it reads only (B13 round 49 ruling 240, C3603)
	setup_log_read && [ -f "$f" ] && [ -f "$s" ] || return 0
	w="$(friction_attempt_bounds)"
	case "$w" in [0-9]*) ;; *) return 0 ;; esac
	# Attempt.version: the first "v?N" of up to three digits that stands as a word in its Prompt: value
	v="$(friction_latest_said <"$f" | LC_ALL=C cut -f 1 | LC_ALL=C awk '{
		s = " " $0 " "
		if (match(s, /[^A-Za-z0-9_]v?[0-9][0-9]?[0-9]?[^A-Za-z0-9_]/)) {
			n = substr(s, RSTART + 1, RLENGTH - 2); sub(/^v/, "", n); print n + 0; exit
		}
	}' 2>/dev/null || true)"
	[ -z "$v" ] || [ "$v" -ge 7 ] || return 0
	# the last write rounded up to its next whole second: a stop stamped at or before it is before Python's
	# fractional mtime + 1 s
	mt="$(/usr/bin/stat -f %Fm "$f" 2>/dev/null | LC_ALL=C awk '/^[0-9]+(\.[0-9]*)?$/ { s = int($1); if ($1 + 0 > s) s++; print s }' || true)"
	[ -z "$mt" ] || mt="$(utc_stamp "$(date -u -r "$mt" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)")"
	# One read of the log's last 200 lines, which the late pass hands to its claimed pass through the environment
	# (FSS_SNAP, never awk -v, which BSD awk refuses a newline in): the claimed stops' line numbers then count in
	# the window the late pass reads. A sync appending between two reads of a log of 200 lines or more shifted
	# every number by one, so a claimed stop printed in both blocks and its neighbour was dropped (B13 round 31
	# C536; setup_report keys the same dedupe on the stop itself). The trailing x keeps the last newline.
	if [ -n "${FSS_SNAP+x}" ]; then
		snap="$FSS_SNAP"
	else
		snap="$(tail -n 200 "$s" 2>/dev/null; printf x)"
		snap="${snap%x}"
	fi
	[ "$late" != late ] || mt="" skip=" $(FSS_SNAP="$snap" fallback_sync_stops claimed | LC_ALL=C tr '\n' ' ')"
	LC_ALL=C awk -v w="$w" -v mt="$mt" -v fr="$f" -v late="$late" -v skip="$skip" "$FRICTION_AWK"'
		BEGIN {
			split(w, a, " "); lo = a[1]; last = a[3] != "-" && a[3] > lo ? a[3] : lo
			if (mt != "" && mt > last) last = mt
			hi = a[2]; edge = hi == "-"
			if (edge) hi = last
			# an end line with a fraction of a second, read at its whole second (E77): a stop in that second is
			# before it, as setup_report reads the fraction
			ef = a[4] == "f"
			# the late window: from the end line, in its own second, to the last timed line after it or the end
			# line itself (C301)
			if (late == "late") { if (a[2] == "-") exit; slo = a[2]; shi = a[3] != "-" && a[3] > a[2] ? a[3] : a[2] }
			# a stop in the whole second of the end line is a candidate, decided after the pairing (C301)
			cand = !edge && !ef
			stamp = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z"
		}
		function trim(t) { gsub(/^[ \t*`]+|[ \t*`]+$/, "", t); return t }
		function word(t, re) { return match(t, "(^|[^a-z0-9_])" re "([^a-z0-9_]|$)") }
		# setup_report._claims: may the error line (its what and fix columns, lower case) be the account of the stop
		function claims(owner, file, t,    s, m, fit, any, ok, i) {
			# every blank Python reads as whitespace but a newline ([^\S\n]: the Unicode spaces byte by byte, and
			# tab, VT, FF, CR and the C0 separators), as link_agent lists them, is a space, as setup_report._claims
			# reads it since lane RA round 27 P138: a no-break space in "chmod 600" paired in one report only
			if (!nws) nws = split("\302\205 \302\240 \341\232\200 \342\200\200 \342\200\201 \342\200\202 \342\200\203 \342\200\204 \342\200\205 \342\200\206 \342\200\207 \342\200\210 \342\200\211 \342\200\212 \342\200\250 \342\200\251 \342\200\257 \342\201\237 \343\200\200", wsp, " ")
			for (i = 1; i <= nws; i++) gsub(wsp[i], " ", t)
			gsub(/[\011\013\014\015\034\035\036\037]/, " ", t)
			if (word(t, "skipped: lock held")) return 0
			# a stop of the person: any other line, whatever its chmod words (round 26 ruling 11 refined again: the
			# v33 line names no chmod, the one the person runs, or only the exit)
			if (owner != "agent") return 1
			# the chmods of the person (chmod -N of an ACL, chmod u+rwx of a shut folder, "the person runs chmod
			# 700 <p>") are no chmod the agent ran
			gsub("(^|[^a-z0-9_])chmod[ \t]+(-r[ \t]+)?(-r?n|u[+]rwx)[ \t]+[^ \t]+", " ", t)
			gsub("(^|[^a-z0-9_])the person runs chmod[ \t]+0?[0-7][0-7][0-7][ \t]+[^ \t]+", " ", t)
			if (!word(t, "chmod")) return 0
			# the governance folder (file=governance-folder of lane B, B13 round 35 C935) takes 700, as the state folder
			fit = (file == "state-folder" || file == "governance-folder") ? " 700 " : file == "governance" ? " 600 700 " : " 600 "
			s = t; any = 0; ok = 0
			while (match(s, "(^|[^a-z0-9_])chmod[ \t]+(-[a-z]+[ \t]+)*0?[0-7][0-7][0-7]([^a-z0-9_]|$)")) {
				m = substr(s, RSTART, RLENGTH); s = substr(s, RSTART + RLENGTH - 1)
				sub(/[^0-7]*$/, "", m); m = substr(m, length(m) - 2)
				any = 1; if (index(fit, " " m " ")) ok = 1
			}
			return !any || ok
		}
		# the friction log first: the step 3 error lines of the attempt, up to its closing end line
		FILENAME == fr {
			t = $0; sub(/\r$/, "", t)
			if (!match(t, "^[ \t]*([-*][ \t]+)?`?" stamp "`?[ \t]*[|]")) next
			if (done && late != "late") next
			at = substr(t, RSTART, RLENGTH); sub(/^[^0-9]*/, "", at); at = substr(at, 1, 20)
			rest = substr(t, RSTART + RLENGTH)
			n = index(rest, "|"); head = tolower(trim(n ? substr(rest, 1, n - 1) : rest))
			if (head == "end" || head == "finished") { # the closing line parse_friction reads: "end | finished", or none
				if (head == "end") { rest = n ? substr(rest, n + 1) : ""; n = index(rest, "|"); head = tolower(trim(n ? substr(rest, 1, n - 1) : rest)) }
				if ((head == "" || head == "finished" || index(head, "finish") == 1) && at >= lo) done = 1
				next
			}
			if (at < lo || (late == "late" && !done) || !match(head, /^(step[ \t]*)?[0-9]+$/)) next
			sub(/^step[ \t]*/, "", head)
			if (head + 0 != 3 || !n) next
			rest = substr(rest, n + 1); n = index(rest, "|")
			if (!n || tolower(trim(substr(rest, 1, n - 1))) != "error") next
			rest = substr(rest, n + 1)
			if (match(rest, /[|][^|]*$/)) {
				fix = trim(substr(rest, RSTART + 1)); rest = substr(rest, 1, RSTART - 1)
				if (fix == "-") fix = ""
			} else fix = ""
			ne++; eat[ne] = at; eline[ne] = FNR; etext[ne] = tolower(trim(rest) " " fix)
			eraw[ne] = RAWSTAMP != "" ? RAWSTAMP : at # as the friction log shows it, to cite (P106)
			next
		}
		{ sub(/\r$/, ""); sub(/^[ \t]+/, ""); sub(/[ \t]+$/, "") }
		# which lost kind stopped a sync, on the line right after its stop, with the same stamp, as lane B writes
		# it since round 29 C210 (one write, two lines); an orphaned or unknown one is no detail
		FILENAME != fr && match($0, /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z sync-stop-detail lost=(unread|short|short-unread)$/) {
			if (dk != "" && dline == FNR - 1 && substr($0, 1, 20) == dat) { sdet[dk] = substr($0, index($0, "lost=") + 5) }
			next
		}
		!match($0, /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z sync-stop file=[a-z]+(-[a-z]+)* rc=[0-9]+ owner=(agent|person)( kind=[a-z]+(-[a-z]+)*)?$/) { next }
		{ at = substr($0, 1, 20); dline = FNR; dat = at; dk = "" }
		late != "late" && (at < lo || (edge ? secs(at) > secs(hi) : ef ? at > hi : at > hi)) { next }
		late == "late" && (at < slo || (ef && at == slo) || secs(at) > secs(shi) || index(skip, " " FNR " ")) { next }
		{
			file = $3; rc = $4; owner = $5; kind = NF > 5 ? $6 : "kind=refused"
			sub(/^file=/, "", file); sub(/^rc=/, "", rc); sub(/^owner=/, "", owner); sub(/^kind=/, "", kind)
			if (rc + 0 != 0) {
				ns++; sat[ns] = at; srow[ns] = rc + 0 " " file " " owner " " kind; sown[ns] = owner; sfile[ns] = file
				sln[ns] = FNR; same[ns] = late != "late" && cand && at == hi
			}
			if (rc + 0 != 0 && file == "manifest" && kind == "lost") dk = ns
		}
		END {
			# in time order (the file is, but a stable sort keeps a hand-edited one right), each claims one; the
			# own second of the end line waits for the pass after this one
			for (i = 1; i <= ns; i++) if (!same[i]) ord[++no] = i
			for (i = 2; i <= no; i++) { x = ord[i]; for (j = i - 1; j > 0 && sat[ord[j]] > sat[x]; j--) ord[j + 1] = ord[j]; ord[j + 1] = x }
			for (i = 1; i <= no; i++) {
				k = ord[i]; bound = i + 2 <= no ? sat[ord[i + 2]] : ""
				for (e = 1; e <= ne; e++) {
					if ((e in used) || eat[e] < sat[k] || (bound != "" && eat[e] >= bound)) continue
					if (!claims(sown[k], sfile[k], etext[e])) continue
					used[e] = 1; fl[k] = "F" eline[e] " " eraw[e]; break
				}
			}
			# then each stop of the end line second, in file order (one second), claims an error of that second
			# still unclaimed, or is late (C301)
			for (k = 1; k <= ns; k++) {
				if (!same[k]) continue
				for (e = 1; e <= ne; e++) {
					if ((e in used) || eat[e] != hi || !claims(sown[k], sfile[k], etext[e])) continue
					used[e] = 1; fl[k] = "F" eline[e] " " eraw[e]; break
				}
			}
			for (k = 1; k <= ns; k++) {
				if (same[k] && !(k in fl)) continue
				if (late == "claimed") { if (same[k]) print sln[k]; continue }
				print srow[k] (k in sdet ? "/" sdet[k] : ""), (k in fl ? fl[k] : "-")
			}
		}' "$f" - < <(printf '%s' "$snap") 2>/dev/null || true
}
# The words of one of those stops, as setup_report._sync_stop_line gives a stop it could not pair: the file by
# its role (_SYNC_STOP_FILES; an unknown one is a state file), what met it by its kind, then that whether a
# later sync ended 0 is not read here, and whose fix it is; and the agent's error line it claims, as
# _sync_stop_line names it, so one stop is one line (B13 round 25 ruling 11, lane RB's shell half).
# The lost manifest's link now, by this shell's own read, as setup_report._lost_link_kind reads it (B13 round 27
# P127, P19; lane RA): "unusable" for a symlink into a folder that does not exist or refuses a write, whose link
# goes first, "dangling" for one to nothing in a folder a sync can write; empty for no link. The state folder as
# hold_values finds it. Never the link's target.
lost_link_now() {
	local k v state="" db t
	if [ -f "$CONFIG" ]; then
		while IFS=$'\t' read -r k v; do
			[ "$k" != state_dir ] || state="$v"
		done < <(agentsync_dir_values)
	fi
	state="${state:-$HOME/Library/Application Support/agentsync}"
	case "$state" in \~) state="$HOME" ;; \~/*) state="$HOME/${state#\~/}" ;; esac
	db="$state/manifest.sqlite"
	[ -L "$db" ] && [ ! -e "$db" ] || return 0
	t="$(readlink "$db" 2>/dev/null)" || return 0
	case "$t" in /*) ;; *) t="$state/$t" ;; esac
	t="${t%/*}"
	if [ -d "$t" ] && [ -w "$t" ] && [ -x "$t" ]; then printf dangling; else printf unusable; fi
}
# What the lost manifest is now, beside what, by this shell's own read, as setup_report._with_now_words reads it
# through manifest.lost_words (B13 round 29 ruling 30: C165, C195; ruling 21 and lane B's I92): "short" for a
# manifest that is a regular file (or a link to one, ruling 29's C202) under 100 bytes, "unread" for a
# heartbeat.json that is there but is no regular file this account can read, or a link to nothing or a loop
# (ruling 29's C118), "short-unread" for both, empty otherwise, and for a manifest that is there and not short
# (no longer lost: the read says nothing of the stop). A heartbeat.json test(1) finds a regular file this
# account can read is read by its content, as manifest.lost_words reads it (P111): damaged JSON or a value
# that is not an object ("[]", "null", an empty file) is unread (B13 round 30 ruling 44, C390). plutil reads it
# with each null made 0 first, since an older plutil may refuse JSON null, and prints its error on stdout, so
# its exit code and first byte decide; no plutil reads as unread, the cautious words, the same fix. Where the
# two still differ: plutil takes a UTF-8 BOM, an XML plist and an old-style plist as an object, which Python
# calls unread, and refuses a NaN, which Python reads (agentsync writes none). A fifo is never opened (round 25
# D46): -f and -r rule it out first.
lost_kind_now() {
	local k v state="" db hb n j short="" unread=""
	if [ -f "$CONFIG" ]; then
		while IFS=$'\t' read -r k v; do
			[ "$k" != state_dir ] || state="$v"
		done < <(agentsync_dir_values)
	fi
	state="${state:-$HOME/Library/Application Support/agentsync}"
	case "$state" in \~) state="$HOME" ;; \~/*) state="$HOME/${state#\~/}" ;; esac
	db="$state/manifest.sqlite" hb="$state/heartbeat.json"
	if [ -f "$db" ]; then # a manifest there now is lost only while it is too short to be one
		[ -r "$db" ] || return 0
		n="$(LC_ALL=C wc -c <"$db" 2>/dev/null | LC_ALL=C tr -d ' ')" || n=""
		case "$n" in '' | *[!0-9]*) return 0 ;; esac
		[ "$n" -lt 100 ] || return 0
		short=1
	elif [ -e "$db" ]; then
		return 0
	fi
	if [ -L "$hb" ] && [ ! -e "$hb" ]; then
		unread=1
	elif [ -e "$hb" ] && { [ ! -f "$hb" ] || [ ! -r "$hb" ]; }; then
		unread=1
	elif [ -f "$hb" ] && [ -r "$hb" ]; then
		j="$(LC_ALL=C sed 's/null/0/g' <"$hb" 2>/dev/null | LC_ALL=C /usr/bin/plutil -convert json -o - -- - 2>/dev/null)" || j=""
		case "$j" in '{'*) ;; *) unread=1 ;; esac
	fi
	case "$short/$unread" in
	1/1) printf short-unread ;;
	1/) printf short ;;
	/1) printf unread ;;
	esac
}
STOP_LINK="" # lost_link_now, for the latest attempt's stops, before and after its end line (C303), never an earlier one's
STOP_KIND="" # lost_kind_now, the same
fallback_sync_stop_line() { # RC FILE OWNER KIND[/LOST] [F<n>]
	local what why whose="the person's" det="${4#lost/}" now="$STOP_KIND"
	# this shell's read now first, as setup_report._stop_which takes the read now on the attempt's open stop,
	# else the lost kind sync-stops.log recorded at the stop (lane B round 29 C210), so the stop's line says what
	# the bucket and Doctor say (B13 round 30 ruling 44: C337, C396; ruling 21). The shell cannot tell a stop a
	# later sync closed, whose manifest is lost another way now: it gives the read now there, Python the record.
	case "$4" in lost/*) [ -n "$now" ] || now="$det"; set -- "$1" "$2" "$3" lost "${5:-}" ;; esac
	case "$2" in
	manifest) what="agentsync's state file" ;;
	manifest-wal) what="the state file's write-ahead log" ;;
	manifest-shm) what="the state file's shared-memory file" ;;
	lock) what="agentsync's lock file" ;;
	heartbeat) what="agentsync's heartbeat file" ;;
	holds) what="agentsync's hold list" ;;
	hold-record) what="agentsync's hold record" ;; # lane B's file=hold-record (B13 round 30 ruling 41: C334, C347, C367)
	purge-record) what="agentsync's purge record" ;; # lane B's file=purge-record (B13 round 30 ruling 34: C381)
	governance) what="a governance file in the state folder" ;;
	state-folder) what="agentsync's state folder" ;;
	governance-folder) what="agentsync's governance folder" ;; # lane B's file=governance-folder (B13 round 35 C935)
	*) what="a state file" ;;
	esac
	case "$4" in
	misplaced) why="which was not where or what it should be" ;;
	lost) why="which was missing after earlier syncs" ;;
	lost-list) why="which lost a purge the audit trail records" ;; # lane B's kind=lost-list (B13 round 30 ruling 40; round 31 ruling 57)
	*) why="which this account could not open" ;;
	esac
	[ "$3" != agent ] || whose="the agent's chmod"
	# a person's stop on a lost manifest that is a link now, named as the agentsync report names it (P127), and
	# one too short to be a manifest or beside a heartbeat.json that cannot be read, in setup_report._LOST_WAS's
	# words: "missing after earlier syncs" was false of a file that is there and claimed passes no one read
	# (B13 round 29 ruling 30: C165)
	if [ "$2/$3/$4" = manifest/person/lost ]; then
		case "$now" in
		unread) why="which was missing beside a heartbeat.json that could not be read" ;;
		short) why="which was empty or too short to be a manifest after earlier syncs" ;;
		short-unread) why="which was empty or too short to be a manifest beside a heartbeat.json that could not be read" ;;
		esac
		# the link's fact first, then the manifest's, as the agentsync report says it since lane RA's round 29
		# C110, C154 ("which is <link>; the manifest was ..."): "and is a link" after it read as heartbeat.json's
		case "$STOP_LINK" in
		unusable) why="which is a link into a folder that does not exist or refuses a write; the manifest ${why#which }" whose="$whose, removing or re-pointing the link first" ;;
		dangling) why="which is a link to a file that does not exist; the manifest ${why#which }" ;;
		esac
	fi
	local told=""
	# the line's id and its stamp as written, which a reader searches for in the log the report copies, not a
	# number to count lines up to (B13 round 27 P106: the fence stays raw, as the issue link, the redaction and
	# the read-back parse it)
	case "${5:-}" in F[0-9]*" "?*) told=" (${5%% *}, the step 3 error line stamped ${5#* }: the agent's account of it)" ;; F[0-9]*) told=" ($5: the agent's account of it)" ;; esac
	say "- agentsync sync · step 3 · exited $1 on $what, $why; whether a later sync ended 0: not read by this shell fallback; the fix is $whose$told"
}
# The Summary's outcome line. Computed in the one case above, in the agentsync report's words; in every other
# case the line says that it is not, so "copy the five values from the Summary" (setup-feedback.md) finds a
# reason and not a gap. OUTCOME_LINE_HEAD is how write_fallback_report finds the computed line again, after
# redaction, for the link.
OUTCOME_LINE_HEAD="- outcome: failed at step 1 (computed: no install run; step 1 logged an error) · prompt: v"
# The same head for step N: compute_outcome's no-install-run branch scores any step's error (B13 round 45 ruling
# 193, C2824), and the issue form's option for it, as setup_report.Outcome.form_label gives it (v7's layout and
# later: step 3 is the sync loop; a step past 4 is the form's 4).
outcome_head() { printf '%s' "- outcome: failed at step $1 (computed: no install run; step $1 logged an error) · prompt: v"; } # STEP
failed_step_label() { # STEP
	case "$1" in
	0 | 1) printf 'Failed at step 1 (preflight)' ;; # a step below 1 is the form's 1, as form_label clamps it
	2) printf 'Failed at step 2 (install and start)' ;;
	3) printf 'Failed at step 3 (sync loop and report)' ;;
	*) printf 'Failed at step 4 (finish)' ;;
	esac
}
# Where macOS keeps throwaway files: paths.TEMPORARY_ROOTS (a test keeps them equal).
TEMPORARY_ROOTS="/tmp /private/tmp /var/folders /private/var/folders"
# The run type the agentsync report computes when no install run says launchd=simulated (compute_run_type, by
# paths.is_temporary): "sandbox" when HOME, or the folder it resolves to, is one of TEMPORARY_ROOTS or lies under
# one, else "real mac" (B13 round 8 J22). run_kind adds the simulated type, which the run line of an attempt with
# an install run needs (B13 round 9 K8).
home_run_kind() {
	local c r
	for c in "$HOME" "$(cd "$HOME" 2>/dev/null && pwd -P)"; do
		[ -n "$c" ] || continue
		for r in $TEMPORARY_ROOTS; do
			case "$c" in "$r" | "$r"/*)
				printf 'sandbox'
				return 0
				;;
			esac
		done
	done
	printf 'real mac'
}
# Whether the run compute_run_type judges says launchd=simulated (any of its lines, as _SIMULATED_RE reads
# them): of the runs in install.log that started since the friction log's latest attempt began (every run when
# it gives no time, runs_for_attempt), the last install run, else the last run (a --list-folders one).
attempt_run_simulated() {
	setup_log_read || return 1
	LC_ALL=C awk -v lo="$(utc_stamp "$(friction_attempt_begin)")" '
		$2 !~ /^run=/ { next }
		{ id = substr($2, 5) }
		!(id in at) { order[++n] = id; at[id] = $1 }
		index($0 " ", " step=list-folders ") { lists[id] = 1 }
		tolower($0) ~ /(^|[^a-z0-9_])launchd[ \t]*[=:][ \t]*simulated([^a-z0-9_]|$)/ { sim[id] = 1 }
		END {
			for (i = n; i > 0; i--) if ((lo == "" || at[order[i]] >= lo) && !(order[i] in lists)) { last = order[i]; break }
			if (last == "") for (i = n; i > 0; i--) if (lo == "" || at[order[i]] >= lo) { last = order[i]; break }
			exit !(last != "" && (last in sim))
		}' "$SETUP_LOG" 2>/dev/null
}
run_kind() { if attempt_run_simulated; then printf 'simulated launchd'; else home_run_kind; fi; }
# The form's run_type option and the Summary's words for it, as setup_report.ISSUE_RUN_TYPES and its Summary have them.
run_type_label() {
	case "$(run_kind)" in
	simulated*) printf 'Sandbox with simulated launchd' ;;
	sandbox) printf 'Sandbox' ;;
	*) printf 'Real Mac' ;;
	esac
}
run_type_why() {
	case "$(run_kind)" in
	simulated*)
		printf 'install.log says launchd=simulated'
		[ "$(home_run_kind)" != sandbox ] || printf '; HOME is also under a temporary folder'
		;;
	sandbox) printf 'HOME is under a temporary folder' ;;
	*) printf 'HOME is not under a temporary folder and launchd was not simulated' ;;
	esac
}
# A stated version above this installer's has the agentsync report's note (H23) in the same parenthesis, naming
# this installer, which writes the report (B13 round 8 J21); no blank comes before the digits, and no " · agent: "
# is added, so fallback_issue_link reads the version and the agent as before. Like _newer_than_me_note it names no
# cause: a step 1 error can come from the Xcode or the not-a-checkout stop, before any pull ran (B13 round 9 K26).
# The run type comes before the agent, where the agentsync report has it. Not computed, the line says which
# field comes from where, and a run line of its own gives the run type the agentsync report computes, which the
# friction log does not hold (B13 round 9 K8); the link fills that run type, and the latest attempt's Prompt
# version and Agent where it states them, as _issue_link does with or without an outcome (B13 round 10 L2).
# B13 round 49 ruling 241 (C3709; makes worse True for scoring from friction lines): the latest attempt's last
# install run (a --list-folders run left out, started at or after friction_attempt_begin, as last_install_run and
# setup_report.runs_for_attempt read them) when it ended non-zero or has no end line, as compute_outcome's
# install-run branch scores it: "<rc><TAB><failed step><TAB><its rc>", the rc empty for no end line, the step
# and its rc empty when no step= line of that run failed; nothing for an rc 0 run, which the shell cannot score
# (doctor, sync stops, questions and retries decide its kind), or with no such run. This run's own report reads
# RC, the run's in-process exit, since its end line is not written yet.
attempt_install_failure() { # [RC of this run]
	setup_log_read || return 0
	RUN_SELF="${RUN_ID:-}" SELF_RC="${1:-}" REPORT_ONLY="$REPORT_ONLY" ATTEMPT_BEGIN="$(utc_stamp "$(friction_attempt_begin)")" LC_ALL=C awk '
		BEGIN { lo = ENVIRON["ATTEMPT_BEGIN"] }
		$2 !~ /^run=/ { next }
		{ id = substr($2, 5) }
		!(id in at) { at[id] = $1; order[++n] = id }
		index($0 " ", " step=list-folders ") || (index($0, " start install.sh ") && $0 ~ / args=--list-folders( |$)/) { lists[id] = 1 }
		$3 == "end" && match($0, / rc=[0-9]+/) { endrc[id] = substr($0, RSTART + 4, RLENGTH - 4) }
		index($0 " ", " result=failed ") && match($0, / step=[^ ]+/) {
			fs[id] = substr($0, RSTART + 6, RLENGTH - 6); fr[id] = ""
			if (match($0, / rc=[0-9]+/)) fr[id] = substr($0, RSTART + 4, RLENGTH - 4)
		}
		END {
			for (i = n; i > 0; i--) if (!(order[i] in lists)) { last = order[i]; break }
			if (last == "" || (lo != "" && at[last] < lo)) exit
			rc = (last in endrc) ? endrc[last] : ""
			if (last == ENVIRON["RUN_SELF"] && ENVIRON["REPORT_ONLY"] == "0") rc = ENVIRON["SELF_RC"]
			if (rc != "" && rc + 0 == 0) exit
			printf "%s\t%s\t%s\n", rc, fs[last], fr[last]
		}' "$SETUP_LOG" 2>/dev/null || true
}
fallback_outcome_line() { # [RC of this run]
	local stated="" n note="" agent hdr=0 choose why bracket stops k paired persons="" es="" said="" f
	local fail frc fstep fsrc step detail w
	! attempt_ran_no_install || stated="$(friction_step1_stated)"
	# no stated step 1 error and no install run: the step of the attempt's unresolved error, else its last error,
	# as compute_outcome's no-install-run branch scores it, with the attempt's Prompt: (v7 or later) and Agent:
	# headers; the refusal of a relative AGENTSYNC_CONFIG still writes nothing (B13 round 45 ruling 193, C2824)
	if [ -z "$stated" ] && attempt_ran_no_install; then
		es="$(friction_error_step)"
		said=""
		f="$(friction_read_path)" || f=""
		[ -z "$f" ] || said="$(friction_latest_said <"$f" 2>/dev/null || true)"
		n="$(prompt_number "${said%%$'\t'*}")"
		case "$n" in '' | *[!0-9]*) es="" ;; *) [ "$n" -ge 7 ] || es="" ;; esac
	fi
	if [ -n "$es" ]; then
		agent="${said#*$'\t'}"
		[ "$said" != "$agent" ] || agent=""
		say "$(outcome_head "$es")$n · run: $(run_type_label) (computed: $(run_type_why))${agent:+ · agent: $agent}"
	elif [ -n "$stated" ]; then
		n="${stated%%$'\t'*}"
		agent="${stated#*$'\t'}"
		case "${agent#*$'\t'}" in
		header:*)
			# a copy --log-start stopped: the version from the attempt's header, and the agentsync report's note
			# on its prompt line (B13 round 11 M14), word for word: read from the stop line, its reason and its
			# fix column's cause, for "v7 or older" and a newer copy too (B13 round 12 N44). The whole bracket is
			# that note, with no "from" label, as _prompt_line_note gives it (B13 round 13 O18)
			hdr=1
			set -- "${agent##*$'\t'header:}"
			why="${1##*:}"
			set -- "${1%:*}"
			case "${1##*:}" in
			old) note="; older than the installer's v${1%%:*}: the pasted copy was not the current README" ;;
			new)
				note="; newer than the installer's v${1%%:*}"
				case "$why" in
				fork) note="$note: this Mac's checkout follows main, so the pasted copy came from another branch or a fork" ;;
				remote) note="$note: this Mac's checkout follows another remote or branch" ;;
				esac
				;;
			esac
			[ -z "$note" ] || note="$note, or the --log-start value was changed"
			;;
		esac
		agent="${agent%%$'\t'*}"
		# H23's note, for a version a step 1 error line states (no installer stop, so no cause: K26)
		case "$hdr/$n" in
		1/* | */ | */*[!0-9]*) ;;
		*) [ "$n" -le "$SETUP_PROMPT_COMPAT" ] || note="; newer than this installer, which is for prompt v$SETUP_PROMPT_COMPAT" ;;
		esac
		if [ "$hdr" -eq 1 ]; then bracket="${note:+ (${note#; })}"; else bracket=" (from the step 1 error line$note)"; fi
		say "$OUTCOME_LINE_HEAD$n$bracket · run: $(run_type_label) (computed: $(run_type_why))${agent:+ · agent: $agent}"
	elif ! friction_attempt_stopped >/dev/null && fail="$(attempt_install_failure "${1:-}")" && [ -n "$fail" ]; then
		# B13 round 49 ruling 241 (C3709): the latest attempt's last install run ended non-zero or has no end
		# line, which compute_outcome scores failed at the layout's install step (2, or 3 for prompt v5 and
		# older), never from the friction log's error lines; its Prompt and Agent from the attempt's headers.
		# Never for a copy --log-start stopped, whose later stand-alone run is not its install (C3709's review)
		IFS=$'\t' read -r frc fstep fsrc <<<"$fail"
		f="$(friction_read_path)" || f=""
		[ -z "$f" ] || said="$(friction_latest_said <"$f" 2>/dev/null || true)"
		n="$(prompt_number "${said%%$'\t'*}")"
		agent="${said#*$'\t'}"
		[ "$said" != "$agent" ] || agent=""
		step=2
		case "$n" in '' | *[!0-9]*) n="" ;; *) [ "$n" -gt 5 ] || step=3 ;; esac
		w=""
		[ -z "$fstep" ] || w=": its $fstep step failed${fsrc:+ with rc $fsrc}"
		[ -z "$fstep" ] || [ -n "$fsrc" ] || w="$w with no rc logged"
		if [ -z "$frc" ]; then
			detail="install.sh has no end line${fstep:+ after its failed $fstep step}"
		else
			case "$(rc_signal_words "$frc")" in
			"stopped by "*) detail="install.sh was $(rc_signal_words "$frc" | LC_ALL=C sed 's/ (signal [0-9]*)$//'), exit $frc" ;;
			*) detail="install.sh exited $frc$w" ;;
			esac
		fi
		say "- outcome: failed at step $step (computed: $detail)${n:+ · prompt: v$n} · run: $(run_type_label) (computed: $(run_type_why))${agent:+ · agent: $agent}"
	else
		# where the Outcome is read from: the attempt's step lines, the install runs of the attempt when it has
		# no step line, or neither (B13 round 11 M15: it named step lines an attempt did not have)
		# and the step-3 sync stops agentsync logged itself, which install.log does not hold: an install run's exit
		# 0 alone read as "fully one command" where the agentsync report says "worked with help" (B13 round 24
		# B95); a step 3 error line the agent logged may be its own account of one of them (round 24 ruling 9)
		k="$(fallback_sync_stops)"
		# the agent's error lines the stops claim (ruling 11), by their friction line: each is its stop's account
		paired="$(printf '%s\n' "$k" | LC_ALL=C awk '$5 ~ /^F[0-9]+$/ { t = $0; sub(/^([^ ]+ ){5}/, "", t); f[++n] = $5 (NF > 5 ? " (stamped " t ")" : "") }
			END { for (i = 1; i <= n; i++) printf "%s%s", (i == 1 ? "" : i == n ? " and " : ", "), f[i]; if (n) printf "\t%d", n }')"
		# a stop whose fix is the person's: the agentsync report computes "failed at step 3" when no later sync
		# ended 0 after it (ruling 10), which this shell cannot read, so the line says the rule, never the
		# outcome; paired or not, as ruling 10 does not ask (B13 round 26 E66)
		[ -z "$(printf '%s\n' "$k" | LC_ALL=C awk '$3 == "person"')" ] ||
			persons="; the agentsync report reads a stop whose fix is the person's as failed at step 3 unless a later sync ended 0, which this shell fallback does not read (setup-feedback.md, Failed at step N)"
		k="$(printf '%s' "$k" | LC_ALL=C awk 'END { print NR }')"
		stops=""
		case "${k:-0}" in
		0) ;;
		1) stops="agentsync logged 1 step-3 sync stop in sync-stops.log beside install.log (the Installer section lists it)" ;;
		*) stops="agentsync logged $k step-3 sync stops in sync-stops.log beside install.log (the Installer section lists them)" ;;
		esac
		if friction_latest_has_step; then
			choose="; the Outcome is yours to choose from the friction log's step lines"
			case "$paired" in
			"") ;;
			*$'\t'1) paired="; the step 3 error line ${paired%$'\t'*} there is the agent's account of one of them" ;;
			*) paired="; the step 3 error lines ${paired%$'\t'*} there are the agent's account of ${paired##*$'\t'} of them" ;;
			esac
			[ "$k" != 1 ] || paired="${paired/ of one of them/ of it}"
			[ -z "$stops" ] || choose="$choose; $stops$paired$persons"
		elif ! attempt_ran_no_install; then
			if [ -n "$stops" ]; then
				choose=", and the friction log has no step line for it; $stops, so an install run's exit 0 alone is not the Outcome$persons"
			else
				choose=", and the friction log has no step line for it; the Outcome is yours to choose from the Installer section, which has this attempt's install runs"
			fi
		else
			choose=", and the friction log has no step line for it; the Outcome is yours to choose${stops:+; $stops$persons}"
		fi
		say "- outcome: not computed (this shell fallback computes none for this attempt$choose; the link fills Run type, and Prompt version and Agent where the latest attempt states them)"
		say "- run: $(run_type_label) (computed: $(run_type_why))"
	fi
}
# The Summary's install.sh line. A --report-only run only writes the report, so its own exit 0 says nothing of
# the setup: it gives the last install run's instead, dated, so an earlier run's is not read as this
# attempt's (B13 round 4 Q23). A run that started before the friction log's latest attempt began is said to be
# an earlier one, as setup_report._install_line scopes runs to the attempt (B13 round 5 F30); no install log is
# not "no install run in the install log" (F29).
# The commit as the Summary shows it: COMMIT and its tree; where COMMIT is "-", which install.log's commit= field
# and the install stamp keep as their machine word, why there is none (B13 round 9 K17, K29): a wheel, a copy
# with no .git (the --report-only checkout, or a real run's SOURCE), or a .git git could not read, as --version
# says "unknown"; and when no read was tried (a run stopped before it, as a usage error stops one), that it was
# not read, as setup_report._install_source says, never a bare "-" (B13 round 26 E21), with this installer's
# checkout's commit when write_fallback_report could read it (INSTALLER_COMMIT, round 27 P143). COMMIT stays
# "-", the machine word, and no git runs here.
commit_shown() {
	local d="$repo" c
	if [ "$COMMIT" != "-" ]; then
		printf '%s' "$COMMIT${DIRTY:+ tree=$DIRTY}"
		return 0
	fi
	if [ "$REPORT_ONLY" -eq 0 ]; then
		[ "$SOURCE_KIND" != wheel ] || { printf 'none (installed from a wheel)' && return 0; }
		d="$SOURCE"
	fi
	# a checkout by its path only as checkout_shown names one, any other in path-free words (C3470)
	if [ -n "$d" ] && [ ! -e "$d/.git" ]; then
		c="$(checkout_shown "$d")"
		printf 'none (%s has no .git: not a git checkout)' "${c:-the checkout}"
	elif [ -n "$d" ] && [ "$COMMIT_TRIED" -eq 1 ]; then
		printf 'unknown (%s)' "$(unread_reason "$d")"
	elif [ -n "$INSTALLER_COMMIT" ]; then
		# the run's own source was never read, so this names the installer's checkout, even when it is the
		# source; read by write_fallback_report in the parent shell (B13 round 27 P143)
		d="$(checkout_shown "$repo")"
		printf "not read (this run stopped before it read the commit; this installer's checkout%s is at %s)" "${d:+, $d,}" "$INSTALLER_COMMIT"
	else
		printf 'not read (this run stopped before it read the commit)'
	fi
}
fallback_install_line() { # RC
	local head last at rc begin what label
	head="- install.sh: setup-prompt-compat $SETUP_PROMPT_COMPAT, source commit $(commit_shown)"
	if [ "$REPORT_ONLY" -eq 0 ]; then
		say "$head, exit $1$(rc_aside "$1")"
		return 0
	fi
	head="$head; this --report-only run only writes the report"
	# B13 round 49 ruling 240 (C3706, C3700): a refused or not regular log named as the agentsync report's
	# _install_line names it, never as no install run on this Mac
	if log_refused "$SETUP_LOG"; then
		say "$head; the install log was not read: \$AGENTSYNC_SETUP_LOG $LOG_REFUSED_WHY"
		return 0
	fi
	if [ -e "$SETUP_LOG" ] && [ ! -f "$SETUP_LOG" ]; then
		say "$head; the install log is $NOT_A_REGULAR_FILE"
		return 0
	fi
	if [ ! -f "$SETUP_LOG" ]; then
		say "$head; no install log (no install run on this Mac)"
		return 0
	fi
	last="$(last_install_run)"
	at="${last%% *}"
	rc="${last#* }"
	if [ -z "$last" ]; then
		say "$head; no install run in the install log"
		return 0
	fi
	if [ -z "$rc" ]; then what="has no end line (stopped or still running)"; else what="exit $rc$(rc_aside "$rc")"; fi
	begin="$(utc_stamp "$(friction_attempt_begin)")"
	label="$(install_run_label)"
	[ -z "$label" ] || label=", run $label" # a comma, as the Python report's: no bracket in the line's own
	if [ -n "$begin" ] && [ -n "$(utc_stamp "$at")" ] && [[ "$at" < "$begin" ]]; then
		say "$head; no install run during this attempt (began $begin); the last one, started $at$label, $what"
	else
		say "$head; the last install run (started $at$label) $what"
	fi
}
# The label setup_report.origin_label gives URL: github.com/renchris/agent-context-sync for that repository's
# https, ssh or scp URL (with or without .git or a trailing /, its owner and name in any case), else "other
# (redacted)", or "none" for no URL. Never the URL itself: a fork or mirror URL may name a person or a company.
origin_label() { # URL
	local u="$1" s re='^((https?|ssh|git)://([^@/]+@)?|[^@/]+@)github\.com[:/]+([^/]+)/([^/]+)$'
	if [ -z "$u" ]; then
		printf 'none'
		return 0
	fi
	s="${u%/}"
	s="${s%.git}"
	if [[ "$s" =~ $re ]] && [ "$(printf '%s/%s' "${BASH_REMATCH[4]}" "${BASH_REMATCH[5]}" | LC_ALL=C tr '[:upper:]' '[:lower:]')" = renchris/agent-context-sync ]; then
		printf 'github.com/renchris/agent-context-sync'
	else
		printf 'other (redacted)'
	fi
}
# The shell report's install source line, which the setup prompt's git quote promises (B13 round 18 V29):
# ~/src/agent-context-sync's origin as it is configured, read from its own config files the way
# git_remote_entries reads them (config.worktree last, as git reads it), as the agentsync report reads `git config
# --get-all remote.origin.url` (V70): the first url key, the one git fetches from, after the last empty one (an
# empty `url =` clears the list), and the number of keys from there when there is more than one (B13 round 23
# A24: the last key read won, so a second url with no rewrite anywhere read as the origin). No git process:
# without the developer tools /usr/bin/git offers to install them. An older git keeps the list an empty url
# clears and fetches from its first non-empty key, which this shell cannot know without running git: when an
# empty url follows a non-empty one, the line says so and keeps the label (B13 round 24 B101, the shell half;
# the agentsync report asks its own git).
# With no checkout there, the checkout install.sh ran from ($repo) when it is one, its origin read from its own
# config files, as `checkout <path> (install.sh ran from it; no checkout at ~/src/agent-context-sync)`, never
# $repo itself: a folder name may name a person or a company or hold a control character, and the line printed
# no path before (B13 round 47 C3208, as setup_report._installed_from shows a checkout elsewhere).
# B13 round 49 ruling 241 (C3708; makes worse True for install.log's last run, which names a checkout whose install
# may have failed before it replaced the copy): the checkout the installed agentsync was built from, as
# setup_report._installed_from reads it: the tool environment's direct_url.json, its `file:` url percent-decoded
# with no eval, only with dir_info and only a folder holding .git; else, when no direct_url.json is read, the
# .agentsync-install-source stamp's source= path, a folder holding .git; else nothing.
installed_source_dir() {
	local uv dir="$HOME/.local/share/uv/tools" f p
	uv="$(find_uv)"
	[ -z "$uv" ] || dir="$("$uv" tool dir 2>/dev/null || printf '%s' "$dir")"
	f="$(/usr/bin/find "$dir/agentsync/lib" -maxdepth 4 -path '*/site-packages/agentsync-*.dist-info/direct_url.json' -type f 2>/dev/null | LC_ALL=C head -n 1)" || f=""
	if [ -n "$f" ] && [ -r "$f" ]; then
		LC_ALL=C grep -q '"dir_info"' "$f" 2>/dev/null || return 0
		p="$(LC_ALL=C sed -n 's/.*"url"[[:space:]]*:[[:space:]]*"file:\/\/[^/"]*\(\/[^"]*\)".*/\1/p' "$f" 2>/dev/null | LC_ALL=C head -n 1)" || p=""
		p="$(P="$p" LC_ALL=C awk 'BEGIN {
			s = ENVIRON["P"]; o = ""; x = "0123456789abcdef"
			for (i = 1; i <= length(s); i++) {
				c = substr(s, i, 1)
				if (c == "%" && substr(s, i + 1, 2) ~ /^[0-9A-Fa-f][0-9A-Fa-f]$/) {
					o = o sprintf("%c", (index(x, tolower(substr(s, i + 1, 1))) - 1) * 16 + index(x, tolower(substr(s, i + 2, 1))) - 1)
					i += 2
				} else o = o c
			}
			printf "%s", o }')"
	else
		p="$(LC_ALL=C sed -n 's/^commit=[^ ]* source=//p' "$dir/agentsync/.agentsync-install-source" 2>/dev/null | LC_ALL=C head -n 1)" || p=""
	fi
	[ -n "$p" ] && [ -e "$p/.git" ] || return 0
	printf '%s' "$p"
}
fallback_install_source_line() {
	local dir="$HOME/src/agent-context-sync" g v url="" keys=0 had=0 cleared=0 ran="" inst
	# shellcheck disable=SC2088 # the ~ is printed
	local where="~/src/agent-context-sync"
	inst="$(installed_source_dir)"
	if [ -n "$inst" ] && [ "$inst" != "$dir" ] && [ "$(cd "$inst" 2>/dev/null && pwd -P)" != "$(cd "$dir" 2>/dev/null && pwd -P)" ]; then
		# the installed agentsync's own checkout first (C3708), never its path
		dir="$inst" ran="$inst"
		where="<path> (the installed agentsync's source)"
	elif [ ! -e "$dir/.git" ]; then
		if [ -z "${repo:-}" ] || [ ! -e "$repo/.git" ]; then
			say "- install source: no checkout at ~/src/agent-context-sync"
			return 0
		fi
		dir="$repo" ran="$repo"
		where="<path> (install.sh ran from it; no checkout at ~/src/agent-context-sync)"
	fi
	while IFS= read -r g; do
		[ -f "$g" ] || continue
		v="$(OR_FIRST="$url" LC_ALL=C awk -v n="$keys" -v had="$had" -v cleared="$cleared" '
			BEGIN { first = ENVIRON["OR_FIRST"] } # not -v, which would read a backslash in the URL as an escape
			function key(line,    u) { # a url key of [remote "origin"]: the first one after the last empty one
				if (tolower(line) !~ /^[ \t]*url[ \t]*=/) return
				u = line; sub(/^[^=]*=[ \t]*/, "", u); sub(/[ \t\r]*$/, "", u); gsub(/^"|"$/, "", u)
				if (u == "") { first = ""; n = 0; if (had) cleared = 1 } else { n++; had = 1; if (first == "") first = u }
			}
			# [remote "origin"] url = <url> on one line, which git applies, is read after the matched header, as
			# git_remote_entries reads it (B13 round 22 Z1, Z25); so is the older [remote.origin], whose name git
			# lowercases (Z76)
			/^[ \t]*\[/ {
				o = match($0, /^[ \t]*\[[ \t]*[Rr][Ee][Mm][Oo][Tt][Ee]([ \t]+"origin"|\.[Oo][Rr][Ii][Gg][Ii][Nn])[ \t]*\]/)
				if (o) key(substr($0, RSTART + RLENGTH))
				next
			}
			o { key($0) }
			END { print (n + 0) "\t" (had + 0) "\t" (cleared + 0) "\t" first }
		' "$g" 2>/dev/null || true)"
		[ -z "$v" ] || {
			keys="${v%%$'\t'*}" v="${v#*$'\t'}"
			had="${v%%$'\t'*}" v="${v#*$'\t'}"
			cleared="${v%%$'\t'*}" url="${v#*$'\t'}"
		}
	done < <(checkout_git_configs "$dir")
	# a URL rewrite is said beside the label, as setup_report._checkout_facts says it, never its host: git's
	# longest insteadOf value that starts the URL, case-sensitive, and only when the rewritten URL's label
	# differs (a rewrite to git@github.com: is the same repository; B13 round 19 W7, W23)
	local label best="" base="" iv b said="" found=""
	label="$(origin_label "$url")"
	[ "$keys" -le 1 ] || said="$keys url keys, git fetches from the first"
	[ "$cleared" -eq 0 ] || said="${said:+$said; }an empty url key: an older git fetches from an earlier one"
	if [ "$label" != none ]; then
		while IFS=$'\t' read -r iv b; do
			iv="${iv#x}" # an empty value matches every URL, as in git
			case "$url" in "$iv"*) [ -n "$found" ] && [ "${#iv}" -le "${#best}" ] || best="$iv" base="$b" found=1 ;; esac
		done < <(git_rewrite_pairs "$ran")
		[ -z "$found" ] || [ "$(origin_label "$base${url#"$best"}")" = "$label" ] ||
			said="${said:+$said; }a URL rewrite sends it elsewhere"
	fi
	say "- install source: checkout $where · origin: $label${said:+ ($said)}"
}
# The NEXT line of the last install run in install.log (a run with a step= line), else of the last --list-folders
# run, chosen as attempt_run_simulated chooses (B13 round 23 A47), from that run's block of install.out (B13 round
# 22 Z82): install.log says only that a step failed (step=config ... config_err=state-owner), and the owner and
# the command are in the NEXT the agentsync report quotes. The run's own block only, so an older run's fix is
# never shown; none for this run, whose NEXT comes after its report. A run that ended 0 with no failed step is
# quoted under a lead-in that says so: the shell cannot know whether a sync after it moved past its NEXT (A3);
# one with a failed step or no end line (killed, or still running) is a stopped run. No lead-in holds
# " (install.out", which a stopped copy's relabelling keys on. The body's redaction cuts its re-run's
# --source-local folders.
fallback_next_line() {
	local r="" kind="" st="" v="" lead
	setup_log_read || return 0
	{ read -r r kind st || true; } < <(LC_ALL=C awk '
		/ step=/ && match($0, /run=[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z-[0-9]+/) {
			id = substr($0, RSTART + 4, RLENGTH - 4)
			if (!(id in seen)) { seen[id] = 1; order[++n] = id }
		}
		$2 ~ /^run=/ { id = substr($2, 5) } $2 !~ /^run=/ { next }
		index($0 " ", " step=list-folders ") || (index($0, " start install.sh ") && $0 ~ / args=--list-folders( |$)/) {
			lists[id] = 1
		}
		index($0 " ", " result=failed ") { failed[id] = 1 }
		match($0, / end rc=[0-9]+/) { endrc[id] = substr($0, RSTART + 8, RLENGTH - 8) }
		END {
			for (i = n; i > 0; i--) if (!(order[i] in lists)) { last = order[i]; break }
			if (last == "") { last = order[n]; kind = "list" } else kind = "install"
			if (last == "") exit
			st = (last in failed) || !(last in endrc) ? "stopped" : endrc[last] + 0 != 0 ? "failed" : "clean"
			print last, kind, st
		}' "$SETUP_LOG" 2>/dev/null)
	[ -n "$r" ] && [ "$r" != "${RUN_ID:-}" ] || return 0
	[ ! -f "$INSTALL_OUT" ] || v="$(LC_ALL=C awk -v id="$r" '
		index($0, "# run=") == 1 { mine = index($0, "# run=" id " ") == 1; next }
		mine && index($0, "NEXT: ") == 1 { v = $0 }
		END { print v }' "$INSTALL_OUT" 2>/dev/null || true)"
	say ""
	if [ -z "$v" ]; then
		say "No NEXT line of that run in install.out."
		return 0
	fi
	lead="The last install run"
	[ "$kind" != list ] || lead="The last install.sh --list-folders run"
	if [ "$st" = clean ]; then
		say "$lead ended 0; its own NEXT line, from the copy of its output (an agentsync run after it may have moved" \
			"past it; those NEXT lines are not copied to install.out):"
	else
		say "$lead's NEXT line, from the copy of its output:"
	fi
	say ""
	say "~~~"
	printf '%s\n' "$v" | LC_ALL=C sed 's/~~~/~ ~ ~/g'
	say "~~~"
	# a NEXT that points to "the error above" names nothing a reader of this report can see: say where it is,
	# in fixed words. Never its text, which can name a path or a host outside this home that this shell's
	# redaction does not cut, as setup_report's does (B13 round 27 P105; install.sh's rule, fixed words only).
	# The copy it was read from, $INSTALL_OUT, beside the setup log AGENTSYNC_SETUP_LOG may move (B13 round 28
	# I60), and the command that prints it again only when the NEXT itself names one: a usage error, fail's
	# generic NEXT or install-agent's is printed again by no agentsync command (I21)
	case "$v" in
	*"error above"*)
		local said="The error that NEXT line names was printed on the terminal before it and is kept in that run's block of $INSTALL_OUT; this shell fallback copies no error text, which can name a path or a host outside this home"
		case "$v" in
		*"agentsync status print"*) said="$said, and ~/.local/bin/agentsync status, which prints it again, needs agentsync installed." ;;
		*"agentsync sync prints it again"*) said="$said, and ~/.local/bin/agentsync sync, which prints it again, needs agentsync installed." ;;
		*) said="$said." ;;
		esac
		say ""
		say "$said"
		;;
	esac
}
# The shell report's body (redact_stream redacts it): the same headings as `agentsync setup-report`.
# The sha REF names in the checkout GIT, read from its ref files with no git process: the loose file first, else
# its packed-refs line; empty when neither holds it.
checkout_ref_sha() { # GIT REF
	local s=""
	if [ -f "$1/$2" ] && [ ! -L "$1/$2" ]; then { IFS= read -r s; } <"$1/$2" 2>/dev/null || true; fi
	s="${s#"${s%%[![:space:]]*}"}" # as Python strips it: a blank or a CR around the sha is no part of it
	s="${s%%[[:space:]]*}"
	[ -n "$s" ] || s="$(R="$2" LC_ALL=C awk '$2 == ENVIRON["R"] { print $1; exit }' "$1/packed-refs" 2>/dev/null || true)"
	printf '%s' "$s"
}
# The words after the local-work line patch count, as setup_report.LOCAL_WORK_WHERE (B13 round 10 L8, L25); "by its
# hash when it can be read", since an unreadable carried patch is listed with none (round 17 U36, U60, U89).
LOCAL_WORK_WHERE="no patch text is in this report: each patch goes once to the private bring-back.md section 3; any patch an earlier report already carried is listed there, by its hash when it can be read"
# The command that sends a patch made readable, as setup_report.LOCAL_WORK_AGAIN (B13 round 14 Q29).
# shellcheck disable=SC2088 # the ~ is printed
LOCAL_WORK_AGAIN="~/src/agent-context-sync/scripts/install.sh --report-only"
# The count-only line that says step 1 kept local work, as setup_report._local_work_line writes it (B13 round 9
# K30, round 10 L8, L25, L40, L58). Patches are the measure of kept work: the *.patch files at the top of the
# setup folder local-work, the files section 3 of bring-back.md reads, with the newest time. The checkout
# local-work-* branches, read from the ref files of its common dir (no git: without developer tools it offers
# to install them; a .git file names the git dir, B13 round 11 M49, M70), are counted beside them, less a
# branch at the main or origin/main commit or at any commit the origin/main reflog names, which holds no commit
# of its own, unless a patch is named for it (*.<branch>.patch; round 11 M54, M71). The patches are counted
# whatever the checkout is. With branches but no patch the line does not say kept. Patches this account cannot
# read are counted apart: bring-back.md does not hold them (B13 round 14 Q29), less one an earlier attempt's
# report carried, which section 3 does not send again (unread_patch_count, B13 round 16 T24).
fallback_local_work_line() {
	local n newest b counts u=0 unread=""
	counts="$(local_work_counts)"
	IFS='|' read -r n newest b <<<"$counts"
	if [ "$n" -gt 0 ]; then
		u="$(unread_patch_count)"
		u="${u:-0}"
		[ "$u" -eq 0 ] || unread=", $u of them unreadable and not in bring-back.md (chmod u+r, then run $LOCAL_WORK_AGAIN again)"
		# a known count takes its noun from the count, as the report's line does (B13 round 15 S31)
		local pf="patch files" lb="local-work branches"
		[ "$n" != 1 ] || pf="patch file"
		[ "$b" != 1 ] || lb="local-work branch"
		say "- local work kept by setup prompt step 1: $n $pf in the setup folder's local-work$unread${newest:+, newest written $newest} ($LOCAL_WORK_WHERE); $b $lb in the checkout"
	elif [ "$b" -gt 0 ]; then
		# the counted branches hold commits of their own: those commits are on the branch only (B13 round 13 O23);
		# section 3 has the remedy, which the issue path, sending only this report, never shows (B13 round 16 T82);
		# a known count takes no "(es)", and one branch has commits of its own (round 17 U38)
		local own="their own"
		[ "$b" != 1 ] || own="its own"
		say "- local-work branches in the checkout: $b with commits of $own, no patch file in the setup folder's local-work (moved, deleted or never written; those commits are not in bring-back.md, whose section 3 says how to send them)"
	fi
	return 0
}
# The counts fallback_local_work_line prints, and write_bring_back's section 3 reads (one count, B13 round 13
# O23): "<patches>|<newest patch time, or empty>|<branches>" (no tab: read would merge an empty field).
local_work_counts() {
	local git b=0 p n=0 at newest="" f s main origin patches published=" "
	patches="$(find "$SETUP_DIR/local-work" -maxdepth 1 -type f -name '*.patch' ! -name '.*' 2>/dev/null || true)"
	while IFS= read -r p; do
		[ -n "$p" ] || continue
		n=$((n + 1))
		at="$(date -u -r "$p" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
		[[ -z "$at" || "$at" < "$newest" ]] || newest="$at"
	done <<<"$patches"
	git="$(checkout_git_dirs "$HOME/src/agent-context-sync")"
	git="${git#*$'\n'}"
	if [ -n "$git" ]; then
		main="$(checkout_ref_sha "$git" refs/heads/main)"
		origin="$(checkout_ref_sha "$git" refs/remotes/origin/main)"
		# every commit origin/main pointed at is published: both columns of its reflog, read as a file
		published+="$(LC_ALL=C awk '{ for (i = 1; i <= 2; i++) if ($i ~ /^[0-9a-f]+$/ && (length($i) == 40 || length($i) == 64) && $i !~ /^0+$/) printf "%s ", $i }' "$git/logs/refs/remotes/origin/main" 2>/dev/null || true)"
		while IFS= read -r f; do
			s="$(checkout_ref_sha "$git" "refs/heads/$f")"
			if [ -n "$s" ] && { [ "$s" = "$main" ] || [ "$s" = "$origin" ] || [[ "$published" == *" $s "* ]]; }; then
				[[ $'\n'"$patches"$'\n' == *".$f.patch"$'\n'* ]] || continue
			fi
			b=$((b + 1))
		done < <({
			for f in "$git"/refs/heads/local-work-*; do [ -f "$f" ] && [ ! -L "$f" ] && printf '%s\n' "${f##*/}"; done
			LC_ALL=C sed -n 's|^[^ ]* refs/heads/\(local-work-.*\)$|\1|p' "$git/packed-refs" 2>/dev/null
		} | LC_ALL=C sort -u)
	fi
	printf '%s|%s|%s\n' "$n" "$newest" "$b"
}
fallback_body() {
	local rc="$1" why="$2" friction="$3" cs="$HOME/Library/CloudStorage" p v k n l o numbered reach
	say "# agentsync setup report"
	say ""
	say "## Summary"
	say ""
	say "- written by: scripts/install.sh shell fallback ($why), $(utc_now)"
	fallback_install_line "$rc"
	fallback_outcome_line "$rc"
	# The mode, and whether this home holds each job's plist: the mode alone read as "installed" on a setup that
	# installed none (B13 round 4 Q6). Background runs has each job's loaded state. Labelled "background sync" in
	# the agentsync report's words: "not simulated (the real launchctl)" named a test mode a reader cannot know
	# of (B13 round 8 J5).
	if [ "$SIMULATE" -eq 1 ]; then
		say "- background sync: launchd: simulated (no LaunchAgent of this setup ran)"
	else
		v=""
		for l in "$POLL_LABEL" "$RECONCILE_LABEL"; do
			if [ -f "$HOME/Library/LaunchAgents/$l.plist" ]; then k="present"; else k="absent"; fi
			v="$v${v:+, }$l plist $k"
		done
		say "- background sync: $v in this home (Background runs has each job's state)"
	fi
	[ -z "$LAST_ERROR" ] || say "- last error: $LAST_ERROR"
	fallback_local_work_line
	fallback_install_source_line # last, as the agentsync report's install source line is in its Summary's last block
	say ""
	say "## Agent friction log"
	say ""
	if [ -n "$friction" ]; then
		# what an F<n> id the report cites is, only when it cites one, as the agentsync report says it (B13 round
		# 26 E4, E32): a stop's id is its line in friction.md (fallback_sync_stops), and the fence shows that
		# file from its first line. Outside the fence and raw inside it, as the link, the redaction and
		# friction_text read the fenced lines
		if { fallback_sync_stops; fallback_sync_stops late; } | LC_ALL=C awk '$5 ~ /^F[0-9]+$/ { f = 1 } END { exit !f }'; then
			say "$F_IDS_SAID"
			say ""
		fi
		# fenced as setup_report._fence does: unfenced, the lines ran into one paragraph and a placeholder such as
		# <folder-1> read as an HTML tag a renderer drops (B13 round 6 G6); a fence inside is broken up
		say "~~~text"
		# shellcheck disable=SC2016 # the backticks are text
		printf '%s\n' "$friction" | LC_ALL=C sed 's/~~~/~ ~ ~/g; s/```/` ` `/g'
		say "~~~"
	elif log_refused "$(friction_file)"; then # B13 round 49 ruling 240 (C3635): setup_report._friction_section
		say "Could not read the friction log at $(friction_file): \$AGENTSYNC_FRICTION_LOG $LOG_REFUSED_WHY"
	elif [ -e "$(friction_file)" ] && [ ! -f "$(friction_file)" ]; then
		say "Could not read the friction log at $(friction_file): $NOT_A_REGULAR_FILE"
	else
		say "No friction log at $(friction_file)."
	fi
	say ""
	say "## Environment"
	say ""
	say "- macOS: $(sw_vers -productVersion 2>/dev/null || echo '?') ($(sw_vers -buildVersion 2>/dev/null || echo '?'))"
	say "- arch: $(uname -m)"
	v="$(with_timeout 5 /usr/bin/profiles status -type enrollment 2>&1 </dev/null | tr '\n' ';' | sed 's/;$//; s/;/; /g' || true)"
	say "- MDM enrollment (profiles status -type enrollment): ${v:-unknown}"
	v="$(/usr/bin/xcode-select -p 2>/dev/null || true)"
	say "- developer tools (xcode-select -p): ${v:-none}"
	v="$(command -v uv 2>/dev/null || true)"
	[ -n "$v" ] || { [ ! -x "$HOME/.local/bin/uv" ] || v="$HOME/.local/bin/uv"; }
	say "- uv: ${v:-not found}"
	# The gitleaks lints.gitleaks_lookup uses (B13 round 4 Q81): the path remember_gitleaks recorded in the
	# default state folder, when it is still an absolute executable file (B13 round 5 F58), then PATH, then the
	# fixed places; the builtin patterns always run. read trims the blanks around it, as .strip() does.
	v=""
	p=""
	{ read -r p || [ -n "$p" ]; } <"$HOME/Library/Application Support/agentsync/gitleaks-path" 2>/dev/null || p=""
	case "$p" in /*) [ ! -f "$p" ] || [ ! -x "$p" ] || v="$p" ;; esac
	[ -n "$v" ] || v="$(command -v gitleaks 2>/dev/null || true)"
	for c in /opt/homebrew/bin/gitleaks /usr/local/bin/gitleaks /opt/local/bin/gitleaks "$HOME/.local/bin/gitleaks" "$HOME/go/bin/gitleaks"; do
		[ -n "$v" ] || [ ! -x "$c" ] || v="$c"
	done
	say "- gitleaks: ${v:-not found (builtin patterns only)}"
	if have_devtools; then
		v="$(command -v python3 2>/dev/null || true)"
		say "- python3: ${v:-not found}"
	else
		say "- python3: only the /usr/bin stub (no developer tools; not run)"
	fi
	[ ! -d "$HOME/.local/share/uv/python" ] || say "- uv-managed Pythons: $(find "$HOME/.local/share/uv/python" -mindepth 1 -maxdepth 1 -type d ! -name '.*' 2>/dev/null | wc -l | tr -d ' ')"
	v="$(report_agentsync)"
	say "- agentsync: ${v:-not installed}"
	v=""
	for k in HTTPS_PROXY https_proxy HTTP_PROXY http_proxy ALL_PROXY all_proxy NO_PROXY no_proxy; do
		eval "p=\${$k:-}"
		[ -z "$p" ] || v="$v $k"
	done
	if [ -n "$v" ]; then say "- proxy environment: yes (set:$v)"; else say "- proxy environment: no"; fi
	# The system proxy by its Enable flags, as net.py reads them (a host key can stay while its flag is 0), and
	# whether git's config names a proxy: yes or no only, never a host (B13 R4, R27).
	if p="$(with_timeout 5 "$(command -v scutil || printf /usr/sbin/scutil)" --proxy 2>/dev/null </dev/null)" && [ -n "$p" ]; then
		v="no"
		if LC_ALL=C grep -q '^[[:space:]]*HTTPSEnable : 1$' <<<"$p" &&
			LC_ALL=C grep -q '^[[:space:]]*HTTPSProxy : [^[:space:]]' <<<"$p"; then v="yes"; fi
		k="no"
		! LC_ALL=C grep -q '^[[:space:]]*ProxyAutoConfigEnable : 1$' <<<"$p" || k="yes"
		n="no"
		! LC_ALL=C grep -q '^[[:space:]]*ProxyAutoDiscoveryEnable : 1$' <<<"$p" || n="yes"
		say "- system proxy (scutil --proxy): manual HTTPS $v · PAC $k · WPAD $n"
	else
		say "- system proxy (scutil --proxy): unknown"
	fi
	if [ -n "$(git_proxy_values)" ]; then
		say "- proxy in git's config: set (git uses it before HTTPS_PROXY)"
	else
		say "- proxy in git's config: not set"
	fi
	# A count, never a host (B13 round 7 H20)
	k="$(git_rewrite_bases | LC_ALL=C wc -l | LC_ALL=C tr -d ' ')"
	if [ "${k:-0}" -gt 0 ]; then
		say "- URL rewrite in git's config: set ($k)"
	else
		say "- URL rewrite in git's config: not set"
	fi
	# Folders only, as setup_report.cloud counts them since B13 round 4 Q33: a symlink and any other entry are
	# counted apart, and named only when there is one (B13 round 5 F56). BSD find does not follow a link (-P).
	n=0
	k=0
	l=0
	o=0
	if [ -d "$cs" ]; then
		n="$(find "$cs" -mindepth 1 -maxdepth 1 ! -name '.*' -type d 2>/dev/null | wc -l | tr -d ' ')"
		k="$(find "$cs" -mindepth 1 -maxdepth 1 -name 'OneDrive-*' -type d 2>/dev/null | wc -l | tr -d ' ')"
		l="$(find "$cs" -mindepth 1 -maxdepth 1 ! -name '.*' -type l 2>/dev/null | wc -l | tr -d ' ')"
		o="$(find "$cs" -mindepth 1 -maxdepth 1 ! -name '.*' ! -type d ! -type l 2>/dev/null | wc -l | tr -d ' ')"
	fi
	v="$n (OneDrive: $k)"
	[ "$l" -eq 0 ] || { [ "$l" -eq 1 ] && v="$v and 1 symlink" || v="$v and $l symlinks"; }
	[ "$o" -eq 0 ] || { [ "$o" -eq 1 ] && v="$v and 1 other entry" || v="$v and $o other entries"; }
	say "- ~/Library/CloudStorage providers: $v"
	say ""
	say "## Installer"
	say ""
	# The header counts what the fence shows, as the agentsync report does (B13 round 8 J4): a 15-line log read
	# "The last 60 lines". awk counts a last line with no newline, which tail prints and wc -l misses, and ends
	# it, so the closing fence keeps a line of its own; the filters after this body drop no line.
	if setup_log_read; then
		n="$(LC_ALL=C awk 'END { print NR }' "$SETUP_LOG" 2>/dev/null || echo 0)"
		if [ "${n:-0}" -eq 0 ]; then
			say "$SETUP_LOG is empty."
		else
			# strip_run_pids numbers runs started in one second (B13 round 12 N21): the lead-in says so when a
			# numbered one is among the lines shown, as setup_report._numbered does
			numbered="$(LC_ALL=C awk -v from="$((n > 60 ? n - 59 : 1))" '
				match($0, /run=[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z-[0-9]+/) {
					r = substr($0, RSTART + 4, RLENGTH - 4)
					if (!(r in k)) k[r] = ++c[substr(r, 1, 16)]
					if (NR >= from && k[r] > 1) hit = 1
				}
				END { if (hit) printf ", numbered .2 on for runs started in one second" }' "$SETUP_LOG" 2>/dev/null || true)"
			if [ "$n" -le 60 ]; then
				if [ "$n" -eq 1 ]; then
					say "The one line of $SETUP_LOG (run ids without their process id$numbered):"
				else
					say "All $n lines of $SETUP_LOG (run ids without their process id$numbered):"
				fi
			else
				say "The last 60 of $n lines of $SETUP_LOG (run ids without their process id$numbered):"
			fi
			say ""
			say "~~~"
			tail -60 "$SETUP_LOG" | LC_ALL=C awk '{ print }'
			say "~~~"
			fallback_next_line
		fi
	elif log_refused "$SETUP_LOG"; then # B13 round 49 ruling 240 (C3635, C3603, C3706): setup_report._installer_runs
		say "Install log not read: \$AGENTSYNC_SETUP_LOG $LOG_REFUSED_WHY."
	elif [ -e "$SETUP_LOG" ]; then # a FIFO or a folder (C3700)
		say "Install log at $SETUP_LOG: $NOT_A_REGULAR_FILE."
	else
		say "No install log at $SETUP_LOG."
	fi
	# the step-3 sync stops agentsync logged itself in this attempt, which install.log does not hold (B13 round 24
	# B95), one line each as the agentsync report's Items has them
	k="$(fallback_sync_stops)"
	if [ -n "$k" ]; then
		say ""
		say "Step-3 sync stops agentsync logged in sync-stops.log beside install.log during this attempt:"
		say ""
		STOP_LINK="$(lost_link_now)" STOP_KIND="$(lost_kind_now)"
		while read -r n p v o fl; do
			fallback_sync_stop_line "$n" "$p" "$v" "$o" "$fl"
		done <<<"$k"
		STOP_LINK="" STOP_KIND=""
	fi
	# and those logged after the attempt's end line, in a block of their own, as the agentsync report's D5
	# block (B13 round 26 E76): a line logged after the finish cannot have stopped the run, so no outcome reads
	# them, while the agent's line for one stayed in the attempt with no stop beside it
	k="$(fallback_sync_stops late)"
	if [ -n "$k" ]; then
		say ""
		say "Step-3 sync stops agentsync logged in sync-stops.log beside install.log after this attempt's end line (they do not change the outcome):"
		say ""
		# the latest attempt's late stops take the read now too, as setup_report._late_stops runs
		# _with_now_words over them (B13 round 30 ruling 44, C303); this block holds no earlier attempt's stop
		STOP_LINK="$(lost_link_now)" STOP_KIND="$(lost_kind_now)"
		while read -r n p v o fl; do
			fallback_sync_stop_line "$n" "$p" "$v" "$o" "$fl"
		done <<<"$k"
		STOP_LINK="" STOP_KIND=""
	fi
	say ""
	say "## Configuration"
	say ""
	if [ -f "$CONFIG" ]; then
		say "- config: $CONFIG (exists)"
		# Whether it loads is agentsync's to say (setup_report's "- loads: no: <error>"): a syntax-only check here
		# would read yes for a schema error. So the line says it was not checked and why, which the finish reads
		# as a case of its own, "unknown: ... was not checked" (since v21), not as its "loads: no" one: v22 keys
		# that one on "loads: no:", with the colon this line does not have, and reads this one first. The count
		# says it reads headers only (B13 round 12 N25, round 13 O44).
		say "- loads: not checked ($why)"
		# the inbox's state is config.inbox_state's to read, so the line says it was not checked and why, never a
		# guess from the disk, which called a link into a folder this account cannot search not a folder (B13
		# round 45 ruling 194, C2810)
		say "- inbox: not checked ($why)"
		# every spelling of the header the line readers read (SOURCE_HEADER_ERE, B13 round 47 C3249)
		say "- [[source]] table headers (not parsed): $(LC_ALL=C grep -c -E "$SOURCE_HEADER_ERE" "$CONFIG" 2>/dev/null || true)"
		say "$(source_excludes_line "$CONFIG")"
	elif [ -e "$CONFIG" ]; then
		# something there that is not a file (a folder, a fifo): setup_report's mark, `(exists)`, as its stat
		# reads it, and a `loads: no:` reason, which the finish reads as a config that does not load; no table
		# count, as a read of it reads nothing (B13 round 46 C3019)
		say "- config: $CONFIG (exists)"
		say "- loads: no: it is a folder or something else that is not a file"
	elif reach="$(LC_ALL=C /usr/bin/stat -L "$CONFIG" 2>&1 >/dev/null || :)" && case "$reach" in *': Permission denied') true ;; *) false ;; esac; then
		# a folder above it refuses this account a search: nobody can tell whether it is there, as
		# setup_report._path_reached words it (C3019), nor whether it loads, as setup_report._configuration
		# says it. stat's message is read as captured text, never through a pipe, which pipefail failed with
		# stat's exit 1, and its reason at the end, as a path may hold the same words (B13 round 47 C3335)
		say "- config: $CONFIG (not checked: this account cannot reach it: Permission denied)"
		say "- loads: not checked (this account cannot reach it)"
	else
		say "- config: $CONFIG (missing)" # nothing there, or a link to nothing, as stat reads it
	fi
	say ""
	say "## Doctor"
	say ""
	if [ -n "$DOCTOR_LOG" ] && [ -s "$DOCTOR_LOG" ]; then
		say "This run's agentsync doctor output:"
		say ""
		say "~~~"
		cat "$DOCTOR_LOG"
		say "~~~"
	else
		say "Not run ($why)."
	fi
	say ""
	say "## Status"
	say ""
	say "Not run ($why)."
	say ""
	say "## Background runs"
	say ""
	if [ "$SIMULATE" -eq 1 ]; then
		say "- launchd: simulated (AGENTSYNC_SIMULATE_LAUNCHD=1, a test seam: nothing was installed or started)"
	else
		# One line a job, each starting with its label, as setup_report._background writes them (B13 round 4 Q5).
		for l in "$POLL_LABEL" "$RECONCILE_LABEL"; do
			if [ -f "$HOME/Library/LaunchAgents/$l.plist" ]; then v="present"; else v="absent"; fi
			p="$(launchd_print "$l" || true)"
			if [ -z "$p" ]; then
				say "- $l: plist $v · loaded: no"
			elif launchd_foreign "$p"; then
				say "- $l: loaded, but the job belongs to another install (its plist or ProgramArguments are outside this home folder); its runs and exit codes are not this setup's result"
			else
				n="$(launchd_field "$p" "last exit code")"
				k="$(leading_int "$n")"
				n="state $(launchd_field "$p" state), runs $(launchd_field "$p" runs), last exit code ${n:-?}"
				[ -z "$k" ] || n="$n$(rc_aside "$k")"
				if [ "$v" = present ]; then
					say "- $l: plist present · loaded: $n"
				else
					# the full path, as every command this script prints; the backticks are escaped, so bash prints them
					say "- $l: loaded, but the plist is absent (removed without \`launchctl bootout\`; \`~/.local/bin/agentsync install-agent\` repairs it): $n"
				fi
			fi
		done
	fi
	say ""
	say "## Recent errors"
	say ""
	[ -z "$LAST_ERROR" ] || say "- $LAST_ERROR"
	if setup_log_read && LC_ALL=C grep -q 'result=failed' "$SETUP_LOG" 2>/dev/null; then
		say "- failed steps in the install log:"
		say ""
		say "~~~"
		LC_ALL=C grep 'result=failed' "$SETUP_LOG" | tail -10
		say "~~~"
	elif [ -z "$LAST_ERROR" ]; then
		say "None recorded."
	fi
	say ""
}
PRIVATE_ONLY="" # 1 once fallback_redaction says the shell report is for a private copy only
# sources.toml (CONFIG, when it is there) as setup_report._unloaded_config reads it: "unparsed" when tomllib
# raises TOMLDecodeError, UnicodeDecodeError or ValueError on its UTF-8 text, which makes the agentsync report
# private only, "loaded" when it parses, "unread" for an OSError (public, as there). Read through an interpreter
# this script resolves (the installed agentsync's, else a python3.11 or later uv already holds), under
# with_timeout, the verdict a fixed word it prints and its stderr never read. Only where no interpreter answers
# does the shape the awk readers need decide, never a blanket private only: "unparsed" for a `[` line that is not
# a whole header of bare keys, a source table's id or path line those readers do not read as a basic or literal
# string (an id that is a number or boolean aside, which tomllib reads and both reports drop: B13 round 47 ruling
# 207, C3244), or a
# line outside every multi-line value that is no key, header or comment, or a multi-line string or array still
# open at end of file (B13 round 46 ruling 199, C3084), or a whole key written twice in one table (`id`, `"id"`
# and `\'id\'` one key, a dotted path whole, the key set reset at every header: C3246); else "loaded" (B13 round 45 ruling 188, C2840 with
# C2915). Given "sources", an interpreter that answers loaded also prints a line "sources", then each [[source]]
# table tomllib reads as "n TAB id TAB path" (n its place among the tables, in config order), a string id only,
# a path that is no string printed empty, each TAB or LF in a path one space and a record dropped only for an
# id holding one (B13 round 47 ruling 207, C3243 with C3302: a dropped record left its id in clear), then a line
# "paths" and each table's path that is a non-blank string, whatever its id, one a line (C3244), written as
# UTF-8 whatever the locale: config_source_records reads it (B13 round 46 ruling 199, C3034 with C3083). The
# structural check accepts exactly the spellings that reader's awk reads with no interpreter: a bare, "source"
# or 'source' header, a bare or quoted id or path key, a basic or literal id or path, and no source key at the
# top level, as an inline array of tables is (C3034, C3056).
config_toml_state() {
	local py uv w
	[ -f "$CONFIG" ] || return 0
	for py in tool uv; do
		case "$py" in
		tool) py="$(tool_python)" ;;
		uv)
			uv="$(find_uv)"
			[ -n "$uv" ] || continue
			py="$(cd / && UV_PYTHON_DOWNLOADS=never with_timeout 10 "$uv" python find '>=3.11' 2>/dev/null)" || py=""
			;;
		esac
		[ -n "$py" ] && [ -x "$py" ] || continue
		w="$(with_timeout 10 "$py" -I -c 'import sys
try:
    import tomllib
except ImportError:
    sys.exit(0)
try:
    with open(sys.argv[1], encoding="utf-8") as f:
            d = tomllib.loads(f.read())
except (tomllib.TOMLDecodeError, UnicodeDecodeError, ValueError):
    print("unparsed")
except OSError:
    print("unread")
else:
    o = "loaded\n"
    if sys.argv[2:] == ["sources"]:
        o += "sources\n"
        s = d.get("source")
        ps = "paths\n"
        for n, t in enumerate(s if isinstance(s, list) else [], 1):
            i = t.get("id") if isinstance(t, dict) else None
            p = t.get("path") if isinstance(t, dict) else None
            p = p.replace("\t", " ").replace("\n", " ") if isinstance(p, str) else ""
            if isinstance(i, str) and i and not any(c in i for c in "\t\n"):
                o += str(n) + "\t" + i + "\t" + p + "\n"
            if p.strip():
                ps += p + "\n"
        o += ps
    sys.stdout.buffer.write(o.encode("utf-8", "surrogateescape"))' "$CONFIG" ${1:+"$1"} 2>/dev/null)" || w=""
		case "${w%%$'\n'*}" in unparsed | loaded | unread)
			printf '%s' "$w"
			return 0
			;;
		esac
	done
	LC_ALL=C awk '
		function unq(s) { gsub(/"([^"\\]|\\.)*"|\047[^\047]*\047/, "\"\"", s); return s }
		# a key as one whole form: its bare, basic or literal parts unquoted, the blanks around each dot dropped,
		# the full dotted path joined by \001, so id, "id" and \047id\047 are one key and a.b is not a.c (C3246)
		function keyform(t,    o, m) {
			o = ""
			while (match(t, /^[ \t]*([A-Za-z0-9_-]+|"[^"]*"|\047[^\047]*\047)[ \t]*/)) {
				m = substr(t, 1, RLENGTH); t = substr(t, RLENGTH + 1)
				sub(/^[ \t]+/, "", m); sub(/[ \t]+$/, "", m)
				if (m ~ /^["\047]/) m = substr(m, 2, length(m) - 2)
				o = o "\001" m
				if (substr(t, 1, 1) != ".") break
				t = substr(t, 2)
			}
			return o "\002" t
		}
		ml != "" { if (index($0, ml)) ml = ""; next }
		depth > 0 { s = unq($0); sub(/#.*/, "", s); depth += gsub(/\[/, "[", s) - gsub(/\]/, "]", s); next }
		{ sub(/\r$/, ""); s = $0; sub(/^[ \t]+/, "", s) }
		s == "" || substr(s, 1, 1) == "#" { next }
		substr(s, 1, 1) == "[" {
			k = "([A-Za-z0-9_-]+|\"[^\"]*\"|\047[^\047]*\047)" # a bare, basic or literal key part
			k = "[ \t]*" k "([ \t]*[.][ \t]*" k ")*[ \t]*"
			if (s !~ ("^\\[\\[" k "\\]\\][ \t]*(#.*)?$") && s !~ ("^\\[" k "\\][ \t]*(#.*)?$")) bad = 1
			src = (s ~ /^\[\[[ \t]*(source|"source"|\047source\047)[ \t]*\]\]/)
			hdr = 1
			split("", seen) # each table, each [[source]] too, starts a key set of its own (C3246)
			next
		}
		!index(s, "=") { bad = 1; next }
		!hdr && s ~ /^(source|"source"|\047source\047)[ \t]*[.=]/ { bad = 1; next } # sources the id reader never reads
		# a whole key written twice in one table, which tomllib refuses (B13 round 47 ruling 207, C3246)
		{ k = keyform(substr(s, 1, index(s, "=") - 1)); if (k in seen) bad = 1; seen[k] = 1 }
		src && s ~ /^["\047]?(id|path)["\047]?[ \t]*=/ {
			if (s ~ /^(id|"id"|\047id\047)[ \t]*=[ \t]*("[^"\\]*"|\047[^\047]*\047)[ \t]*(#.*)?$/) next
			# a number or boolean id, which tomllib reads and both reports drop as no string (C3244)
			if (s ~ /^(id|"id"|\047id\047)[ \t]*=[ \t]*([+-]?[0-9][0-9_]*([.][0-9_]+)?([eE][+-]?[0-9_]+)?|true|false)[ \t]*(#.*)?$/) next
			if (s ~ /^(path|"path"|\047path\047)[ \t]*=[ \t]*("([^"\\]|\\.)*"|\047[^\047]*\047)[ \t]*(#.*)?$/) next
			bad = 1; next
		}
		{
			v = substr(s, index(s, "=") + 1); sub(/^[ \t]+/, "", v)
			q = substr(v, 1, 3)
			if ((q == "\"\"\"" || q == "\047\047\047") && !index(substr(v, 4), q)) { ml = q; next }
			v = unq(v); sub(/#.*/, "", v)
			depth = gsub(/\[/, "[", v) - gsub(/\]/, "]", v)
		}
		END { print ((bad || ml != "" || depth > 0) ? "unparsed" : "loaded") }' "$CONFIG" 2>/dev/null || true
}
# The configured sources the id registry in redaction_pairs reads, as "n TAB id TAB path", one a line: the
# interpreter's tomllib table when config_toml_state answers loaded through one, so every spelling tomllib reads
# is read as the agentsync report reads it (B13 round 46 ruling 199, C3034 with C3083); else an awk over the
# lines, which reads a bare, "source" or 'source' header and a bare or quoted id or path key, a basic value to
# its closing quote, a path decoded by TOML_BASIC_AWK as config_path_values decodes it (B13 round 47 ruling 207,
# C3303: the refused-path loop registered it escaped) and an id as written, and a literal one raw (C3056), a comment after either, the spellings
# config_toml_state's structural check accepts, the first id and the first path of each table, as
# setup_report._scanned_sources (B13 round 47 ruling 207, C3246: the last id won, the first printed in clear). Its first argument, when given, is config_toml_state's sources
# output, which the caller has read already. Given a second word paths, the path of every [[source]] table that
# holds one, whatever its id (none, a number, one no source id), one a line and nothing else, as
# setup_report._unloaded_config and _scanned_sources keep a path-only table: the refused-path loop alone reads it,
# so the ~name path of an id-less table is cut in both reports (B13 round 47 ruling 207, C3244; makes worse True
# for id-less records, whose empty id field an IFS=TAB read collapses, taking the path for the id and shifting
# every later <source-N>). The id records and their two id loops are unchanged.
config_source_records() {
	local t
	[ -f "$CONFIG" ] || return 0
	t="${1-$(config_toml_state sources)}"
	case "$t" in
	loaded$'\n'sources | loaded$'\n'sources$'\n'*)
		t="${t#loaded$'\n'sources}"
		# the id records, then a line "paths" and the paths (a record starts with its number, never "paths")
		if [ "${2-}" = paths ]; then
			case "$t" in *$'\n'paths$'\n'*) printf '%s\n' "${t#*$'\n'paths$'\n'}" ;; esac
		else
			t="${t%%$'\n'paths*}"
			[ -z "$t" ] || printf '%s\n' "${t#$'\n'}"
		fi
		return 0
		;;
	esac
	M="${2-}" LC_ALL=C awk "$TOML_BASIC_AWK"'
		function flush() {
			if (inside && ENVIRON["M"] == "paths") { if (path != "") print path }
			else if (inside && id != "") print n "\t" id "\t" path
			id = ""; path = ""; hid = 0; hpath = 0
		}
		# the literal (raw) or basic value of a key line, a basic one decoded by tbasic when DEC is set (a path:
		# C3303), else as written (an id, whose form admits no backslash)
		function val(line, dec,    v, q) {
			v = line; sub(/^[^=]*=[[:space:]]*/, "", v); q = substr(v, 1, 1)
			if (q == "\047") { v = substr(v, 2); sub(/\047.*$/, "", v); return v }
			if (q == "\"" && match(v, /^"([^"\\]|\\.)*"/)) { v = substr(v, 2, RLENGTH - 2); return dec ? tbasic(v) : v }
			return ""
		}
		{ sub(/\r$/, "") }
		/^[[:space:]]*\[/ {
			flush()
			inside = ($0 ~ /^[[:space:]]*\[\[[[:space:]]*(source|"source"|\047source\047)[[:space:]]*\]\]/)
			if (inside) n++
			next
		}
		# the first id and the first path of a table count, as setup_report._scanned_sources reads them (C3246)
		inside && !hid && /^[[:space:]]*(id|"id"|\047id\047)[[:space:]]*=[[:space:]]*["\047]/ { hid = 1; id = val($0); next }
		inside && !hpath && /^[[:space:]]*(path|"path"|\047path\047)[[:space:]]*=[[:space:]]*["\047]/ { hpath = 1; path = val($0, 1); next }
		END { flush() }' "$CONFIG" 2>/dev/null || true
}
# B13 round 48 ruling 217 (C3471; privacy): the folder the manifest records as the root of each source it still
# holds rows for that sources.toml no longer configures (meta scope_root:<id>, "<run>:<path>"), one a line, as
# setup_report._unconfigured_roots reads them for the agentsync report, so a vanished source's folder is cut when
# no doctor log or install.out names it. Its arguments are the configured ids, each a word. Read by
# /usr/bin/sqlite3 under MANIFEST_RO_PY's rule, so no agentsync and no Python is needed and no -wal or -shm is
# made: a -journal, or both a -wal and a -shm, a plain mode=ro open; no -wal or an empty one and no -shm,
# immutable=1, read only when the manifest's and its -wal's sizes and times are the same after as before; a -wal
# with frames and no -shm, which any open makes, never read. Each value through hex(), so no byte of a path ends
# a row early; a path holding a line break is none, as the line-read loop that registers them reads one a line.
manifest_vanished_roots() { # CONFIGURED-ID...
	local k v state="" db real n uri before after rows
	[ -x /usr/bin/sqlite3 ] || return 0
	if [ -f "$CONFIG" ]; then
		while IFS=$'\t' read -r k v; do
			[ "$k" != state_dir ] || [ -n "$state" ] || state="$(py_strip "$v")"
		done < <(agentsync_dir_values)
	fi
	state="${state:-$HOME/Library/Application Support/agentsync}"
	case "$state" in \~) state="$HOME" ;; \~/*) state="$HOME/${state#\~/}" ;; esac
	db="$state/manifest.sqlite" real="$db" n=0
	[ -f "$db" ] && [ -r "$db" ] || return 0
	while [ -L "$real" ] && [ "$n" -lt 40 ]; do # os.path.realpath, as manifest_ro_uri reads the files beside it
		k="$(readlink "$real" 2>/dev/null)" || return 0
		case "$k" in /*) real="$k" ;; *) real="${real%/*}/$k" ;; esac
		n=$((n + 1))
	done
	uri="file:$(printf '%s' "$db" | LC_ALL=C awk 'BEGIN { for (i = 0; i < 256; i++) ord[sprintf("%c", i)] = i }
		{ s = $0; out = ""
		  for (i = 1; i <= length(s); i++) { c = substr(s, i, 1); out = out (c ~ /[A-Za-z0-9._~\/-]/ ? c : sprintf("%%%02X", ord[c])) }
		  printf "%s", out }')?mode=ro"
	if [ -e "$real-journal" ] || [ -L "$real-journal" ] || { { [ -e "$real-wal" ] || [ -L "$real-wal" ]; } && { [ -e "$real-shm" ] || [ -L "$real-shm" ]; }; }; then
		before=""
	elif [ -L "$real-wal" ] || { [ -e "$real-wal" ] && { [ ! -f "$real-wal" ] || [ -s "$real-wal" ]; }; }; then
		return 0
	else
		uri="$uri&immutable=1"
		before="$(LC_ALL=C stat -f '%z %Fm' "$real" "$real-wal" 2>&1)"
	fi
	rows="$(with_timeout 5 /usr/bin/sqlite3 -init /dev/null -batch -noheader -readonly "$uri" \
		"SELECT hex(substr(key, 12)), hex(value) FROM meta WHERE key LIKE 'scope_root:%' AND substr(key, 12) IN (SELECT DISTINCT source_id FROM items)" 2>/dev/null)" || return 0
	if [ -n "$before" ]; then
		after="$(LC_ALL=C stat -f '%z %Fm' "$real" "$real-wal" 2>&1)"
		[ "$after" = "$before" ] || return 0
	fi
	printf '%s\n' "$rows" | IDS=" $* " LC_ALL=C awk -F'|' '
		function unhex(h,    out, i) {
			out = ""
			for (i = 1; i < length(h); i += 2) out = out sprintf("%c", index("0123456789ABCDEF", substr(h, i, 1)) * 16 + index("0123456789ABCDEF", substr(h, i + 1, 1)) - 17)
			return out
		}
		NF == 2 {
			id = unhex($1); v = unhex($2)
			if (index(ENVIRON["IDS"], " " id " ")) next
			if (!(i = index(v, ":"))) next
			v = substr(v, i + 1)
			if (v != "" && v !~ /[\n\r]/) print v
		}' 2>/dev/null || true
}
# The shell report's Redaction section: fixed text, written after redact_stream (as the issue link is), so no
# value can replace a word of it ("the login name" with a folder named "name").
# The placeholder kinds the redacted body (file $1) shows, as the Python report's "Placeholders used:" line
# reads its replacements: " ~ <kind> ... ", with each numbered kind as its stem and "[0-9]". A pair is not the
# test, since the $'...' stage, scrub_exclude_lists and this script's own run commands write placeholders with
# none (B13 round 10 L1). ~ always: the body writes ~/ paths of its own. Read before the legend is written, so
# its own words never count.
legend_kinds() { # BODY
	local used=" ~ " k
	for k in '<tmp>' '<user>' '<name>' '<org-[0-9]' '<link-[0-9]' '<mdmhost>' '<proxy-[0-9]' '<library-[0-9]' '<folder-[0-9]' '<source-[0-9]' '<path>' '<label>' '<remote>' '<value>'; do
		! LC_ALL=C grep -q -- "$k" "$1" 2>/dev/null || used+="$k "
	done
	printf '%s' "$used"
}
# One legend item, wrapped at 115 columns and continued on lines indented by two spaces (B13 round 9 K3, K15).
say_item() { # TEXT
	printf '%s\n' "$1" | LC_ALL=C awk '{
		n = split($0, w, " "); line = ""
		for (i = 1; i <= n; i++) {
			if (line != "" && length(line) + 1 + length(w[i]) > 115) { print line; line = "  " w[i] }
			else line = (line == "" ? w[i] : line " " w[i])
		}
		if (line != "") print line
	}'
}
fallback_redaction() { # [FILLED: the form fields the link fills, as the Send it line names them] [USED: legend_kinds] [BODY]
	local used="${2:-}" folder_item in_list="" whole="" skip_generic="" skip_agent="" proj="" v p fl
	local low org_item apps="" heads e email="" inword="" inword_ex="" ag="one made of coding-agent product words (Copilot, GitHub Copilot)"
	[ -n "$used" ] || used=" ~ <tmp> <user> <name> <org-[0-9] <link-[0-9] <mdmhost> <proxy-[0-9] <library-[0-9] <folder-[0-9] <source-[0-9] <path> <label> <remote> <value> "
	local pairs generic=" " shown lib_short="" ls_file
	# the <library-N> a two-letter word that is no library landed on (redaction_pairs' lib_short_mark): there
	# the two-letter rule holds as for a folder; for the library alone it never does (B13 round 44 C2670)
	ls_file="$(tmp_make)"
	pairs="$(LIB_SHORT_FILE="$ls_file" redaction_pairs 2>/dev/null)" || {
		rm -f "$ls_file"
		redact_failed
		return 1
	}
	lib_short="$(cat "$ls_file" 2>/dev/null || true)"
	rm -f "$ls_file"
	lib_short_has() { case $'\n'"$lib_short"$'\n' in *$'\n'"$1"$'\n'*) return 0 ;; esac; return 1; }
	# The <folder-N> item's clauses, each only where the report shows what it explains (B13 round 11 M3, as
	# round 10 L1 for the items): step 1's list where one of its folders was registered; the whole-word rule
	# where a configured name every drive has (a pair of flag w) has its placeholder in the body; the list-only
	# rule where a name step 1's list alone gave, and folder_parts skipped, is in the body as a whole word; the
	# project-folder clause where a folder outside CloudStorage (folder_value's pairs, flag i, or f with its
	# project_mark) has its placeholder in the body (B13 round 19 W5, W22).
	if [ -n "${3:-}" ]; then
		# the agent's own name is no folder: every whole-word copy of an Agent: header's value is left out of
		# the list-only test (B13 round 13 O10), as setup_report._without_agents, longest first, so a name
		# inside another ("Copilot" in "GitHub Copilot") leaves no part of it (B13 round 14 Q49); read through
		# a here-string, since a grep -q at a pipe's end can fail the pipe under pipefail
		local unagent
		unagent="$(LC_ALL=C awk '
			function strip(s, v,    out, k, b, e) {
				out = ""
				while ((k = index(s, v)) > 0) {
					b = k > 1 ? substr(s, k - 1, 1) : substr(out, length(out), 1)
					e = substr(s, k + length(v), 1)
					if (b !~ /[A-Za-z0-9_]/ && e !~ /[A-Za-z0-9_]/) out = out substr(s, 1, k - 1) " "
					else out = out substr(s, 1, k - 1 + length(v))
					s = substr(s, k + length(v))
				}
				return out s
			}
			NR == FNR {
				if (match($0, /^[[:space:]>*-]*([0-9]+[[:space:]]+)?[Aa][Gg][Ee][Nn][Tt]:[[:space:]]*/)) {
					v = substr($0, RLENGTH + 1); sub(/[[:space:]]+$/, "", v)
					if (v != "" && !(v in seen)) { seen[v] = 1; a[++n] = v }
				}
				next
			}
			!sorted {
				for (i = 2; i <= n; i++) { x = a[i]; for (j = i - 1; j > 0 && length(a[j]) < length(x); j--) a[j + 1] = a[j]; a[j + 1] = x }
				sorted = 1
			}
			{ line = $0; for (i = 1; i <= n; i++) line = strip(line, a[i]); print line }
		' "$3" "$3" 2>/dev/null || true)"
		while IFS=$'\t' read -r fl v; do
			case "$fl" in
			keep) in_list=1 ;;
			# which kind of skipped name, as folder_parts checks them: a name every drive has first (B13 round 12
			# N45), so the clause gives no Copilot example for a quoted Documents, nor Documents for a Copilot
			skip)
				if LC_ALL=C grep -qiwF -- "$v" <<<"$unagent"; then
					if generic_folder "$v"; then skip_generic=1; else skip_agent=1; fi
				fi
				;;
			esac
		done <<<"$(listed_folder_names 2>/dev/null)" # under $(), where bash 3.2 clears -e (C2877)
		while IFS=$'\t' read -r v p fl; do
			case "$p" in
			"<folder-"*)
				# a configured project folder's fuzzy pair (flag f) by its mark (project_mark, C3289)
				if [ "$fl" = i ] || { [ "$fl" = f ] && lib_short_has "project"$'\t'"$p"; }; then
					! LC_ALL=C grep -qF -- "$p" "$3" 2>/dev/null || proj=1
					continue
				fi
				if [ "$fl" != w ] || ! generic_folder "$v"; then continue; fi
				! LC_ALL=C grep -qF -- "$p" "$3" 2>/dev/null || whole=1
				;;
			# an account's email address is an <org-N> pair too: the <org-N> item names it where one is shown
			"<org-"*) case "$v" in *@*) ! LC_ALL=C grep -qF -- "$p" "$3" 2>/dev/null || email=1 ;; esac ;;
			esac
		done <<<"$pairs"
		# The <org-N> item's example is the app the body shows before one, and it says where one stands inside a
		# longer word (FUZZY=o cuts it out at a CamelCase, digit or capital boundary: <org-1>Drive), each only
		# where the body shows it (B13 round 12 N16, M3's rule). Not "-<org-1>", "<org-1>.sharepoint.com" or
		# "<org-1>-my". Only an app's name counts, as setup_report's app heads (_CONTEXT_HEADS and this Mac's
		# CloudStorage entries), after no letter or digit: a quoted "sales-Contoso" is no app (B13 round 13 O45).
		heads="OneDrive|GoogleDrive|SharedLibraries|Dropbox|Box|Egnyte"
		for e in "$HOME/Library/CloudStorage"/*-*; do
			e="${e##*/}"
			e="${e%%-*}"
			case "$e" in "" | *[!A-Za-z]*) ;; *) heads="$heads|$e" ;; esac
		done
		apps="$(LC_ALL=C grep -oE "(^|[^A-Za-z0-9])($heads)(-SharedLibraries)?-<org-[0-9]+>" "$3" 2>/dev/null |
			LC_ALL=C sed -E 's/^[^A-Za-z]//; s/-<org-[0-9]+>$/-<org-N>/' | LC_ALL=C sort -u | LC_ALL=C awk 'NR <= 2' |
			LC_ALL=C paste -sd ',' - | LC_ALL=C sed 's/,/, /g')"
		# the in-word example is a whole word the body shows, by the detector's pattern, so the two agree; a
		# word over 32 bytes (a hash, a run-together path piece) is no example (B13 round 14 Q5)
		! LC_ALL=C grep -qE '[A-Za-z0-9]<org-[0-9]+>|<org-[0-9]+>[A-Za-z0-9]' "$3" 2>/dev/null || inword=1
		[ -z "$inword" ] || inword_ex="$(LC_ALL=C grep -oE '[A-Za-z0-9]+<org-[0-9]+>[A-Za-z0-9]*|<org-[0-9]+>[A-Za-z0-9]+' "$3" 2>/dev/null |
			LC_ALL=C awk 'length($0) <= 32' | LC_ALL=C sort -u | LC_ALL=C awk 'NR == 1')"
	else # no body to read: every clause, as before
		in_list=1 whole=1 skip_generic=1 skip_agent=1 email=1 inword=1 proj=1 apps="OneDrive-<org-N>, Dropbox-<org-N>"
		inword_ex="<org-1>Drive"
	fi
	org_item="- <org-N>: the organization or team after the app's name in a CloudStorage folder (${apps:-OneDrive-<org-N>})"
	[ -z "$email" ] || org_item+=", and an account's email address"
	[ -z "$inword" ] || org_item+=", also where it stands inside a longer word${inword_ex:+ (such as $inword_ex)}"
	folder_item="- <folder-N>: the names of the folders under CloudStorage that --source-local, sources.toml"
	if [ -n "$in_list" ]; then
		folder_item+=", install.log or step 1's folder list in install.out name"
	else
		folder_item+=" or install.log name"
	fi
	# what project_values registers, in words a reader can apply (B13 round 20 X6, X23): the path from its first
	# folder that is not a common container, that folder alone, the whole path outside home; never a later part.
	# own_folder_values registers agentsync's own moved folders so too (B13 round 23 A41)
	[ -z "$proj" ] || folder_item+="; also a folder outside CloudStorage that sources.toml names (a source's, or agentsync's own state, docs, cache or log folder where it moves one), or that doctor's fix adds a removed source back from: inside the home folder, its path from the first folder that is not a common container (such as Projects, Documents or a dot folder) down, and that folder's name on its own (in ~/Projects/Harborview/notes, both \"Harborview/notes\" and \"Harborview\"); outside the home folder, its whole path; each as a whole word in any letter case, a name on its own also with any blanks or separators between its words, or none where a capital starts one (Harbor View, harbor-view, HarborView); a later folder's name on its own, such as notes, is not replaced"
	[ -z "$whole" ] || folder_item+="; a name every OneDrive or Google Drive has, such as Documents, only where it stands as a whole word"
	if [ -n "$whole" ]; then
		if [ -n "$skip_generic" ] && [ -n "$skip_agent" ]; then
			folder_item+=", and neither such a name nor $ag where only step 1's list names it"
		elif [ -n "$skip_generic" ]; then
			folder_item+=", and not such a name where only step 1's list names it"
		elif [ -n "$skip_agent" ]; then
			folder_item+=", and not $ag where only step 1's list names it"
		fi
	elif [ -n "$skip_generic" ] && [ -n "$skip_agent" ]; then
		folder_item+="; not a name every OneDrive or Google Drive has, such as Documents, nor $ag, where only step 1's list names it"
	elif [ -n "$skip_generic" ]; then
		folder_item+="; not a name every OneDrive or Google Drive has, such as Documents, where only step 1's list names it"
	elif [ -n "$skip_agent" ]; then
		folder_item+="; not $ag, where only step 1's list names it"
	fi
	# a configured product-word name kept in the agent's name (agent_protect), as the agentsync report's legend
	# says it (B13 round 19 W17; round 20 X40, X81)
	[ -z "${AGENT_KEPT:-}" ] || folder_item+="; a configured one's coding-agent product word stays as written in the agent's name"
	# numbers are given to names the body need not show (folder_value numbers a project path and its first
	# part), as setup_report._LEGEND["folder"] says (B13 round 20 X22)
	folder_item+="; a number can be missing (one given to a name this report does not show)"
	say "## Redaction"
	say ""
	# One placeholder kind a list item, continued on lines indented by two spaces; no blank line inside, so the
	# legend stays one block that ends on the "Read the report" line (B13 round 9 K3, K15).
	say "Placeholders used, one kind per item:"
	say "- ~: the home path"
	case "$used" in *" <tmp> "*) say "- <tmp>: this account's temporary folder (\$TMPDIR)" ;; esac
	case "$used" in *" <user> "*) say "- <user>: the login name" ;; esac
	case "$used" in *" <name> "*) say "- <name>: the full name and its joined forms" ;; esac
	case "$used" in *" <org-[0-9] "*) say_item "$org_item" ;; esac
	case "$used" in *" <link-[0-9] "*) say "- <link-N>: a symlink's own name in ~/Library/CloudStorage (not an organization)" ;; esac
	case "$used" in *" <mdmhost> "*) say "- <mdmhost>: the MDM server's host" ;; esac
	# numbered as in agentsync's own report (B13 round 8 J78), so a number the other report gave can be missing
	# here: the shell names an environment proxy only by its variable (B13 round 10 L3). A remote's path is
	# replaced whole when a word in it is no generic one, as a rewrite's is (B13 round 23 A25)
	case "$used" in *" <proxy-[0-9] "*)
		say "- <proxy-N>: proxy hosts (a host that is only a common word, such as proxy or wpad, is replaced only where a"
		say "  URL or host:port names it), a git URL rewrite's host and its company-named path (insteadOf; github.com"
		say "  kept) and the system PAC URL after its scheme; numbered as in agentsync's own report, so a number can be"
		say "  missing here (an environment proxy this report names only by its variable keeps its number); also a host"
		say "  a friction line's resolver error names, or a git remote's host and its company-named path (neither need"
		say "  be a proxy)"
		;;
	esac
	# a SharePoint library, numbered apart from the folders as setup_report._LEGEND["library"] (B13 round 43 C2471)
	case "$used" in *" <library-[0-9] "*)
		say_item "- <library-N>: a SharePoint library, the folder right under a OneDrive-SharedLibraries-<org-N> folder in CloudStorage; numbered apart from the folders, as agentsync's own report numbers it"
		;;
	esac
	case "$used" in *" <folder-[0-9] "*) say_item "$folder_item" ;; esac
	case "$used" in *" <source-[0-9] "*)
		say "- <source-N>: a configured source id, or its folder's <folder-N> where it is that name in slug form; one of"
		say "  agentsync's own words, such as docs or inbox, only for a cloud folder; also the id of a source still mirrored"
		# and a hold's scope no source names, which redaction_pairs registers as a source id (B13 round 30 C386;
		# round 31 ruling 56: C501 with C534, C566, lane RA's clause)
		say "  whose [[source]] block is gone, as doctor's config.vanished_sources line and the sync's refusal quote it;"
		say "  also a hold's scope that no source names, as status's HOLD: line and the lost-hold FAIL print it; a number"
		say "  can be missing"
		;;
	esac
	case "$used" in *" <path> "*)
		# a configured ~/ or absolute argument is matched by its configured folders, as the body shows it (B13 round
		# 21 Y8); any other is cut to <path>, as the Python report cuts it (round 22 Z2, Z13, Z29, Z42, Z77)
		# and an added source's typed folder, cut as the argument is (B13 round 31 ruling 49: C529, lane RA's words);
		# a path in another home, foreign_home_cut's (B13 round 34 ruling 91, C822), with the limit lane RA's legend
		# words (B13 round 35 ruling 102, C946), the provider folder in any case and C1069's stops in its words too
		# (B13 round 37 ruling 120, C1285, C1203)
		say "- <path>: a relative --source-local argument in install.log (which records no working directory) whose first"
		say "  part is not a CloudStorage entry, or a ~/ or absolute one outside CloudStorage that names no configured folder,"
		say "  there or as an added source's typed folder (never agentsync's own ~/agent-context/inbox), cut at its first part"
		say "  that is not a fixed macOS folder or one every home or drive has; one under CloudStorage that names no configured"
		say "  folder, a refused one among them, kept only to its provider folder"
		say "  (~/Library/CloudStorage/OneDrive-<org-N>/<path>, cut whole when the report numbers no organization for that"
		say "  folder); a path in another home (/Users/ and any folder but Shared or this login's), cut whole to /Users/<path>"
		say "  (/Volumes/<path> behind a volume, the prefixes in any case; in both reports, an unquoted path keeps its tail"
		say "  after the first quote, backtick, bracket, comma or"
		say "  semicolon, a provider folder's name, in any case, running past a bracket, comma or semicolon to the next / but"
		say "  stopping at a quote, a backtick, \"):\" or \", stored as \", and after a blank from the first word that holds no / or"
		say "  holds =, or that is an option, a URL, a path of its own or a number like 3/14; a blank right after this home ends"
		# a ~login path, foreign_home_cut's too, in lane RA's words (B13 round 47 ruling 207, C3224)
		say "  it, so another home named as this one and a blank keeps what follows); a path written as ~ and another account's"
		say "  login, cut whole to ~<user>/<path> (~<user> with no folder after it) as a /Users/ path is; and every word bash or"
		say "  doctor's fix wrote in its dollar-quote form (\$'...'), cut whole, so doctor's fix reads open ~/<path> in Finder"
		say "  once, which install.log uses for a name with a tab or another control character, a curly apostrophe, an en"
		say "  dash, a decomposed accent or many precomposed ones, such as É, ß, í or ł, and under the C locale for any accent"
		# ruling 138's one divergence, named where the cut is described (B13 round 40, C1801 with C1857)
		say "  (any character outside ASCII); one right after --source-local, --source-local= or add-source is cut whole here,"
		# ruling 142's forms, each head's rule for any path (B13 round 41 C2033's shell clauses; every pinned one kept)
		say "  where the agentsync report shows it decoded in double quotes and cut by its argument's rule. In both reports, a"
		say "  --source-local word under a kept provider folder reads ~/Library/CloudStorage/<Provider>-<org-N>/<path> unless"
		say "  every later part is fixed, generic, a home folder or a configured folder's placeholder; an add-source word,"
		say "  every placeholder kept, is cut at its first unknown part, wherever it lives; a bare word after either with no"
		say "  /, \\ or quote is prose and kept; the folder after --cwd or --cwd= on install.out's run header, after \"--cwd is"
		say "  not a folder this run can enter: \" and after debug: cwd is cut as a path is (the word --cwd kept), and so are a"
		say "  debug: source path under that cwd and every config path but ~/agent-context/sources.toml, wherever it shows; on"
		say "  any line, a ~/Library/CloudStorage/<App>-<word> folder the report numbers no organization for reads"
		say "  ~/Library/CloudStorage/<path>, never numbered, its trailing )]}.,;: kept; a relative --source-local word on"
		# ruling 148's second kept divergence, declared in both legends (B13 round 42 C2265; round 43 C2437)
		say "  install.log's run header naming no CloudStorage folder is cut whole here, where the agentsync report shows it"
		say "  with its ./ or ../ head and cuts it from its first unknown part"
		;;
	esac
	# as setup_report._LEGEND words them (B13 round 16 T3, round 17 U93)
	case "$used" in *" <label> "*) say "- <label>: a label id or name a policy error quotes" ;; esac
	case "$used" in *" <remote> "*) say "- <remote>: a remote URL, or a URL prefix, that a [governance] error or check quotes" ;; esac
	# a hold's reason and owner are <value> here too, whole and line by line (hold_values, B13 round 24 B51; round 25
	# D31: the line named only the [governance] error)
	case "$used" in *" <value> "*) say "- <value>: any other value a [governance] error quotes, or a hold's reason or owner, whole or one line of it" ;; esac
	say "Read the report before sending it: anything else confidential is yours to remove."
	# A one-word folder or organisation pair that is a word the report prints: its placeholder in the report's own
	# text reads back as the word, so the report is for a private copy only (setup_report's F92, B13 round 5; an
	# organisation since G46 registers bare whatever is not context_org_word). The send advice is one "Send it: "
	# line in either case, as the agentsync report's, which a stopped copy's report drops whole (B13 round 6
	# G50; round 7 H4: the report that may be sent had none, and ended on a bare link).
	# A name every OneDrive or Google Drive has (Documents) reads back as nothing private (B13 round 6 G48), and
	# so does whatever else shares its placeholder: its source id, which is that name in slug form (G8 gave
	# the id "downloads" the folder's <folder-N>, and the id is a word this report prints; round 7 H39, H57).
	# The folder's own name decides for the placeholder, in whatever order the pairs come. A name made of
	# coding-agent product words only (Copilot) reads back as a product's, which the agent's name prints anyway:
	# by rule, as setup_report's word_named_shown reads it, not by a word this script happens not to print (B13
	# round 21 Y7, Y72: the two reports disagreed on a configured Copilot folder).
	while IFS=$'\t' read -r v p _; do
		case "$p" in "<folder-"* | "<library-"*) if generic_folder "$v" || agent_words_name "$v"; then generic+="$p "; fi ;; esac
	done <<<"$pairs"
	# A folder's name that safe_text prints as one other word, 2 letters or more (a zero-width space before Status):
	# add_forms registers no pair for that spelling, so where the CLI prints it, it reads as the word; a generic
	# folder or product word reads back as nothing private and leaves the report public, checked first, any other
	# report word makes it private only, as setup_report._alias_escaped's stripped_word_named. Decided here, in
	# this loop over the pairs, since a flag set in the redaction_pairs subshell never reaches it (B13 round 39
	# C1627 with C1671 and C1681, C1635).
	while IFS=$'\t' read -r v p _; do
		# a source id by its key without `-`, the one separator an id holds, as id_pairs reads it (C2434); a
		# SharePoint library as a folder, but for the two-letter-word rule, which setup_report never applies to
		# a library (B13 round 43 C2471: a library named like a report word left the shell report public)
		case "$p" in "<folder-"* | "<library-"* | "<org-"*) ;; "<source-"*) v="${v//-/}" && [ "${#v}" -eq 2 ] || continue ;; *) continue ;; esac
		case "$v" in
		"") continue ;;
		*[!A-Za-z]*)
			case "$p" in "<folder-"* | "<library-"*) ;; *) continue ;; esac
			shown="$(safe_shown "$v")"
			[ "$shown" != "$v" ] && [ "${#shown}" -ge 2 ] || continue
			case "$shown" in *[!A-Za-z]*) continue ;; esac
			if generic_folder "$shown" || agent_words_name "$shown"; then continue; fi
			low="$(printf '%s' "$shown" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
			;;
		*)
			case "$generic" in *" $p "*) continue ;; esac
			low="$(printf '%s' "$v" | LC_ALL=C tr '[:upper:]' '[:lower:]')"
			;;
		esac
		# a two-letter folder part or source id that is a two-letter word, where its placeholder is shown (C2071)
		report_word "$low" || output_word "$low" || {
			[ "${#low}" -eq 2 ] && case "$p" in "<org-"*) false ;; "<library-"*) lib_short_has "$p" ;; esac && two_letter_word "$low" &&
				[ -n "${3:-}" ] && LC_ALL=C grep -qF -- "$p" "$3" 2>/dev/null
		} || continue
		say "Private only: one of your folder or organization names is also a word this report prints, so where its"
		say "placeholder stands in the report's own text it can be read back."
		PRIVATE_ONLY=1 # the report then ends with no issue link (the caller's subshell reads it)
		break
	done <<<"$pairs"
	# and a one-word hold reason or owner that is such a word, where the body cut it (redact_stream's flag h,
	# HOLD_WORD_SHOWN, the count of distinct words cut), as the agentsync report says it (B13 round 25 D80), in
	# the plural at two or more words (B13 round 30 C339, as C133 made the agentsync report's)
	if [ "${HOLD_WORD_SHOWN:-0}" -ge 2 ] 2>/dev/null; then
		say "Private only: hold reasons or owners are also words this report prints, so where <value> stands in the"
		say "report's own text they can be read back."
		PRIVATE_ONLY=1
	elif [ -n "${HOLD_WORD_SHOWN:-}" ]; then
		say "Private only: a hold's reason or owner is also a word this report prints, so where <value> stands in the"
		say "report's own text it can be read back."
		PRIVATE_ONLY=1
	fi
	# a CloudStorage listing that did not finish, with no folder list of step 1 in install.out in its place, as
	# the agentsync report's listing_unread says it (B13 round 8 J69; round 44 ruling 172, C2669), after the
	# hold line, as the agentsync report orders them: word-name, hold, listing, config (B13 round 45 C2850)
	if [ "$(cloud_listed | LC_ALL=C sed -n 1p)" = unread ] && [ -z "$(listed_folder_lines)" ]; then
		say "Private only: the listing of ~/Library/CloudStorage for redaction did not finish and install.out holds"
		say "no folder list of step 1, so a folder name may show in clear."
		PRIVATE_ONLY=1
	fi
	# B13 round 48 ruling 218 (C3401; privacy): while decision c0777e12a523 is open the shell decodes no listed
	# name, so a folder step 1 listed escaped that no CloudStorage folder now spells is cut only as listed; a
	# shell-only line, the divergence the ruling-142 strict xfail holds
	if listed_escaped_gone; then
		say "Private only: a folder step 1 listed with an escaped character is no longer in ~/Library/CloudStorage,"
		say "and this report cannot read its name back, so the name may show in clear."
		PRIVATE_ONLY=1
	fi
	# a sources.toml that does not parse, in setup_report.py's sentence word for word: the agentsync report's
	# config_unparsed, so both reach one verdict (B13 round 45 ruling 188, C2840 with C2915)
	if [ "$(config_toml_state)" = unparsed ]; then
		say "Private only: sources.toml does not load and is not readable as TOML, so a source id or folder it names may show in clear."
		PRIVATE_ONLY=1
	fi
	[ -z "$PRIVATE_ONLY" ] ||
		say "Send it: privately (docs/deploy/setup-feedback.md in the agentsync repository), never as a public issue. Nothing is sent automatically."
	# One line that starts at column 0, in the agentsync report's words: for a link that fills no field, or
	# for the fields it fills (H24).
	[ -n "$PRIVATE_ONLY" ] || {
		v='a blank "Setup report" issue form'
		[ -z "${1:-}" ] || v="a new \"Setup report\" issue with the $1 field$([ "$1" = "Run type" ] || printf s) filled in (nothing else)"
		say ""
		say "Send it: the link on the last line opens $v; paste this report into its Setup report field, or send it privately (docs/deploy/setup-feedback.md in the agentsync repository). Nothing is sent automatically."
	}
}
# VALUE percent-encoded as urllib.parse.quote does it (every byte but A-Z a-z 0-9 _ . - ~ /), byte by byte.
url_quote() {
	printf '%s' "$1" | LC_ALL=C od -An -v -tx1 | LC_ALL=C tr -s ' ' '\n' | LC_ALL=C awk '
		BEGIN { for (i = 0; i < 256; i++) ch[sprintf("%02x", i)] = sprintf("%c", i) }
		$0 == "" { next }
		{ c = ch[$0]; printf "%s", (c ~ /^[A-Za-z0-9_.~\/-]$/ ? c : "%" toupper($0)) }'
}
# The issue link the shell report ends with, as setup_report.build_issue_url writes it (H24). When the Summary
# (the redacted report in file $1, above its friction log) holds the computed outcome line, with the title and the
# fields that line gives; otherwise with the run type, and the Prompt version and Agent the friction log's latest
# attempt states (friction_latest_said, read from the redacted log, as _issue_link reads Attempt.said), and no
# outcome, which only the agentsync report computes (B13 round 10 L2: the link was bare). The agent is read from
# redacted text, since the link is written after redaction (link_agent). The run type is computed again, not
# read from the redacted line, where a folder named after it would read as its placeholder (B13 round 8 J22).
# Sets LINK and LINK_FIELDS (the fields it fills, for the Send it line).
# link_agent AGENT: what _issue_link keeps of it, at most 100 characters: letters and digits outside ASCII too,
# by the UTF-8 classes, so an accented name is not cut (B13 round 8 J77); a symbol Python counts as a digit,
# such as a superscript two, is the gap left. A byte that is not UTF-8 is dropped first, and where the UTF-8
# filter fails the ASCII one runs instead.
link_agent() {
	local agent="$1" v
	# as " ".join(agent.split()): each blank Python splits on is one space (tab, the C0 separators, and the
	# Unicode spaces such as U+00A0 and U+2009, byte by byte), then a run of them is one
	agent="$(printf '%s' "$agent" | LC_ALL=C awk 'BEGIN {
			n = split("\302\205 \302\240 \341\232\200 \342\200\200 \342\200\201 \342\200\202 \342\200\203 \342\200\204 \342\200\205 \342\200\206 \342\200\207 \342\200\210 \342\200\211 \342\200\212 \342\200\250 \342\200\251 \342\200\257 \342\201\237 \343\200\200", ws, " ")
		}
		{ for (i = 1; i <= n; i++) gsub(ws[i], " "); gsub(/[\011\013\014\015\034\035\036\037]/, " "); print }' | LC_ALL=C tr -s ' ')"
	# iconv -c exits 1 at a last character cut short, after writing the rest: its status is not the filter's
	v="$(printf '%s' "$agent" | { LC_ALL=C /usr/bin/iconv -c -f UTF-8 -t UTF-8 2>/dev/null || true; } |
		LC_ALL=en_US.UTF-8 sed 's/[^[:alnum:]_ .:/()+,@<>-]//g' 2>/dev/null | LC_ALL=en_US.UTF-8 cut -c 1-100)" ||
		v="$(printf '%s' "$agent" | LC_ALL=C tr -cd 'A-Za-z0-9_ .:/()+,@<>-' | LC_ALL=C cut -c 1-100)"
	printf '%s' "$v" | LC_ALL=C sed 's/^ *//; s/ *$//'
}
# The version _prompt_version reads from a Prompt value (re.search(r"\bv?(\d{1,3})\b")): the first run of one to
# three digits, after an optional "v", with no letter, digit or "_" right before it or right after it (a byte
# outside ASCII counts as a letter, so such a run is not read: no field rather than a wrong one).
prompt_number() {
	printf '%s' "$1" | LC_ALL=C awk '{
		w = "[A-Za-z0-9_\200-\377]"
		for (i = 1; i <= length($0); i++) {
			if (i > 1 && substr($0, i - 1, 1) ~ w) continue
			j = i; if (substr($0, j, 1) == "v") j++
			for (k = j; k <= length($0) && substr($0, k, 1) ~ /[0-9]/; k++) ;
			if (k == j || k - j > 3 || (k <= length($0) && substr($0, k, 1) ~ w)) continue
			print substr($0, j, k - j) + 0; exit
		}
	}'
}
LINK=""
LINK_FIELDS=""
fallback_issue_link() { # REDACTED-BODY-FILE
	local line n agent run said fail step
	LINK="$ISSUE_URL"
	LINK_FIELDS=""
	run="$(run_type_label)"
	# the computed line of any step (C2824), its link filling that step's Outcome option
	line="$(LC_ALL=C awk '$0 == "## Agent friction log" { exit }
		/^- outcome: failed at step [0-9]+ \(computed: no install run; step [0-9]+ logged an error\) · prompt: v/ { print; exit }
		/^- outcome: failed at step [0-9]+ \(computed: install[.]sh (exited|was stopped|has no end line).* · prompt: v[0-9]+ · run: / { print; exit }' "$1" 2>/dev/null || true)"
	step="${line#- outcome: failed at step }"
	step="${step%% *}"
	case "$step" in '' | *[!0-9]*) step=1 ;; esac
	fail="$(failed_step_label "$step")"
	n="${line#"$(outcome_head "$step")"}"
	n="${n%% *}"
	# an install run's failure (C3709): its prompt from the line's own clause
	case "$line" in *"(computed: install.sh "*) n="$(printf '%s' "$line" | LC_ALL=C sed -n 's/.* · prompt: v\([0-9][0-9]*\) · run: .*/\1/p')" ;; esac
	case "$n" in
	"" | *[!0-9]*)
		# inside the section's fence only: a "## " line of the log itself is no heading of the report
		said="$(LC_ALL=C awk '$0 == "## Agent friction log" { f = 1; next } f && $0 == "~~~text" { fence = 1; next }
			fence && index($0, "~~~") == 1 { exit } fence' "$1" 2>/dev/null | friction_latest_said 2>/dev/null || true)"
		n="$(prompt_number "${said%%$'\t'*}")"
		agent="$(link_agent "${said#*$'\t'}")"
		[ "$said" != "${said#*$'\t'}" ] || agent=""
		LINK="$ISSUE_URL&title=$(url_quote "Setup report: $run${n:+ · v$n}")&run_type=$(url_quote "$run")"
		LINK_FIELDS="Run type"
		[ -z "$n" ] || {
			LINK="$LINK&prompt_version=v$n"
			LINK_FIELDS="$LINK_FIELDS, Prompt version"
		}
		[ -z "$agent" ] || {
			LINK="$LINK&agent=$(url_quote "$agent")"
			LINK_FIELDS="$LINK_FIELDS, Agent tool and model"
		}
		# the agentsync report's list: "A and B" for two, "A, B, and C" for three
		case "$LINK_FIELDS" in
		*", "*", "*) LINK_FIELDS="${LINK_FIELDS%, *}, and ${LINK_FIELDS##*, }" ;;
		*", "*) LINK_FIELDS="${LINK_FIELDS%, *} and ${LINK_FIELDS##*, }" ;;
		esac
		return 0
		;;
	esac
	agent="${line##* · agent: }"
	[ "$agent" != "$line" ] || agent=""
	agent="$(link_agent "$agent")"
	LINK="$ISSUE_URL&title=$(url_quote "Setup report: $fail · $run · v$n")&outcome=$(url_quote "$fail")"
	LINK="$LINK&run_type=$(url_quote "$run")&prompt_version=v$n"
	LINK_FIELDS="Outcome, Run type, and Prompt version"
	[ -z "$agent" ] || {
		LINK="$LINK&agent=$(url_quote "$agent")"
		LINK_FIELDS="Outcome, Run type, Prompt version, and Agent tool and model"
	}
}
# The friction log for the shell report: friction.md, else what an earlier report holds under its heading
# (byte-wise: that report can hold a byte that is not UTF-8, and macOS awk's regex match exits there), less
# the fence either writer puts around it, so the new fence neither nests nor grows a pair a run (G6). Every
# line that starts with "~~~" is a fence: both writers break a "~~~" in the body up, and an opener written
# before redact_stream passed "~~~text" through read "~~~<folder-N>" for a folder named "text" and
# "~~~<source-N>" for a source id "text", which was kept and grew by a line a run (B13 round 7 H41).
friction_text() {
	local f
	f="$(friction_read_path)"
	if [ -f "$f" ]; then
		head -c 262144 "$f"
	elif [ -f "$REPORT_PATH" ]; then
		# the sentence by its opening, so a report an earlier install.sh wrote, before P106 extended it, reads back
		# without it too
		LC_ALL=C awk -v said="${F_IDS_SAID%% are line numbers*}" '/^## / { found = ($0 == "## Agent friction log"); next } found && index($0, said " are line numbers") != 1 { print }' "$REPORT_PATH" |
			LC_ALL=C grep -v '^~~~' |
			LC_ALL=C grep -v '^<!-- agent:' | LC_ALL=C grep -v '^No friction log at ' | LC_ALL=C sed '/./,$!d'
	fi
}
# The globs agentsync itself ships (setup_report._SHIPPED_EXCLUDES: config.DEFAULT_EXCLUDES, INBOX_IGNORES
# and OS_JUNK_EXCLUDES), each as an exclude line writes it (json.dumps): Icon\r is a backslash and an r. A test
# holds it to the Python set.
SHIPPED_EXCLUDES='"~$*" "*.tmp" ".~lock.*#" ".DS_Store" "Icon\r" "._*" "*.crdownload" "*.part" "*.partial" "*.download"'
# An exclude line (the loop's WAITING ON YOU text for an empty cloud folder, which an agent may log) names
# folders below a source root, which redact_stream has never seen. As `agentsync setup-report` shows it
# (setup_report._exclude_placeholder, B13 round 3 R8; here since round 4 Q80): in a whole list, every entry
# that is exactly one of SHIPPED_EXCLUDES is shown as written, so a reviewer can check the advice kept them,
# and every other one is "<path>", or "/<path>/" for a root-anchored folder. A list whose entries do not parse
# as "...", "..." (a backslash escapes the next byte; blanks around a comma as JSON allows them) is
# exclude = [<path>] in [[source]], and a line cut inside the list is exclude = [<path>]. Byte-wise (LC_ALL=C, index and substr), and the set is read from
# ENVIRON: awk -v would turn its \r into a carriage return.
scrub_exclude_lists() {
	SHIPPED="$SHIPPED_EXCLUDES" LC_ALL=C awk '
		BEGIN {
			n = split(ENVIRON["SHIPPED"], a, " ")
			for (i = 1; i <= n; i++) shipped[a[i]] = 1
			op = "exclude = ["
			cl = "] in [[source]]"
		}
		function entry(t, inner) {
			if (t in shipped) return t
			inner = substr(t, 2, length(t) - 2)
			if (length(inner) > 2 && substr(inner, 1, 1) == "/" && substr(inner, length(inner), 1) == "/") return "\"/<path>/\""
			return "\"<path>\""
		}
		function blanks(body, i) {
			while (i <= length(body) && index(" \t\r\n", substr(body, i, 1)) > 0) i++
			return i
		}
		function entries(body, out, i, j, m) { # sets parsed: 0 when the body does not parse
			parsed = 0
			m = length(body)
			i = blanks(body, 1)
			out = ""
			if (i > m) {
				parsed = 1
				return ""
			}
			while (1) {
				if (substr(body, i, 1) != "\"") return ""
				for (j = i + 1; j <= m && substr(body, j, 1) != "\""; j++) if (substr(body, j, 1) == "\\") j++
				if (j > m) return ""
				out = out (out == "" ? "" : ", ") entry(substr(body, i, j - i + 1))
				i = blanks(body, j + 1)
				if (i > m) {
					parsed = 1
					return out
				}
				if (substr(body, i, 1) != ",") return ""
				i = blanks(body, i + 1)
			}
		}
		{
			out = ""
			rest = $0
			while ((i = index(rest, op)) > 0) {
				out = out substr(rest, 1, i - 1)
				rest = substr(rest, i + length(op))
				j = index(rest, cl)
				if (j == 0) {
					out = out "exclude = [<path>]"
					rest = ""
					break
				}
				shown = entries(substr(rest, 1, j - 1))
				out = out op (parsed ? shown : "<path>") cl
				rest = substr(rest, j + length(cl))
			}
			print out rest
		}'
}
# A run id is "<UTC stamp>-<pid>" (RUN_ID): the shell report shows it without its process id, as the Python
# report does (setup_report._PID_SUFFIX_RE; B13 round 5 F5, F15), in the Installer tail and in Recent errors
# alike. Anchored to the run id's shape, so no other number is touched; LC_ALL=C, as every stage here. Runs
# started in one second are numbered as setup_report.read_install_runs numbers them, over the whole of
# install.log in its order, the first keeping the bare stamp: <stamp>.2, .3 (B13 round 12 N21: step 1 lists
# and the install starts in the same second, and both read as one id).
strip_run_pids() {
	# a log it reads only (setup_log_read): a getline from a FIFO waits forever (B13 round 49 ruling 240, C3700)
	LC_ALL=C awk -v file="$(! setup_log_read || printf '%s' "$SETUP_LOG")" '
		BEGIN {
			id = "run=[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z-[0-9]+"
			while (file != "" && (getline ln < file) > 0)
				if (match(ln, id)) {
					r = substr(ln, RSTART + 4, RLENGTH - 4)
					if (!(r in label)) { st = substr(r, 1, 16); n = ++seen[st]; label[r] = n == 1 ? st : st "." n }
				}
			close(file)
		}
		{
			out = ""; rest = $0
			while (match(rest, id)) {
				r = substr(rest, RSTART + 4, RLENGTH - 4)
				if (substr(rest, RSTART + RLENGTH, 1) ~ /[0-9A-Za-z_-]/) {
					out = out substr(rest, 1, RSTART + RLENGTH - 1)
				} else out = out substr(rest, 1, RSTART + 3) ((r in label) ? label[r] : substr(r, 1, 16))
				rest = substr(rest, RSTART + RLENGTH)
			}
			print out rest
		}'
}
INSTALLER_COMMIT="" # this installer's checkout, when the run stopped before it read its source's commit (P143)
write_fallback_report() { # RC WHY
	local dir tmp friction c used
	# a run a usage error stopped read no commit: its Summary names this installer's checkout instead, read
	# here, in the parent shell (commit_shown runs in $( ), where git_ro_resolve would be lost), with the
	# rendering --report-only gives below; COMMIT stays "-", so install.log and the stamp keep commit=- (B13
	# round 27 P143: E21's optional half; git runs only where the developer tools are, else the HEAD file)
	if [ "$REPORT_ONLY" -eq 0 ] && [ "$COMMIT" = "-" ] && [ "$COMMIT_TRIED" -eq 0 ] && [ -e "$repo/.git" ]; then
		git_ro_resolve
		c="$(checkout_commit "$repo")"
		case "$c" in
		*" dirty "*) INSTALLER_COMMIT="${c%% *}-dirty tree=${c##* }" ;;
		"")
			c="$(git_head_file "$repo")"
			[ -z "$c" ] || INSTALLER_COMMIT="$c (local changes not checked)"
			;;
		*) INSTALLER_COMMIT="$c" ;;
		esac
	fi
	# --report-only reads no SOURCE: its Summary names this installer's checkout, as --version does. Only here,
	# so a report agentsync writes runs no git.
	if [ "$REPORT_ONLY" -eq 1 ] && [ -e "$repo/.git" ]; then
		read_commit "$repo"
		if [ "$COMMIT" = "-" ]; then
			c="$(git_head_file "$repo")"
			if [ -z "$c" ]; then
				:
			elif git_refuses_owner "$repo"; then
				COMMIT="$c (local changes not checked: git refuses this folder, which belongs to another user account)"
			else
				COMMIT="$c (local changes not checked)"
			fi
		fi
	fi
	dir="$(dirname "$REPORT_PATH")"
	(
		umask 077
		mkdir -p "$dir"
	) 2>/dev/null || return 1
	tmp="$dir/.setup-report.$$.tmp"
	friction="$(friction_text 2>/dev/null || true)"
	(
		umask 077
		AGENT_KEPT_FILE="$tmp.agent"
		HOLD_WORD_FILE="$tmp.hold"
		REDACT_FAILED_FILE="$tmp.redact"
		CLOUD_LISTED_FILE="$tmp.cloud" # the CloudStorage listing, made once for every reader of the pairs (C2669)
		export AGENT_KEPT_FILE HOLD_WORD_FILE REDACT_FAILED_FILE CLOUD_LISTED_FILE
		rm -f "$AGENT_KEPT_FILE" "$HOLD_WORD_FILE" "$REDACT_FAILED_FILE" "$CLOUD_LISTED_FILE"
		cloud_listing >"$CLOUD_LISTED_FILE" 2>/dev/null || rm -f "$CLOUD_LISTED_FILE"
		fallback_body "$1" "$2" "$friction" | strip_run_pids | agent_protect | redact_stream | agent_restore |
			scrub_exclude_lists >"$tmp"
		AGENT_KEPT=""
		[ ! -f "$AGENT_KEPT_FILE" ] || AGENT_KEPT=1
		HOLD_WORD_SHOWN=""
		[ ! -f "$HOLD_WORD_FILE" ] || HOLD_WORD_SHOWN="$(LC_ALL=C tr -cd '0-9' <"$HOLD_WORD_FILE")" HOLD_WORD_SHOWN="${HOLD_WORD_SHOWN:-1}"
		rm -f "$AGENT_KEPT_FILE" "$HOLD_WORD_FILE"
		# a reader of the pairs that failed (bash 3.2 crashed it part way) refuses the report: written, it would
		# go out public with the names no pair covered in clear, and bring-back.md with it (B13 round 40 C1836).
		# The marker, not the pipeline's status, which any stage's harmless non-zero exit would set.
		[ ! -f "$REDACT_FAILED_FILE" ] || exit 1
		# the issue form, after redaction (a login may match the URL's owner); none for a private copy (G65).
		# What it fills is read from the redacted Summary just written.
		fallback_issue_link "$tmp"
		used="$(legend_kinds "$tmp")"
		# shellcheck disable=SC2094 # the body is read before the first legend line is appended
		{
			fallback_redaction "$LINK_FIELDS" "$used" "$tmp"
			[ -n "$PRIVATE_ONLY" ] || printf '\n%s\n' "$LINK"
		} >>"$tmp"
		rm -f "$CLOUD_LISTED_FILE"
		[ ! -f "$REDACT_FAILED_FILE" ] || exit 1
	) 2>/dev/null || {
		rm -f "$tmp" "$tmp.redact" "$tmp.cloud"
		return 1
	}
	mv -f "$tmp" "$REPORT_PATH" || { # no temp file stays beside the report (B13 round 11 M84)
		rm -f "$tmp"
		return 1
	}
}
# When an earlier attempt reached its report, for section 3 of the bring-back file: the time of the last
# "<UTC> | end | finished" line that a later "Attempt:" line follows, or a step 1 error line dated more than
# NEW_SESSION_GAP after it (a session whose step 1 stopped before --log-start: parse_friction's header-less
# attempt), and that does not close an attempt --log-start stopped (a copy of the prompt that is not this
# installer's: its report is not brought back).
# Prints nothing when there is none, or no friction log. The current attempt's own end line never counts,
# so a second --report-only in one attempt writes the same section 3.
friction_earlier_end() {
	local f
	f="$(friction_read_path)"
	[ -f "$f" ] || return 0
	LC_ALL=C awk -v mark="| step 1 | error | $PROMPT_STOPPED " -v gap="$NEW_SESSION_GAP" -v s1="$STEP1_ERROR_RE" "$FRICTION_AWK"'
		{ q = track($0) }
		NH { NH = 0; if (e != "" && !stopped) last = e; e = ""; stopped = 0; next }
		/^Attempt:/ { if (e != "" && !stopped) last = e; e = ""; stopped = 0; next }
		q { if (e != "" && !stopped) last = e; e = ""; stopped = 0; next }
		e != "" && $0 ~ s1 && secs($0) - secs(e) > gap { if (!stopped) last = e; e = ""; stopped = 0; restate($0); next }
		index($0, mark) { stopped = 1 }
		/^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z \| end \| finished[[:space:]]*$/ { e = substr($0, 1, 20) }
		END { print last }' "$f" 2>/dev/null || true
}
# A value that is exactly "<YYYY>-<MM>-<DD>T<HH>:<MM>:<SS>Z", else nothing: what section 3 compares. Anything
# else (a hand-written end line, the output of a stat that is not macOS's) is no time, and the patch is sent.
utc_stamp() {
	case "$1" in
	[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z) printf '%s' "$1" ;;
	esac
}
# The one file the person copies back (field report 2026-10-05): the redacted setup report, then the fix request
# and the local work step 1 of the prompt kept, which are NOT redacted, so the person reviews it first. The
# file's own headings name the setup folder with ~: the home path holds the login name (field report
# 2026-10-06).
# Section 3 holds the local work kept since an earlier attempt reached its report (field report 2026-10-07:
# one 3,587-line patch came back a second time, a round after it was rebuilt). A patch file last written at
# or before that moment (friction_earlier_end) is not repeated: one line gives its time, line count and the
# first 12 hex digits of its SHA-256, so whoever receives the file can check it against what they hold, and
# says where it still is. This Mac cannot know what was copied back, so the line claims nothing about that.
# Every doubt sends the patch: no friction log, no earlier finished attempt, a time or a hash that cannot be
# read. Nothing is deleted or moved. A patch this account could not read when a report was written is listed in
# local-work/.not-sent, which no *.patch glob reads, by its identity (device, inode, time and size: chmod changes
# none of them) and the time of that report; one listed at or after the earlier attempt's end is sent whatever
# its time, since that attempt's report did not carry it, in each report of the attempt (B13 round 14 Q29). The
# list is rewritten once the file is in place: a patch gone or changed leaves it. Not ctime, which a Finder or
# Spotlight attribute write and a moved folder change (it would send the 2026-10-07 patch again). A patch is
# listed only when the report would have sent it, so one an earlier attempt's report carried is not (B13 round
# 15 S22); a listed patch sent once readable gets a third field, when its attempt began, and goes from the list
# once a later attempt reports, since the attempt's report carried it (S34). local-work/.sent keeps each patch a
# report embedded, by identity and that first report's time: an attempt step 1 stopped writes no header and so no
# end line, so the time rule cannot see its report, and a later attempt's report lists such a patch by its hash;
# a report of the same attempt sends it again (S21).
# Each embedded file sits inside a tilde fence longer than any tilde run that starts one of its lines (at least
# 10), so its own headings are no headings of this file and none of its lines can close the fence (B13 round 5
# F14): the outline is this file's title and its three numbered sections, and every embedded byte is kept, so
# section 2 still compares line for line with an earlier file's.
fence_for() { # FILE...: the fence
	local n
	n="$(LC_ALL=C awk 'match($0, /^ *~+/) && RLENGTH > m { m = RLENGTH } END { print (m < 10 ? 10 : m + 1) }' "$@" 2>/dev/null)" || n=""
	case "$n" in "" | *[!0-9]*) n=40 ;; esac
	printf '%*s' "$n" '' | LC_ALL=C tr ' ' '~'
}
embed() { # FILE INFO: the file inside its fence, the fence's info string INFO
	local fence
	fence="$(fence_for "$1")"
	printf '%s%s\n' "$fence" "$2"
	cat "$1"
	[ -z "$(tail -c 1 "$1")" ] || printf '\n'
	printf '%s\n' "$fence"
}
# setup_report._excludes_line for the shell report (B13 round 5 F40): each local or inbox [[source]]'s exclude
# entries beyond SHIPPED_EXCLUDES, counted, with the source by its place in sources.toml. Never a glob's text.
# The header and the kind and exclude keys in every spelling the other line readers read, bare or quoted, a
# trailing CR stripped and the kind trimmed as config._str trims it (B13 round 47 C3249).
source_excludes_line() { # CONFIG
	SHIPPED="$SHIPPED_EXCLUDES" PY_SPACE_ERE="$PY_SPACE_ERE" LC_ALL=C awk "$PY_STRIP_AWK"'BEGIN { shipped = ENVIRON["SHIPPED"] } # not -v, which reads the \r of Icon\r as a CR
		{ sub(/\r$/, "") }

		function flush() {
			if (!open) return
			if (kind == "local" || kind == "inbox") {
				if (extra) { out = out (out == "" ? "" : ", ") "(source " n ") " extra (folders ? " (" folders " folder glob" (folders == 1 ? "" : "s") ")" : "") }
				else others++
			}
			open = 0
		}
		function take(text,    g) {
			while (match(text, /"([^"\\]|\\.)*"|\047[^\047]*\047/)) {
				g = substr(text, RSTART + 1, RLENGTH - 2); text = substr(text, RSTART + RLENGTH)
				if (index(shipped, "\"" g "\"")) continue
				extra++
				if (length(g) > 2 && substr(g, 1, 1) == "/" && substr(g, length(g)) == "/") folders++
			}
		}
		function closes(text) { gsub(/"([^"\\]|\\.)*"|\047[^\047]*\047/, "", text); return text ~ /\]/ } # outside quotes
		$0 ~ /'"$SOURCE_HEADER_ERE"'/ { flush(); open = 1; n++; kind = "local"; extra = 0; folders = 0; inlist = 0; next }
		/^[[:space:]]*\[/ { flush(); inlist = 0; next }
		open && /^[[:space:]]*(kind|"kind"|\047kind\047)[[:space:]]*=/ { kind = $0; sub(/^[^=]*=[[:space:]]*["\047]?/, "", kind); sub(/["\047].*$/, "", kind); kind = py_strip(kind) }
		open && /^[[:space:]]*(exclude|"exclude"|\047exclude\047)[[:space:]]*=/ { line = $0; sub(/^[^=]*=/, "", line); take(line); inlist = !closes(line); next }
		open && inlist { take($0); if (closes($0)) inlist = 0 }
		END {
			flush()
			if (out == "") { print "- source excludes beyond agentsync\047s own: none"; exit }
			print "- source excludes beyond agentsync\047s own: " out (others ? "; 0 on the other " others " source" (others == 1 ? "" : "s") : "") \
				" (globs not shown; an excluded folder is not mirrored if it later gains files)"
		}' "$1" 2>/dev/null || true
}
# What section 3's send rule reads, set in the caller (its locals): prev, the earlier attempt's end; begin, when
# this attempt began ("-" when that cannot be told: .not-sent marks the attempt whose report sent a patch by it,
# B13 round 15 S34); and the .not-sent and .sent ledgers. A link at either, or at local-work, is never read.
patch_ledgers() {
	local kept="$SETUP_DIR/local-work"
	prev="$(utc_stamp "$(friction_earlier_end)")"
	begin="$(utc_stamp "$(friction_attempt_begin)")"
	begin="${begin:--}"
	wasnot="" wassent=""
	[ ! -f "$kept/.not-sent" ] || [ -L "$kept/.not-sent" ] || [ -L "$kept" ] || wasnot="$(cat "$kept/.not-sent" 2>/dev/null || true)"
	[ ! -f "$kept/.sent" ] || [ -L "$kept/.sent" ] || [ -L "$kept" ] || wassent="$(cat "$kept/.sent" 2>/dev/null || true)"
}
# Section 3's send rule for one kept patch, from patch_ledgers' values, in the caller's locals: id (its
# identity), nsat and sentat (its .not-sent record), force (sent whatever its time), at (its time, when at or
# before the earlier end), held (.sent's report that first embedded it) and carried (held, when that report was
# an earlier attempt's). A patch is not sent again when at or carried is set. One function, so section 1 counts an unread patch by the rule section 3 sends it by (B13
# round 16 T24).
patch_rule() {
	local p="$1" rec=""
	id="$(/usr/bin/stat -f %d:%i:%m:%z "$p" 2>/dev/null || true)"
	[ -z "$id" ] || rec="$(ID="$id" LC_ALL=C awk '$1 == ENVIRON["ID"] { s = $2 " " $3 } END { print s }' <<<"$wasnot" 2>/dev/null || true)"
	nsat="" sentat=""
	read -r nsat sentat _ <<<"$rec" || true
	# a record a report already sent the patch by, in an attempt that has ended since, goes: that report
	# carried it, so the time rule below decides (B13 round 15 S34); a two-field record is not sent yet
	if [ -n "$sentat" ] && [ "$sentat" != "$begin" ]; then
		nsat="" sentat=""
	fi
	# one the earlier attempt could not read at its end is sent: its report did not carry it (B13 round 14
	# Q29), in each report of this attempt
	force=0
	[ -z "$nsat" ] || { [ -n "$prev" ] && [ "${nsat//[!0-9]/}" -lt "${prev//[!0-9]/}" ]; } || force=1
	at=""
	[ -z "$prev" ] || [ "$force" -eq 1 ] || at="$(utc_stamp "$(TZ=UTC0 /usr/bin/stat -f %Sm -t %Y-%m-%dT%H:%M:%SZ "$p" 2>/dev/null || true)")"
	[ -z "$at" ] || [ "${at//[!0-9]/}" -le "${prev//[!0-9]/}" ] || at=""
	# the report that first embedded it (.sent), when that was before this attempt began: an attempt with
	# no header writes no end line, so the time rule above cannot see its report (B13 round 15 S21)
	held=""
	[ -z "$id" ] || held="$(ID="$id" LC_ALL=C awk '$1 == ENVIRON["ID"] { s = $2 } END { print s }' <<<"$wassent" 2>/dev/null || true)"
	held="$(utc_stamp "$held")"
	carried="$held"
	# .not-sent's rule, no attempt to tell, or this attempt's own report: sent again, in each report of the
	# attempt. The time rule no longer clears it: .sent names a report that embedded the patch, where the earlier
	# end's report may be one that could not read it, or one before a later attempt sent it (B13 round 16 T16,
	# T26)
	if [ -n "$carried" ] && { [ "$force" -eq 1 ] || [ "$begin" = "-" ] || [ "${carried//[!0-9]/}" -ge "${begin//[!0-9]/}" ]; }; then
		carried=""
	fi
}
# The kept patches this account cannot read that section 3 would send, by its rule (patch_rule): section 1's
# count of them, so a patch an earlier attempt's report carried is not called missing (B13 round 16 T24)
unread_patch_count() {
	local p prev begin wasnot wassent id nsat sentat force at held carried u=0
	patch_ledgers
	for p in "$SETUP_DIR"/local-work/*.patch; do
		[ -e "$p" ] && [ ! -L "$p" ] && [ -f "$p" ] && [ ! -L "$SETUP_DIR/local-work" ] || continue
		[ ! -r "$p" ] || continue
		patch_rule "$p"
		[ -n "$at$carried" ] || u=$((u + 1))
	done
	printf '%s\n' "$u"
}
write_bring_back() {
	local out="${REPORT_PATH%/*}/bring-back.md" tmp local_work p fence shown="$SETUP_DIR"
	local prev at sha sent=0 skipped="" fix=0 nskip=0 unread=0 catfail=0 readable=() branches=0
	local id nsat now notsent="" wasnot="" kept="$SETUP_DIR/local-work" up uthem sentat begin force
	local wassent="" sentlist="" carried held nohash=0 lbr lhold outshown
	BACK_WHY="" BACK_UNREAD=0 BACK_BRANCHES=0
	case "$shown" in
	"$HOME"/*) shown='~'"${shown#"$HOME"}" ;;
	esac
	outshown="$out"
	case "$outshown" in
	"$HOME"/*) outshown='~'"${outshown#"$HOME"}" ;;
	esac
	# mv onto a folder (or a link to one) moves the file into it and exits 0, so the run would name a folder as
	# the file to send and leave the unredacted file hidden in it (B13 round 13 O7, O26): build nothing for it
	# Each return 1 sets BACK_WHY, which the caller's warning names, since its NEXT says to fix the cause (B13
	# round 14 Q19).
	[ ! -d "$out" ] || {
		BACK_WHY="a folder, or a link to a folder, is at that path; move it away"
		return 1
	}
	patch_ledgers
	BACK_WHY="could not make a temporary file in ${REPORT_PATH%/*}"
	tmp="$(mktemp "${REPORT_PATH%/*}/.bring-back.XXXXXX" 2>/dev/null)" || return 1
	local_work="$(mktemp "${REPORT_PATH%/*}/.bring-back-local-work.XXXXXX" 2>/dev/null)" || {
		rm -f "$tmp"
		return 1
	}
	BACK_WHY="could not write a temporary file in ${REPORT_PATH%/*}"
	now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
	# Section 3 first, so the header names only what the file holds: the review sentence only the sections that
	# hold something, and the author lines only when a patch is embedded (a patch not repeated has none; B13
	# round 10 L4)
	# the fence fits the patches that can be read: one that cannot stops the awk, which then gave the
	# 40-tilde default whatever the others hold (B13 round 13 O25)
	for p in "$SETUP_DIR"/local-work/*.patch; do
		[ ! -r "$p" ] || readable+=("$p")
	done
	fence="$(fence_for ${readable[@]+"${readable[@]}"} /dev/null)"
	{
		for p in "$SETUP_DIR"/local-work/*.patch; do
			# a symlink, or a symlinked local-work, is no patch the report counts, so none is sent (B13 round 10 L8)
			[ -e "$p" ] && [ ! -L "$p" ] && [ -f "$p" ] && [ ! -L "$SETUP_DIR/local-work" ] || continue
			patch_rule "$p"
			[ -z "$held" ] || sentlist+="$id $held"$'\n'
			# a patch this account cannot read is counted, not sent: its cat failed unseen, under a fence
			# already opened, and the header said section 3 held it (B13 round 13 O25)
			[ -r "$p" ] || {
				# one an earlier attempt's report carried is no unread patch: that report sent it, and a rerun once it
				# is readable sends nothing (B13 round 16 T24); its line has no hash, as it cannot be read
				if [ -n "$at$carried" ]; then
					if [ -n "$carried" ]; then
						skipped+="not repeated: a patch file an earlier attempt's report held ($carried); this account cannot read it now, so no line count or hash; still in $shown/local-work"$'\n'
					else
						skipped+="not repeated: a patch file last written $at, at or before an earlier attempt's report ($prev); this account cannot read it now, so no line count or hash; still in $shown/local-work"$'\n'
					fi
					nskip=$((nskip + 1)) nohash=$((nohash + 1))
					continue
				fi
				unread=$((unread + 1))
				# listed only when this report would have sent it: a patch an earlier attempt's report carried is
				# not, or the next readable report would send it again (B13 round 15 S22)
				[ -z "$id" ] || notsent+="$id $now"$'\n'
				continue
			}
			if [ "$force" -eq 1 ]; then # sent now: the record says by which attempt (B13 round 15 S34)
				notsent+="$id $nsat $begin"$'\n'
			elif [ -n "$nsat" ]; then
				notsent+="$id $nsat${sentat:+ $sentat}"$'\n'
			fi
			if [ -n "$at$carried" ]; then
				sha="$(sha256 "$p" 2>/dev/null | cut -c 1-12 || true)"
				case "$sha" in # anything but 12 hex digits is no hash to check the patch by: it is sent below
				[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f])
					# .sent first: it names a report that embedded the patch, where the time rule's report may be one
					# that could not read it (B13 round 16 T16)
					if [ -n "$carried" ]; then
						skipped="${skipped}not repeated: a patch file an earlier attempt's report held ($carried): $(wc -l <"$p" | tr -d ' ') lines, sha256 $sha; still in $shown/local-work"$'\n'
					else
						skipped="${skipped}not repeated: a patch file last written $at, at or before an earlier attempt's report ($prev): $(wc -l <"$p" | tr -d ' ') lines, sha256 $sha; still in $shown/local-work"$'\n'
					fi
					nskip=$((nskip + 1))
					continue
					;;
				esac
			fi
			# embedded: the first report that does is the one .sent keeps (B13 round 15 S21)
			[ -z "$id" ] || case "$sentlist" in "$id "* | *$'\n'"$id "*) ;; *) sentlist+="$id $now"$'\n' ;; esac
			[ "$sent" -gt 0 ] || printf '%sdiff\n' "$fence"
			sent=$((sent + 1))
			cat "$p" || catfail=1
		done
		[ "$sent" -eq 0 ] || printf '%s\n' "$fence"
		printf '%s' "$skipped"
		# a known count needs no "(s)" (B13 round 15 S14; agentsync.text.plural)
		up="$unread patch files" uthem=them
		[ "$unread" != 1 ] || { up="1 patch file" uthem=it; }
		# no file name: a patch's name carries its commit's subject
		# the command by name: this line is in a file the person reads, where "this command" is none (B13 round 15
		# S23)
		[ "$unread" -eq 0 ] || printf 'not sent: %s in %s/local-work this account cannot read; make %s readable (chmod u+r) and run %s again\n' "$up" "$shown" "$uthem" "$LOCAL_WORK_AGAIN"
		if [ "$sent" -eq 0 ] && [ -z "$skipped" ] && [ "$unread" -eq 0 ]; then
			# local-work branches with commits of their own and no patch: those commits are not here (B13 round 13
			# O23: a bare "none" read as no kept work). Its remedy names no branch, with the keep's own --suffix,
			# so the patch pairs with its branch; a branch at an older commit of origin/main writes nothing (B13
			# round 14 Q30), and the keep's -c format.filenameMaxLength=128, so one commit has one file name (B13
			# round 15 S25); it names the report command, not "this command" (S23).
			branches="$(local_work_counts)"
			branches="${branches##*|}"
			# a known count takes its noun and verb from the count (B13 round 16 T27, T50, T83)
			lbr="${branches:-0} local-work branches" lhold=hold
			[ "${branches:-0}" != 1 ] || lbr="1 local-work branch" lhold=holds
			if [ "${branches:-0}" -gt 0 ]; then
				# shellcheck disable=SC2016 # the backticks are text
				printf 'none: no patch file is in %s/local-work, but %s in ~/src/agent-context-sync %s commits this file does not carry; to send them, for each branch `git -C ~/src/agent-context-sync branch --list "local-work-*"` lists, run `git -C ~/src/agent-context-sync -c format.filenameMaxLength=128 format-patch -q --suffix=".<branch>.patch" origin/main..<branch> -o %s/local-work` (a branch that writes nothing holds no new commit), then run %s again\n' "$shown" "$lbr" "$lhold" "$shown" "$LOCAL_WORK_AGAIN"
			else
				printf 'none\n'
			fi
		fi
	} >"$local_work" 2>/dev/null || {
		rm -f "$tmp" "$local_work"
		return 1
	}
	# a read that failed partway would leave a patch cut short in section 3
	[ "$catfail" -eq 0 ] || {
		BACK_WHY="a kept patch in $SETUP_DIR/local-work could not be read in full"
		rm -f "$tmp" "$local_work"
		return 1
	}
	[ ! -s "$SETUP_DIR/fix-request.md" ] || fix=1
	# a patch this account cannot read has no hash on its line (B13 round 16 T24)
	{
		printf '# agentsync: the one file to bring back\n\n'
		printf 'Private: copy this file back as it is, and never paste it into the public issue form.\n'
		printf 'Section 1 is redacted.'
		if [ "$fix" -eq 1 ] && [ "$sent" -gt 0 ]; then
			printf ' Sections 2 and 3 are not redacted: they may name a real folder, file or person, so\nreview them before sending.\n'
		elif [ "$fix" -eq 1 ] || [ "$sent" -gt 0 ]; then
			printf ' Section %s is not redacted: it may name a real folder, file or person, so review it\nbefore sending.\n' "$((fix ? 2 : 3))"
		else
			printf '\n'
		fi
		# a line with no hash (a patch this account cannot read now) is listed there (B13 round 16 T24)
		{
			# what a person-made commit puts in section 3: its From: line is kept, so whoever triages the file can
			# tell it from the agentsync commit of the keep (B13 round 8 J65)
			if [ "$sent" -gt 0 ]; then
				# the count sent, not "one per kept commit": beside patches listed by their hash or unread ones, that
				# claimed a patch for each, and one patch is no "each" (B13 round 17 U37, as round 11 M18)
				if [ "$sent" -eq 1 ]; then
					printf '%s' "Section 3 sends one patch; it starts"
				elif [ "$nskip" -eq 0 ] && [ "$unread" -eq 0 ]; then
					printf '%s' "Section 3 sends $sent patches, one per kept commit; each starts"
				else
					printf '%s' "Section 3 sends $sent patches; each starts"
				fi
				printf '%s\n' " with its author's name and email and the" \
					"commit's date and message; a commit of your own carries your git name and email (or, if git never had them" \
					"set, a name and address git filled in from this Mac's account), so check those lines too."
				# the remedy here too, in the file the person reviews (B13 round 14 Q29)
				[ "$unread" -eq 0 ] || printf '%s\n' "Section 3 does not hold $up this account cannot read; make $uthem readable (chmod u+r) and run the report again (install.sh --report-only), as its last line says."
			elif [ "$unread" -gt 0 ]; then # before the hash sentences, which would call every patch an earlier one
				printf '%s\n' "Section 3 sends no patch: $up could not be read; make $uthem readable (chmod u+r) and run the report again (install.sh --report-only), as its last line says."
			elif [ "$nskip" -eq 1 ]; then # one patch is no "each" (B13 round 11 M18)
				printf '%s\n' "Section 3 sends no patch this time: its one patch was in an earlier report and is listed by its hash."
			elif [ -n "$skipped" ]; then # B13 round 10 L25 (lane RA), beside L4
				printf '%s\n' "Section 3 sends no patch this time: each was in an earlier report and is listed by its hash."
			elif [ "${branches:-0}" -gt 0 ]; then # B13 round 14 Q30: it said nothing of section 3
				printf '%s\n' "Section 3 sends no patch: $lbr $lhold commits this file does not carry; its line says how to add them."
			fi
			# the patches listed by their hash are a sentence of their own, counted by nskip, beside a patch sent or
			# one that could not be read: with neither, the sentences above say it (B13 round 15 S24, round 16 T25)
			if [ "$sent" -gt 0 ] || [ "$unread" -gt 0 ]; then
				if [ "$nskip" -eq 1 ]; then
					printf '%s\n' "The one other patch was in an earlier report and is listed by its hash."
				elif [ "$nskip" -gt 1 ]; then
					printf '%s\n' "The other $nskip patches were in an earlier report and are listed by their hash."
				fi
			fi
		} | if [ "$nohash" -eq 0 ]; then cat; else LC_ALL=C sed -E 's/listed by (its|their) hash/listed there/'; fi
		printf '\n## 1. Setup report\n\n'
		embed "$REPORT_PATH" markdown
		printf '\n## 2. Fix request (%s)\n\n' "$shown/fix-request.md"
		if [ "$fix" -eq 1 ]; then embed "$SETUP_DIR/fix-request.md" markdown; else printf 'none\n'; fi
		printf '\n## 3. Local work kept by setup prompt step 1 (%s)\n\n' "$shown/local-work"
		cat "$local_work"
	} >"$tmp" 2>/dev/null || {
		rm -f "$tmp" "$local_work"
		return 1
	}
	rm -f "$local_work"
	BACK_WHY="a folder, or a link to a folder, is at that path; move it away"
	# a file left behind would hold section 3's patches, which are not redacted; a folder made at the path since
	# the check above would take the file inside it, so it is checked again here
	if [ -d "$out" ] || ! {
		BACK_WHY="chmod or mv failed (its error is above)"
		chmod 600 "$tmp" && mv -f "$tmp" "$out"
	}; then
		rm -f "$tmp"
		return 1
	fi
	BACK_WHY=""
	if [ -d "$kept" ] && [ ! -L "$kept" ]; then
		if [ -n "$notsent" ]; then
			(umask 077 && printf '%s' "$notsent" >"$kept/.not-sent") 2>/dev/null || true
		else
			rm -f "$kept/.not-sent"
		fi
		# what this file embeds, by identity and the first report that did (B13 round 15 S21); a link is left
		# alone, as one at .not-sent is never read
		if [ -L "$kept/.sent" ]; then
			:
		elif [ -n "$sentlist" ]; then
			(umask 077 && printf '%s' "$sentlist" >"$kept/.sent") 2>/dev/null || true
		else
			rm -f "$kept/.sent"
		fi
	fi
	say "bring back: $out (one file: report, fix request, local work)"
	BACK_UNREAD="$unread" BACK_BRANCHES="${branches:-0}"
	# Step 2's run (no --report-only) says it as the person's, a WAITING ON YOU: line, the form the setup
	# prompt's step 2 shows the person and does not act on; its NEXT, which drives the setup, is left alone.
	# The report's run keeps the warning its NEXT points to ("see the warning above") (B13 round 18 V25). The
	# report sends nothing (its NEXT says "nothing is sent for you"): it puts the patch in this file, which the
	# person copies back, by the path this run writes (B13 round 19 W8, W12).
	if [ "$unread" -ne 0 ] && [ "$REPORT_ONLY" -eq 0 ]; then
		say "WAITING ON YOU: $up in $shown/local-work cannot be read by this account; make $uthem readable (chmod u+r), and the setup report at the end of this setup puts $uthem in $outshown for you to copy back"
	elif [ "$unread" -ne 0 ]; then
		warn "$up in $SETUP_DIR/local-work could not be read, so $out does not hold $uthem"
	fi
}
# The commit the installed agentsync was installed from, read from the stamp beside the binary (uv links
# ~/.local/bin/agentsync into its tool folder, which holds .agentsync-install-source); empty when none is read.
installed_build_commit() {
	local b t
	b="$(report_agentsync || true)"
	[ -n "$b" ] || return 0
	t="$(readlink "$b" 2>/dev/null || true)"
	if [ -n "$t" ]; then case "$t" in /*) b="$t" ;; *) b="${b%/*}/$t" ;; esac; fi
	LC_ALL=C sed -n 's/^commit=\([0-9a-f][0-9a-f]*\)[^ ]* source=.*/\1/p' "${b%/*/*}/.agentsync-install-source" 2>/dev/null | LC_ALL=C head -n 1 || true
}
# 0 when the agentsync that renders the report is not this checkout's build, or no stamp says which build it is
# (B13 round 37 ruling 120, C1237): rendered_by_note's test, a missing or unreadable stamp counted as another build.
report_build_other() {
	local a h
	a="$(installed_build_commit)"
	h="$(git_head_file "$repo")"
	[ "${#a}" -ge 12 ] && [ "${#h}" -ge 12 ] && [ "${a:0:12}" = "${h:0:12}" ] && return 1
	return 0
}
# 0, with SPLIT_WHY set, when install.out or friction.md holds a code point an agentsync before B13 round 37 C1249
# splits a line on (U+2028, U+2029, U+0085, or the bytes 0x1C to 0x1E): that build cuts the line's head alone.
SPLIT_WHY=""
SPLIT_HOW=""
report_split_lines() {
	local f
	for f in "$INSTALL_OUT" "$(friction_file)"; do
		[ -f "$f" ] || continue
		if LC_ALL=C grep -q -e $'\xe2\x80\xa8' -e $'\xe2\x80\xa9' -e $'\xc2\x85' -e $'[\x1c-\x1e]' "$f" 2>/dev/null; then
			SPLIT_WHY="a Unicode line or paragraph separator, a next-line character or an information separator in ${f##*/}"
			SPLIT_HOW="splits a line that holds $SPLIT_WHY"
			return 0
		fi
	done
	return 1
}
# 0, with SPLIT_WHY set, when install.out holds a row step 1 marked with any mark an older agentsync may not strip:
# the words of B13 round 38 C1447 (ruling 129), the twin mark of round 37 (bab9deb6c) and the words before C1447,
# which an earlier run of the same attempt leaves there. Such a build reads no folder name from that row and cuts
# none. Each is read at the start of a row of a --list-folders run, as listed_folder_lines reads it, so a warning
# copied into install.out is no row, and SPLIT_WHY names the mark found, the longer before the kept (B13 round 39
# ruling 135, C1655 with C1630).
report_new_marks() {
	local m
	[ -f "$INSTALL_OUT" ] && [ ! -L "$INSTALL_OUT" ] || return 1
	m="$(M1="$ESCAPED_MARK" M2="$ESCAPED_KEPT_MARK" M3="$TWIN_MARK" M4="$ESCAPED_MARK_OLD" M5="$ESCAPED_KEPT_MARK_OLD" \
		LC_ALL=C awk '/^# run=/ { list = ($0 ~ / install[.]sh( .*)? --list-folders( |$)/); next }
		list { for (i = 1; i <= 5; i++) if (index($0, ENVIRON["M" i] " ") == 1) { print ENVIRON["M" i]; exit } }' \
		"$INSTALL_OUT" 2>/dev/null)" || m=""
	[ -n "$m" ] || return 1
	SPLIT_WHY="a folder row marked $m in ${INSTALL_OUT##*/}"
	SPLIT_HOW="may not read $SPLIT_WHY"
}
# 0, with SPLIT_WHY set, when install.out holds a run header with a --cwd folder or a `debug: cwd` line, each head
# one of the block's CUT_HEADS_CWD: a build before setup_report read them (B13 round 40 C1835) prints that project
# folder in clear, and this checkout's recut of a render does not port the cwd rule, so such a render is replaced
# by the shell report, which cuts them in typed_note_cut (B13 round 41 ruling 142, C2028). A `--cwd` head is read
# on a `# run=` line alone, a `debug: ` one anywhere on a line, a ` | ` cell included.
report_cwd_lines() {
	local m
	[ -f "$INSTALL_OUT" ] && [ ! -L "$INSTALL_OUT" ] || return 1
	m="$(H="$CUT_HEADS_CWD" LC_ALL=C awk 'BEGIN { n = split(ENVIRON["H"], h, "|") }
		{ for (i = 1; i <= n; i++) {
			if (h[i] == "") continue
			if (h[i] ~ /^debug: /) { if (index($0, h[i])) { print "a `" substr(h[i], 1, length(h[i]) - 1) "` line"; exit } }
			else if (/^# run=/ && index($0, " " h[i])) { print "a run header with --cwd"; exit }
		} }' "$INSTALL_OUT" 2>/dev/null)" || m=""
	[ -n "$m" ] || return 1
	SPLIT_WHY="$m in ${INSTALL_OUT##*/}"
	SPLIT_HOW="may not cut the folder in $SPLIT_WHY"
}
# 0, with SPLIT_WHY set, when the render at $REPORT_PATH holds a `~/Library/CloudStorage/<App>-<word>` word the
# free-text provider cut would change: a build before B13 round 40 C1862, or before round 42 ruling 146, prints such
# a tenant in clear, and report_recut has no free-text rule, so such a render is replaced by the shell report, which
# cuts it in typed_note_cut. The scan is freecut itself (FREECUT_AWK), over the render, never install.out, so a
# line any section printed counts, as report_words_cut leaves it: a not-a-folder or refused name the recut cuts to
# <path> anyway is no reason to give way (B13 round 43 ruling 160, C2498, its option A). The scan reads to the end of
# its input after a find: an early exit made report_words_cut die of SIGPIPE on a render of about 96 KB or more, and
# under pipefail that status read as nothing found, so the render was kept.
report_provider_lines() {
	[ -f "$REPORT_PATH" ] && [ ! -L "$REPORT_PATH" ] || return 1
	report_words_cut <"$REPORT_PATH" 2>/dev/null | FREE_HEAD="$CUT_FREE_HEAD" FREE_END="$CUT_FREE_END" FREE_TRAIL="$CUT_FREE_TRAIL" \
		FREE_CUT_TRAIL="${CUT_FREE_CUT_TRAIL:-}" FREE_STOP="$CUT_FREE_PART_STOP" FREE_PATH="$CUT_FREE_PATH_START" \
		FREE_APPS="$CUT_APPS" FREE_KEPT="$CUT_PROVIDER_KEPT" \
		LC_ALL=C awk "$FREECUT_AWK"'BEGIN { freeinit() } !found && freecut($0) != $0 { found = 1 } END { exit !found }' \
		2>/dev/null || return 1
	SPLIT_WHY="a provider folder name after ~/Library/CloudStorage/ in its render that this checkout cuts"
	SPLIT_HOW="may print $SPLIT_WHY in clear"
}
# 0, with SPLIT_WHY set, when the report may name a config path other than the default: $CONFIG's ~-form is not
# CUT_CONFIG_DEFAULT and config_shown cuts it, or install.out holds a CUT_HEADS_CONFIG head, anywhere on a line, a
# ` | ` cell included, whose value up to the next ` | ` or the line's end is neither empty nor CUT_CONFIG_DEFAULT. A
# build before B13 round 41 C2063 prints that path in clear on its `- config:`, `- loads:` and `Not run:` lines and in
# install.out's echoes, and report_recut has no config rule, so such a render is replaced by the shell report, which
# cuts every spelling of it (B13 round 42 ruling 147, C2230 with C2284). A value after `| ` is empty only when
# another debug head follows, through dbval's own dbempty (B13 round 43 ruling 160, C2499).
report_config_lines() {
	local m=""
	if [ -n "${CONFIG:-}" ] && [ "$(debug_path "$CONFIG")" != "$CUT_CONFIG_DEFAULT" ] && [ -n "$(config_shown "$CONFIG")" ]; then
		m="a config path other than $CUT_CONFIG_DEFAULT"
	elif [ -f "$INSTALL_OUT" ] && [ ! -L "$INSTALL_OUT" ]; then
		m="$(H="$CUT_HEADS_CONFIG" D="$CUT_CONFIG_DEFAULT" CWDS="$CUT_HEADS_CWD" UNDER="$CUT_HEADS_UNDER_CWD" LC_ALL=C awk "$DBCELL_AWK"'
			BEGIN { h = ENVIRON["H"]; d = ENVIRON["D"]; dbinit(ENVIRON["CWDS"], ENVIRON["UNDER"], ENVIRON["H"]) }
			h != "" { s = $0
				while ((i = index(s, h)) > 0) {
					s = substr(s, i + length(h)); v = s
					if ((j = index(v, " | ")) > 0) v = substr(v, 1, j - 1)
					if (dbempty(s)) v = ""
					if (v != "" && v != d) { print "a `" substr(h, 1, length(h) - 1) "` line with a config path other than " d; exit }
				} }' "$INSTALL_OUT" 2>/dev/null)" || m=""
		[ -z "$m" ] || m="$m in ${INSTALL_OUT##*/}"
	fi
	[ -n "$m" ] || return 1
	SPLIT_WHY="$m"
	SPLIT_HOW="may print $SPLIT_WHY in clear"
}
# The report agentsync rendered, cut again by this checkout in place (B13 round 37 ruling 120, C1210, C1237): a path
# in another home by foreign_home_cut recut, always, which leaves a current render byte for byte. OTHER=1, a render
# by another build (report_build_other, which fails closed), also takes the fixed-word cuts of install.sh's own
# words: the folder after `is not an existing folder: ` (up to its last ` (see --help)` before the line's end,
# `;,.:`, ` | ` or ` · `, else the line's end, a quoted one there to its matching quote and an empty one kept, as
# ruling 148's C2234 and C2242 read it, B13 round 43 ruling 160, C2500; C1299 with C1250, C1436) and the name
# in a `--source-local <name>:
# <head>` refusal, up to the last `: ` before one of the block's CUT_REFUSED_HEADS (C1432, C1833). Each name becomes <path> unless _cut_path
# could have printed it: its last part `<path>` and every earlier part empty, `~`, `.`, `..`, placeholders only, a
# CUT_FIXED, CUT_DRIVE or CUT_HOME word, or a known app's folder after CloudStorage, bare or `<App>-<placeholder>`
# (never a literal tenant), so `X<path>`,
# `.../X/<path>` and `<path> X` are cut. Never on this checkout's own render, whose _cut_path already chose the form
# (B13 round 38 C1453 with C1480, C1481 and C1435, ruling 126; makes worse True for C1435 and C1481: a faithful
# port of _cut_path keeps an unregistered tenant). Never the whole redact_stream, whose pairs would cut the
# placeholders again. 1 when the pass fails, so write_report falls back to the shell report, never an uncut one.
report_recut() { # OTHER
	local tmp n1=0 n2=0 pre=0
	tmp="$(mktemp "${REPORT_PATH%/*}/.report-cut.XXXXXX" 2>/dev/null)" || return 1
	! LC_ALL=C grep -qF '<path>' "$REPORT_PATH" 2>/dev/null || pre=1 # the render's own, before this pass
	if CUT_COUNT="$tmp.n1" foreign_home_cut recut <"$REPORT_PATH" |
		if [ "${1:-1}" -eq 1 ]; then CUT_COUNT="$tmp.n2" report_words_cut; else cat; fi >"$tmp" && [ -s "$tmp" ]; then
		if cmp -s "$tmp" "$REPORT_PATH"; then rm -f "$tmp" "$tmp.n1" "$tmp.n2"; return 0; fi
		{ read -r n1 <"$tmp.n1"; } 2>/dev/null || n1=0 # n2 is written by another build's pass alone
		{ read -r n2 <"$tmp.n2"; } 2>/dev/null || n2=0
		rm -f "$tmp.n1" "$tmp.n2"
		[ "${1:-1}" -ne 1 ] || recut_note "$tmp" $((n1 + n2)) "$pre" || true # the cut render stays, note or not
		chmod 600 "$tmp" 2>/dev/null || true
		mv -f "$tmp" "$REPORT_PATH" || { rm -f "$tmp"; return 1; }
	else
		rm -f "$tmp" "$tmp.n1" "$tmp.n2"
		return 1
	fi
}
# One line under another build's Redaction section, right after its "Placeholders used:" line (else at the section's
# end), saying this checkout cut the render again and how many cuts the passes made, which that section's own
# counts leave out; once, never beside one already there (B13 round 38 C1406). When the render held <path> before
# this pass (PRE 1), the note scopes this pass's <path> to its two kinds and says any other is the installed
# agentsync's own cut, an older build's meaning of it unlisted (B13 round 39 ruling 135, C1604). FILE N [PRE]; 1
# when it cannot write it.
RECUT_NOTE="This checkout's installer cut this report again after the installed agentsync wrote it"
recut_note() {
	local out what
	[ "$2" -gt 0 ] && ! LC_ALL=C grep -qF "$RECUT_NOTE" "$1" || return 0
	out="$(mktemp "$1.note.XXXXXX" 2>/dev/null)" || return 1
	what="<path> stands for a path in another home, cut whole to /Users/<path> (/Volumes/<path> behind a volume), or a folder install.sh itself named in a refusal or an \`is not an existing folder:\` line"
	[ "${3:-0}" -ne 1 ] || what="this pass's $what; any other <path> here was already in the render, the installed agentsync's own cut"
	if NOTE="$RECUT_NOTE: $what; these $2 cut(s) are not counted above." LC_ALL=C awk '
		function put() { if (!done) { print ENVIRON["NOTE"]; done = 1 } }
		/^## / { if (sec && !done) put(); sec = ($0 == "## Redaction") }
		{ print }
		sec && index($0, "Placeholders used:") == 1 { put() }
		END { if (sec) put(); exit !done }' "$1" >"$out" && mv -f "$out" "$1"; then
		return 0
	fi
	rm -f "$out"
	return 1
}
# report_recut's fixed-word cuts of another build's render, on stdin
report_words_cut() {
	CUT_FIXED="$CUT_FIXED" CUT_DRIVE="$CUT_DRIVE" CUT_HOME="$CUT_HOME" CUT_HEADS="$CUT_REFUSED_HEADS" CUT_KEPT="$CUT_PROVIDER_KEPT" LC_ALL=C awk \
		-v m="is not an existing folder: " -v t=" (see --help)" -v sl="--source-local " '
	BEGIN {
		n = split(ENVIRON["CUT_FIXED"], w, "|"); for (i = 1; i <= n; i++) fixed[w[i]] = 1
		n = split(ENVIRON["CUT_DRIVE"], w, "|"); for (i = 1; i <= n; i++) drive[w[i]] = 1
		n = split(ENVIRON["CUT_HOME"], w, "|"); for (i = 1; i <= n; i++) home[w[i]] = 1
		nh = split(ENVIRON["CUT_HEADS"], head, "|")
		kept = ENVIRON["CUT_KEPT"]
	}
	# a name _cut_path could have printed: its last part <path>, every earlier one a part it keeps
	function known(name,    n, p, i) {
		n = split(name, p, "/")
		if (p[n] != "<path>") return 0
		for (i = 1; i < n; i++) {
			if (p[i] == "" || p[i] == "~" || p[i] == "." || p[i] == ".." || p[i] ~ /^(<[a-z]+(-[0-9]+)?>)+$/) continue
			if ((p[i] in fixed) || (p[i] in drive) || (tolower(p[i]) in home)) continue
			# CUT_PROVIDER_KEPT, setup_report._PROVIDER_KEPT_RE: a known app, bare, before placeholders only or
			# before a domain that names no organisation (B13 round 39 C1634, ruling 133)
			if (i > 1 && p[i - 1] == "CloudStorage" && p[i] ~ kept) continue
			return 0
		}
		return 1
	}
	# where the name after m ends: the last t followed by the end, one of ;,.: or " | " / " · ", else 0
	function name_end(r,    o, x, p, a, e) {
		o = 0; p = r; e = 0
		while ((x = index(p, t)) > 0) {
			o += x; a = substr(r, o + length(t))
			if (a == "" || index(";,.:", substr(a, 1, 1)) || substr(a, 1, 3) == " | " || substr(a, 1, 4) == " \302\267 ") e = o
			p = substr(p, x + 1)
		}
		return e
	}
	# where the quote s opens with (q) closes, as setup_report._closing_quote reads it: a \047 at the next \047, a
	# " at the next " no backslash before it takes; 0 for none
	function closeq(s, q,    x) {
		for (x = 2; x <= length(s); x++) {
			if (substr(s, x, 1) == q) return x
			if (q == "\"" && substr(s, x, 1) == "\\") x++
		}
		return 0
	}
	(i = index($0, m)) > 0 {
		r = substr($0, i + length(m)); j = name_end(r)
		# a bare <path> before a table cell or end-of-name punctuation is already cut: the rest is not its name
		if (index(r, "<path>") == 1 && (length(r) == 6 || substr(r, 7, 2) == " |" || index(";,.:", substr(r, 7, 1)))) j = 7
		name = j ? substr(r, 1, j - 1) : r; tail = j ? substr(r, j) : ""
		# a quoted name that runs to its line\047s end, prose, ends at its matching quote, its opening quote and the
		# rest of the line kept, and only a non-empty name is cut, as setup_report._quoted_cut\047s eol branch and
		# the shell report read it (B13 round 42 ruling 148, C2234 with C2242; round 43 ruling 160, C2500: the
		# name ran to the line\047s end and its prose and an empty value read <path>); a name to install.sh\047s own
		# ` (see --help)` end is taken whole, as before
		q = substr(r, 1, 1); pre = ""
		if (!j && (q == "\047" || q == "\"") && (k = closeq(r, q)) > 0) { pre = q; name = substr(r, 2, k - 2); tail = substr(r, k) }
		if (name != "" && !known(name)) { $0 = substr($0, 1, i + length(m) - 1) pre "<path>" tail; ncut++ }
	}
	(i = index($0, sl)) > 0 {
		r = substr($0, i + length(sl)); e = 0
		for (k = 1; k <= nh; k++) {
			p = r; o = 0
			while ((x = index(p, ": " head[k])) > 0) { o += x; if (o > e) e = o; p = substr(p, x + 1) }
		}
		if (e > 1 && !known(substr(r, 1, e - 1))) { $0 = substr($0, 1, i + length(sl) - 1) "<path>" substr(r, e); ncut++ }
	}
	{ print }
	END { if (ENVIRON["CUT_COUNT"] != "") printf "%d\n", ncut > ENVIRON["CUT_COUNT"] }'
}
write_report() { # RC: write the setup report at $REPORT_PATH; 0 when written, 2 in a dry run
	local rc="$1" bin out src=0 other=1 why="agentsync is not installed"
	if [ "$DRY_RUN" -eq 1 ]; then
		run "${AGENTSYNC:-agentsync}" setup-report --out "$REPORT_PATH" --config "$CONFIG"
		return 2
	fi
	step_start report
	bin=""
	# a config that is a FIFO: the installed build, which may predate lane B's non-blocking config read, waits
	# on it for the full 120 s; the shell fallback reports it as it is (B13 round 47 C3251), and only a FIFO is
	# skipped, so a config that is a folder still gets the agentsync report
	if [ -p "$CONFIG" ]; then
		why="the config is a FIFO, which an installed agentsync's report can wait on"
	else
		bin="$(report_agentsync || true)"
	fi
	if [ -n "$bin" ]; then
		# section 1's unread count by section 3's rule (B13 round 16 T24); an older agentsync counts by mode.
		# AGENTSYNC_REPORT_RUN: the run's NEXT: line comes after the report, which counts it as still to come.
		out="$(AGENTSYNC_REPORT_RUN="$RUN_ID" AGENTSYNC_REPORT_UNREAD_PATCHES="$(unread_patch_count)" with_timeout 120 "$bin" setup-report --out "$REPORT_PATH" --config "$CONFIG" </dev/null 2>&1)" || src=$?
		# another build's render, read once for both branches below; a missing stamp is another build (C1453)
		other=0
		! report_build_other || other=1
		# B13 round 37 ruling 120 (C1210, C1237): every render is cut again by this checkout, since the installed
		# build may predate its cut, and a render by another build is replaced by the fallback when a line it
		# reads holds a separator such a build splits a line on, whose tail no shell cut can follow, a folder row
		# in marks such a build may not strip (B13 round 38 C1447), or a --cwd run header or `debug: cwd` line
		# such a build may print in clear (B13 round 41 C2028), or a config path other than the default, which a
		# build before C2063 prints in clear (B13 round 42 ruling 147, C2230 with C2284), or a provider word the
		# free-text cut changes, which a build before C1862 or ruling 146 prints in clear (B13 round 43 ruling 160,
		# C2498).
		if [ "$src" -eq 0 ] && [ -s "$REPORT_PATH" ] && [ "$other" -eq 1 ] && { report_split_lines || report_new_marks || report_cwd_lines || report_config_lines || report_provider_lines; }; then
			warn "agentsync setup-report was not kept: $SPLIT_WHY"
			rm -f "$REPORT_PATH" # never left in the report's place, should the fallback fail too
			why="the installed agentsync, another build, $SPLIT_HOW"
		elif [ "$src" -eq 0 ] && [ -s "$REPORT_PATH" ] && ! report_recut "$other"; then
			warn "could not cut paths in another home from the agentsync setup-report"
			rm -f "$REPORT_PATH"
			why="this checkout could not cut the agentsync setup-report again"
		elif [ "$src" -eq 0 ] && [ -s "$REPORT_PATH" ]; then
			REPORT_BY=agentsync
			say "report: $REPORT_PATH (agentsync setup-report)"
			step_end "done" 0 agentsync
			return 0
		elif [ "$src" -eq 0 ]; then
			warn "agentsync setup-report exited 0 but wrote no $REPORT_PATH"
			why="agentsync setup-report wrote no report"
		else
			warn "agentsync setup-report failed ($(rc_meaning "$src")): $(printf '%s' "$out" | tail -1)"
			why="agentsync setup-report failed with exit $src"
		fi
	fi
	if write_fallback_report "$rc" "$why"; then
		say "report: $REPORT_PATH (shell fallback: $why)"
		step_end "done" 0 fallback
		return 0
	fi
	warn "could not write the setup report $REPORT_PATH"
	step_end failed 1
	return 1
}

# The report of an attempt started by a copy of the prompt that does not match this installer (older, naming no
# version, or newer: B13 round 5 F18) is written to its own file, so the
# setup-report.md of the last attempt that was not stopped keeps its bytes, as bring-back.md does. Its first
# line says not to send it, and names that report only where one exists (B13 round 3 R17). Written after the
# report's redaction, so it names no path under this home but as ~/.
# Nor does its end invite sending it (B13 round 4 Q10, Q18): the "Send it:" line and the issue link are
# dropped here, not by the writer, so an agentsync older than this installer (a stopped copy stops before the
# install) and the shell fallback are covered alike. Both links start with ISSUE_URL, written after redaction;
# index() and LC_ALL=C read them byte for byte. An earlier run's "bring back:" and issue link lines, quoted in
# the report's install.out tail, go too, with one line saying so in their place, and the Redaction legend's
# "Read the report before sending it: a..." reads "A..." (B13 round 5 F16, F7): a field Mac has an earlier run.
# Its NEXT line stays: it invites no sending, the Installer section counts it, and install.out never holds a
# --report-only run's NEXT, the one that names bring-back.md (B13 round 6 G14).
# The closing line has a blank line of its own: the one held before the dropped issue link is never printed, and
# without it Markdown reads the closing line into the Redaction part (B13 round 6 G18).
# Two reads of the report. The first counts the lines left out of the install.out embed, between its
# "<details><summary>the last N line(s) of ..." line and "</details>", and the second says so in that summary
# line, at the end of the renderer's bracket ("; K of them left out: the bring-back and issue link lines"): the
# fence holds fewer lines than N (G16). Inside it, so the bracket, which says whose output all N lines are, is
# not read as why K were left out, and with no "an earlier run's": K can span runs (B13 round 12 N22); the
# fence's one marker line is number-neutral for the same reason (B13 round 13 O70). An
# older summary wording is left as it is. The second read also gives the summary F20's label where the agentsync that rendered the report is
# older than F20 (a stopped copy stops before step 2 reinstalls it): only where the report's own Summary says
# no run of this attempt is in install.out's tail, as the renderer's condition is, and with its two texts (G17).
# And an agentsync older than c6aa4485 (B13 round 8 J18) read the install.commit warn of a stopped copy as
# unexpected and printed doctor's "re-run install.sh" fix, while the report's NEXT says to copy the prompt again
# (B13 round 9 K21). A shim for those renderers, in the newer one's words: a "[warn] install.commit — " line of the
# Doctor part that holds ", but the checkout at " and " (fix: " ends in "(expected: STOPPED_COPY_WARN)" instead
# of its fix, the Doctor header gains (or counts in) the note on expected warns, and the Summary's doctor line
# moves "install.commit warn" from its unexpected list to its expected one. Only that old wording is changed: a
# newer renderer never lists the warn as unexpected for a stopped copy, and on_exit runs this only for one.
# The reason the report of this attempt's own step 1 stop gives install.commit's warn, which the older installed
# build lists as unexpected: nothing reinstalled it (B13 round 16 T11; older_report_rewrite step1)
STEP1_STOP_WARN="step 1 stopped this attempt before step 2 reinstalls agentsync"
STOPPED_COPY_WARN="the installer stopped this copy in step 1, before step 2 reinstalls agentsync" # setup_report._STOPPED_COPY_WARN (a test keeps them equal)
# A Doctor header beside that reason ends "nothing for this setup to do" plus these words, whichever renderer wrote
# it: the shim's own note and a renderer from J18 up to K24 wrote the bare words (B13 round 10 L19, L39).
STOPPED_COPY_BEYOND=" beyond the report's NEXT line (the fresh copy of the prompt reinstalls in its step 2)" # setup_report._STOPPED_COPY_BEYOND (a test keeps them equal)
# An older renderer's Summary prompt line gives one reason for the stop and its Run metadata names its own prompt
# version: the stop line names two reasons (B13 round 9 K18) and this installer's version (B13 round 10 L18, L24).
# An older renderer's Summary "- friction (attempt N): K event line(s): ..." line that counts only these kinds,
# with no legacy lines, is dropped, as a renderer from 78500114 on never writes it: it said no more than the
# agent-friction line, often "1 error, 1 finished" beside "failed at step 1" (B13 round 12 N20, round 13 O20).
STOPPED_COPY_QUIET_KINDS="error deviation prompt finished" # setup_report.PROBLEM_KINDS and "finished" (a test keeps them equal)
# An older renderer's Installer table shows the raw install.log notes of these steps, and its doctor names a held
# listing "deletions held (held at its last walk ...)": a renderer from 476b7dfd (round 13 O3) and 8045aeca (O36)
# on writes these words. The table's result cell is mapped only where its bracket is exactly a known token (", rc
# N" before it kept), and the table is padded again as _step_table pads it (B13 round 14 Q27). One line each:
# "<step> <token> <words>".
STOPPED_STEP_WORDS="launcher not-requested background sync was not asked for
launcher up-to-date already up to date
launcher kept the installed launcher is kept: no developer tools to rebuild it
launcher no-launcher no launcher: no developer tools and no --launcher PATH
agent not-requested background sync was not asked for
agent no-sources no folders to sync
agent status-failed agentsync status reported failures
wait not-requested background sync was not asked for
wait no-sources no folders to sync
wait status-failed agentsync status reported failures
wait agent-failed the agent step failed
report agentsync agentsync's report
report fallback the installer's fallback report
status fail-lines agentsync status reported [FAIL] lines
status tcc-pending its only [FAIL] lines were a macOS Allow still to be clicked (the [FAIL] line names it)
status status-error agentsync status exited with no [FAIL] line
status timeout stopped at its limit
doctor fail-lines agentsync status reported [FAIL] lines
doctor tcc-pending its only [FAIL] lines were a macOS Allow still to be clicked (the [FAIL] line names it)
doctor status-error agentsync status exited with no [FAIL] line
doctor timeout stopped at its limit" # setup_report._STEP_NOTE_WORDS less helpers (a test keeps them equal)
# The Installer output paragraph's sentence on a person's fix: line, which a renderer before ba5e253f lacks (B13
# round 16 T23): it goes after STOPPED_NEXT_STEP, whose full stop becomes a semicolon.
STOPPED_NEXT_STEP=" before install.sh's own next step. "
STOPPED_FIX_LINE="a fix: on a [FAIL] line of a run whose stopping [FAIL] lines are all the person's is not (that run's NEXT says so)." # setup_report._installer_section (a test keeps them equal)
STOPPED_HELD_OLD="(held at its last walk: the Summary's Loop line says whether a WAITING ON YOU line still holds it)"
STOPPED_HELD_R33="(as of its last walk: the Summary's Loop line says whether a WAITING ON YOU line still names it)"
STOPPED_HELD_NOW="(as of its last walk: the Summary's Loop line says whether a WAITING ON YOU line still names it; if that line says not read, ~/.local/bin/agentsync status says)" # doctor.LISTING_YOURS_REPORT_NOTE (a test keeps them equal)
# The advice a renderer before B13 round 33 C718 gives a cut report in a stopped copy too, around its install.sh
# path (setup_report._IDLE_AGAIN), and the words a stopped copy has in its place (_STOPPED_NOT_SENT; B13 round 35
# C916)
STOPPED_IDLE_HEAD='write the report again when this Mac is idle (`' # setup_report._IDLE_AGAIN's head (a test keeps them equal)
STOPPED_IDLE_TAIL=' --report-only`) before sending it' # setup_report._IDLE_AGAIN's tail (a test keeps them equal)
STOPPED_NOT_SENT="this copy is not for sending" # setup_report._STOPPED_NOT_SENT (a test keeps them equal)
# An older renderer gives two runs started in one second one id, where a renderer from 3b47e3e7 on (and the shell's
# strip_run_pids) numbers the later ones <stamp>.2, .3 over install.log in its order (B13 round 12 N21). A stopped
# copy is rendered by the older installed agentsync, so this gives its report those labels (B13 round 13 O21):
# the Installer headings, the Every-run rows and the open-run lines (the k-th of a stamp shown is the k-th of that
# stamp's last runs in install.log, as many as are shown), the raw install.log lines (each shown run takes its
# install.log line count, the last the rest: the current run may log after the render), the install.out tail's
# "# run=" headers (the last ones of install.out), both lead-ins' "numbered .2 on" clause, and the Summary's retry
# line and the doctor's first-sync note (the run whose end rc matches, or that logged its status step; else the
# last of the stamp). Only where the report holds no numbered label and install.log has a shared second: a newer
# renderer's labels are left as they are, and only its Summary and sync lines pass through named() below (one
# from 3b47e3e7 up to 878ebc7e numbers runs but names none: B13 round 15 S19). Reads the report on stdin.
# The Summary's "the install run of <start>" (the first sync's install.log clause, or install.out's) gains
# ", run <label>" when that run's stamp is shared, as the renderer's _run_named does since 878ebc7e: the run is
# the last of that start time that logged a first sync, or that is no list (B13 round 14 Q26).
stopped_run_labels() {
	# only a log it reads and a regular install.out: a getline from a FIFO waits forever (B13 round 49 C3700)
	LC_ALL=C awk -v file="$(! setup_log_read || printf '%s' "$SETUP_LOG")" \
		-v outf="$([ ! -f "$INSTALL_OUT" ] || printf '%s' "$INSTALL_OUT")" '
		function labelled(st, k) { return (st SUBSEP k) in ord ? label[ord[st, k]] : st }
		function named(t,    out, k, pre, rest, T, after, want, r, j, x) {
			out = ""
			while ((k = index(t, "the install run of ")) > 0) {
				pre = substr(t, 1, k - 1); rest = substr(t, k + 19); T = substr(rest, 1, 20); after = substr(rest, 21)
				out = out pre "the install run of " T; t = after
				if (T !~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z$/ || index(after, ", run ") == 1) continue
				want = substr(pre, length(pre) - 13); r = ""
				for (j = 1; j <= nr; j++) { x = seq[j]; if (began[x] == T && (want == "(install.log: " ? fs[x] : !lst[x])) r = x }
				if (r == "") for (j = 1; j <= nr; j++) { x = seq[j]; if (began[x] == T && !lst[x]) r = x }
				if (r != "" && runs[substr(r, 1, 16)] > 1) out = out ", run " label[r]
			}
			return out t
		}
		function swap(line, at, n, to) { return substr(line, 1, at - 1) to substr(line, at + n) }
		BEGIN {
			sp = "[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z"
			id = "run=" sp "-[0-9]+"
			while (file != "" && (getline ln < file) > 0)
				if (match(ln, id)) {
					r = substr(ln, RSTART + 4, RLENGTH - 4); st = substr(r, 1, 16)
					if (!(r in label)) { k = ++runs[st]; label[r] = k == 1 ? st : st "." k; ord[st, k] = r; seq[++nr] = r }
					lines[r]++
					if (index(ln, " start install.sh ")) { split(ln, f, " "); began[r] = f[1]; if (index(ln, "--list-folders")) lst[r] = 1 }
					if (index(ln, " step=first-sync ")) fs[r] = 1
					if (match(ln, / end rc=[0-9]+/)) endrc[r] = substr(ln, RSTART + 8, RLENGTH - 8)
					if (index(ln, " step=status ")) doc[r] = 1
				}
			close(file)
			while (outf != "" && (getline ln < outf) > 0) if (index(ln, "# run=") == 1 && match(ln, "^# " id)) oh[++no] = substr(ln, 7, RLENGTH - 6)
			close(outf)
		}
		{ L[++n] = $0 }
		END {
			shared = 0; numbered = 0
			for (st in runs) if (runs[st] > 1) shared = 1
			for (i = 1; i <= n; i++) if (match(L[i], sp "\\.[0-9]")) numbered = 1
			if (!shared) { for (i = 1; i <= n; i++) print L[i]; exit }
			# a renderer from 3b47e3e7 up to 878ebc7e numbers the runs but names none in its Summary: no relabel
			# (the list run would be numbered twice), but the Summary and sync lines still gain ", run <label>"
			# (B13 round 15 S19)
			if (numbered) {
				sec = ""
				for (i = 1; i <= n; i++) {
					t = L[i]
					if (index(t, "## ") == 1) sec = t
					if (sec == "## Summary" || index(t, "- sync: ") == 1 || index(t, "- first sync: ") == 1) t = named(t)
					print t
				}
				exit
			}
			# the first read: how many of each stamp the report shows, in each place
			sec = ""; blk = ""
			for (i = 1; i <= n; i++) {
				t = L[i]
				if (index(t, "## ") == 1) { sec = t; blk = "" }
				if (sec != "## Installer") continue
				if (index(t, "<details><summary>raw install.log lines") == 1) blk = "raw"
				else if (index(t, "<details><summary>the last ") == 1) blk = "out"
				else if (t == "</details>") blk = ""
				if (blk == "out" && match(t, "^# run=" sp "( |$)")) nh++
				else if (blk == "raw" && match(t, "run=" sp "([^0-9A-Za-z_.-]|$)")) raw[substr(t, RSTART + 4, 16)]++
				else if (match(t, "^run " sp ": ")) hd[substr(t, 5, 16)]++
				else if (match(t, "^- run " sp "[:, ]")) op[substr(t, 7, 16)]++
				else if (match(t, "^\\| " sp " \\|")) rw[substr(t, 3, 16)]++
			}
			for (st in hd) if (runs[st] > 1) dhd = 1
			for (st in rw) if (runs[st] > 1) drw = 1
			# the open runs of each stamp, in order: those with no end line
			for (st in runs) for (k = 1; k <= runs[st]; k++) if (!(ord[st, k] in endrc)) opn[st, ++nop[st]] = k
			sec = ""; blk = ""
			for (i = 1; i <= n; i++) {
				t = L[i]
				if (index(t, "## ") == 1) { sec = t; blk = "" }
				if (sec == "## Installer") {
					if (index(t, "<details><summary>raw install.log lines") == 1) blk = "raw"
					else if (index(t, "<details><summary>the last ") == 1) blk = "out"
					else if (t == "</details>") blk = ""
					if (blk == "out" && match(t, "^# run=" sp "( |$)")) {
						j = no - nh + (++ch); r = j >= 1 ? oh[j] : ""
						if (r in label) t = swap(t, 7, 16, label[r])
					} else if (blk == "raw" && match(t, "run=" sp "([^0-9A-Za-z_.-]|$)")) {
						st = substr(t, RSTART + 4, 16); at = RSTART + 4
						if (!(st in cur)) { cur[st] = runs[st] - hd[st] + 1; left[st] = lines[ord[st, cur[st]]] }
						while (left[st] < 1 && cur[st] < runs[st]) { cur[st]++; left[st] = lines[ord[st, cur[st]]] }
						left[st]--
						if (hd[st] >= 1 && cur[st] >= 1) t = swap(t, at, 16, labelled(st, cur[st]))
					} else if (match(t, "^run " sp ": ")) {
						st = substr(t, 5, 16); k = runs[st] - hd[st] + (++sh[st])
						if (k >= 1) t = swap(t, 5, 16, labelled(st, k))
					} else if (match(t, "^- run " sp "[:, ]")) {
						st = substr(t, 7, 16); k = nop[st] - op[st] + (++so[st])
						if (k >= 1) t = swap(t, 7, 16, labelled(st, opn[st, k]))
					} else if (match(t, "^\\| " sp " \\|")) {
						st = substr(t, 3, 16); k = runs[st] - rw[st] + (++sr[st])
						if (k >= 1) t = swap(t, 3, 16, labelled(st, k))
					} else if (match(t, /run ids without their process id\):$/) && !index(t, "numbered .2 on")) {
						if (index(t, "Every run, oldest first") == 1 ? drw : dhd)
							t = substr(t, 1, length(t) - 2) ", numbered .2 on for runs started in one second):"
					}
				}
				# the run a Summary or doctor sentence names: its end rc, or its status step
				if (match(t, " run " sp " exited [0-9]+")) {
					at = RSTART + 5; st = substr(t, at, 16); rc = substr(t, at + 24, RLENGTH - 29); k = 0
					for (j = 1; j <= runs[st]; j++) if (endrc[ord[st, j]] == rc) k = j
					t = swap(t, at, 16, labelled(st, k ? k : runs[st]))
				}
				if (match(t, "doctor before its first sync \\(run " sp "\\)")) {
					at = RSTART + RLENGTH - 17; st = substr(t, at, 16); k = 0
					for (j = 1; j <= runs[st]; j++) if (ord[st, j] in doc) k = j
					t = swap(t, at, 16, labelled(st, k ? k : runs[st]))
				}
				if (sec == "## Summary" || index(t, "- sync: ") == 1 || index(t, "- first sync: ") == 1) t = named(t)
				print t
			}
		}'
}
# The install.sh a report names for its rerun: skill.INSTALL_SH, setup_report's INSTALL_SH (a test keeps them equal)
# shellcheck disable=SC2088 # the ~ is printed, for the reader's shell to expand
REPORT_INSTALL_SH="~/src/agent-context-sync/scripts/install.sh"
# Facts older_report_rewrite reads where the renderer reads them (B13 round 17 U27, U28), as files with no
# agentsync: OR_LASTRUN, the last install.sh run that reached an install step (a --list-folders run, or one a
# usage error stopped, logs commit=- and says nothing of the installed copy), "commit <c>[ tree <t> (...)]" or
# "no commit read", empty with none, as setup_report._installed_where words it; OR_FETCH, the checkout's
# FETCH_HEAD as _last_fetch words it, empty when it cannot be read; OR_FSSTART, the start time of the last run
# with a first-sync step. DIR: the checkout the report's fetch line names (B13 round 18 V91: the date of install.sh's
# own checkout went on another checkout's line); empty, OR_FETCH stays empty and the line keeps its undated words.
older_report_facts() { # DIR
	local d="$1" paths=() p rel common best="" bm=-1 m z
	OR_LASTRUN="" OR_FETCH="" OR_FSSTART="" OR_RUNKINDS=""
	if setup_log_read; then
		# OR_RUNKINDS: each run in log order, L for a --list-folders run (its step=list-folders line, as
		# setup_report.InstallRun.list_only reads it), I for any other (B13 round 37 ruling 123, C1226)
		IFS='|' read -r OR_LASTRUN OR_FSSTART OR_RUNKINDS < <(LC_ALL=C awk '
			match($0, / run=[^ ]+ /) { r = substr($0, RSTART + 5, RLENGTH - 6) }
			index($0, " start install.sh ") {
				st[r] = $0; at[r] = $1
				if (!(r in seen)) { seen[r] = 1; ord[++nr] = r }
			}
			match($0, / step=[^ ]+ /) {
				s = substr($0, RSTART + 6, RLENGTH - 7)
				if (s != "report" && s != "list-folders") real = r
				if (s == "first-sync") fs = r
				if (s == "list-folders") lst[r] = 1
			}
			END {
				kinds = ""
				for (i = 1; i <= nr; i++) kinds = kinds (lst[ord[i]] ? "L" : "I")
				w = ""
				if (real != "" && (real in st)) {
					c = v(st[real], "commit"); t = v(st[real], "tree")
					if (t == "" && match(st[real], / commit=[^ ]+-dirty dirty [0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]+/)) { t = substr(st[real], RSTART, RLENGTH); sub(/.* /, "", t) }
					if (c == "-") w = "no commit read"
					else if (c != "") w = "commit " c (t != "" ? " tree " t " (the SHA-256 prefix of `git diff HEAD` in that checkout)" : "")
				}
				printf "%s|%s|%s\n", w, (fs != "" && (fs in at)) ? at[fs] : "", kinds
			}
			function v(l, k) { if (!match(l, " " k "=[^ ]*")) return ""; return substr(l, RSTART + length(k) + 2, RLENGTH - length(k) - 2) }
		' "$SETUP_LOG" 2>/dev/null) || true
	fi
	# a worktree's FETCH_HEAD is its own, but origin/main is shared: the newer of the two dates it
	if [ -z "$d" ]; then
		return 0
	elif [ -d "$d/.git" ]; then
		paths=("$d/.git/FETCH_HEAD")
	elif [ -e "$d/.git" ] && /usr/bin/xcode-select -p >/dev/null 2>&1; then # no git shim's install dialog
		rel="$(GIT_OPTIONAL_LOCKS=0 git -C "$d" rev-parse --git-path FETCH_HEAD 2>/dev/null)" || return 0
		common="$(GIT_OPTIONAL_LOCKS=0 git -C "$d" rev-parse --git-common-dir 2>/dev/null)" || return 0
		case "$rel" in /*) ;; *) rel="$d/$rel" ;; esac
		case "$common" in /*) ;; *) common="$d/$common" ;; esac
		paths=("$rel" "$common/FETCH_HEAD")
	else
		return 0
	fi
	for p in "${paths[@]}"; do
		[ -e "$p" ] || [ -L "$p" ] || continue
		m="$(/usr/bin/stat -f %m "$p" 2>/dev/null)" || return 0
		[ "$m" -le "$bm" ] || { bm="$m" best="$p"; }
	done
	if [ -z "$best" ]; then
		OR_FETCH="no fetch since the clone"
		return 0
	fi
	z="$(/usr/bin/stat -f %z "$best" 2>/dev/null)" || return 0
	m="$(TZ=UTC0 /usr/bin/stat -f %Sm -t %Y-%m-%dT%H:%M:%SZ "$best" 2>/dev/null)" || return 0
	if [ "$z" = 0 ]; then
		OR_FETCH="the checkout's last fetch, $m, failed; origin/main is from an earlier fetch"
	else
		OR_FETCH="as of the checkout's last fetch, $m"
	fi
	return 0
}
# The rewrite of a report an agentsync older than this checkout rendered (stopped_report_note's, above), on
# stdout, MODE copy or step1. "copy" is a stopped copy's: everything above. "step1" is the report of this
# attempt's own step 1 stop, which the installed build renders too, as nothing reinstalled it (B13 round 16
# T11; on_exit names when): only the renderer-only words (the counts, the quiet friction line, the Installer
# table's tokens and its fix: sentence, the Status words), install.commit moved to the Summary's expected list
# with STEP1_STOP_WARN, and three shims for the stop (step1_stop_facts): its cause in the outcome's computed
# bracket, the expected-turns line, and the stopped app's source FAILs in the doctor line's "from the sign-in
# stop" bucket, as setup_report._sign_in_stop_fails takes them. Its Loop NEXT and Doctor part stay as the
# installed build wrote them: doctor stays one build (a checkout's renderer over an old install mixed two
# builds, §16.111 Q27).
older_report_rewrite() { # MODE
	local named cp=0 note="${S1_NOTE:-}" apps="${S1_APPS:-}" cause="${S1_CAUSE:-}" turns="${S1_TURNS:-}" item="${S1_ITEM:-}"
	local cmd="${S1_CMD:-}" at="${S1_AT:-}" fline="${S1_FLINE:-}" one="${S1_ONE:-}"
	[ "$1" != copy ] || { cp=1 note="" apps="" cause="" turns="" item="" cmd="" at="" fline="" one=""; }
	# the checkout the undated fetch line names ("checkout <dir> @ ", "checkout <dir> (editable) @ "), as the
	# renderer dates the folder it was installed from: that folder when it is one here, else no date (a
	# redacted or missing path keeps the older words, which are true)
	named="$(LC_ALL=C awk 'index($0, "(as of the checkout\047s last fetch)") && (i = index($0, "checkout ")) {
		p = substr($0, i + 9); j = index(p, " @ ")
		if (j) { p = substr(p, 1, j - 1); sub(/ \(editable\)$/, "", p); print p }
		exit
	}' "$REPORT_PATH" 2>/dev/null || true)"
	case "$named" in \~) named="$HOME" ;; \~/*) named="$HOME/${named#\~/}" ;; esac
	[ -n "$named" ] && [ -d "$named" ] || named=""
	older_report_facts "$named"
	LC_ALL=C STEPWORDS="$STOPPED_STEP_WORDS" OR_LASTRUN="$OR_LASTRUN" OR_FETCH="$OR_FETCH" OR_FSSTART="$OR_FSSTART" OR_RUNKINDS="$OR_RUNKINDS" awk \
		-v cp="$cp" -v s1note="$note" -v s1apps="$apps" -v s1item="$item" -v inst="$REPORT_INSTALL_SH" \
		-v s1cmd="$cmd" -v s1at="$at" -v s1fline="$fline" -v s1one="$one" \
		-v s1cause="$cause" -v s1turns="$turns" -v w1="$STEP1_STOP_WARN" -v u="$ISSUE_URL" -v r="Read the report before sending it: a" \
		-v gone="(earlier runs' bring-back and issue link lines are left out of this report)" \
		-v el="issue link (an earlier run's, not shown" -v nsw="its NEXT was not started: the report's time budget was used up" \
		-v saw=" (what the agent saw)</summary>" -v was=" (earlier attempts' install.sh output: " \
		-v w="$STOPPED_COPY_WARN" -v b="$STOPPED_COPY_BEYOND" -v compat="$SETUP_PROMPT_COMPAT" \
		-v changed=", or the --log-start value was changed" -v quietkinds=" $STOPPED_COPY_QUIET_KINDS " \
		-v heldold="$STOPPED_HELD_OLD" -v heldr33="$STOPPED_HELD_R33" -v heldnow="$STOPPED_HELD_NOW" -v nextstep="$STOPPED_NEXT_STEP" -v fixline="$STOPPED_FIX_LINE" \
		-v idlehead="$STOPPED_IDLE_HEAD" -v idletail="$STOPPED_IDLE_TAIL" -v notsent="$STOPPED_NOT_SENT" '
		function load(    m, i, ws, p, q, rest) { # words[step, token]: one "<step> <token> <words>" a line (not -v: a newline)
			m = split(ENVIRON["STEPWORDS"], ws, "\n")
			for (i = 1; i <= m; i++) {
				p = index(ws[i], " "); rest = substr(ws[i], p + 1); q = index(rest, " ")
				words[substr(ws[i], 1, p - 1), substr(rest, 1, q - 1)] = substr(rest, q + 1)
			}
		}
		BEGIN {
			load()
			one["were"] = "was"; one["are"] = "is"; one["have"] = "has"; one["end"] = "ends"
			one["keep"] = "keeps"; one["hold"] = "holds"; one["name"] = "names"
		}
		function trim(x) { sub(/^ +/, "", x); sub(/ +$/, "", x); return x }
		function ulen(x) { gsub(/[\200-\277]/, "", x); return length(x) } # characters, as Python counts them
		function fill(x, w,    i) { for (i = ulen(x); i < w; i++) x = x " "; return x }
		function lfill(x, w,    i, p) { p = ""; for (i = ulen(x); i < w; i++) p = p " "; return p x }
		function dashes(w,    x) { x = ""; while (w-- > 0) x = x "-"; return x }
		# setup_report._item_what for a step 1 error\047s what-text, by characters as Python counts them (B13
		# round 19 W25): the older build cut it to 220 with its "prompt vN, <agent>: " prefix, before git\047s reason
		function upre(s, n,    i, k) { # the first n characters of s
			k = 0
			for (i = 1; i <= length(s); i++) if (substr(s, i, 1) !~ /[\200-\277]/) { if (k == n) return substr(s, 1, i - 1); k++ }
			return s
		}
		function shorten(s, lim,    cut) { # setup_report._shorten
			gsub(/[ \t]+/, " ", s); sub(/^ /, "", s); sub(/ $/, "", s)
			if (ulen(s) <= lim) return s
			cut = upre(s, lim - 1)
			if (substr(s, length(cut) + 1, 1) != " " && index(cut, " ")) sub(/ [^ ]*$/, "", cut)
			sub(/ +$/, "", cut)
			return cut "\342\200\246"
		}
		# where setup_report._FAILED_EXIT_RE first matches w ("... failed (exit 1): ", "exited 128:", "(exit 1):",
		# "failed with exit code 2:", "rc=1:", "returned 1:"), 0 for nowhere: by hand, as awk has no lazy match
		function fail_at(w,    i, n, s, b, k, c, seg, d) {
			n = length(w)
			for (i = 1; i <= n; i++) {
				b = (i == 1 || substr(w, i - 1, 1) !~ /[A-Za-z0-9_]/)
				s = substr(w, i)
				k = 0
				if (b && match(s, /^(failed|exited|returned)/) && substr(s, RLENGTH + 1, 1) !~ /[A-Za-z0-9_]/) k = RLENGTH
				else if (substr(s, 1, 5) == "(exit" && substr(s, 6, 1) !~ /[A-Za-z0-9_]/) k = 5
				if (k && (c = index(substr(s, k + 1), ":"))) { # up to 24 more, then digits, ")" and blanks
					seg = substr(s, k + 1, c - 1); sub(/[ \t]+$/, "", seg); sub(/\)$/, "", seg)
					if (match(seg, /[0-9]+$/) && RSTART - 1 <= 24) return i
				}
				if (b && match(s, /^(exit([ \t]+(code|status))?|rc)[ \t]*=?[ \t]*[0-9]+\)?[ \t]*:/)) return i
			}
			return 0
		}
		function item_what(w,    p, head) {
			gsub(/[ \t]+/, " ", w); sub(/^ /, "", w); sub(/ $/, "", w)
			if (!(p = fail_at(w))) return shorten(w, 220)
			if (ulen(w) <= 320) return w
			head = shorten(substr(w, 1, p - 1), 80)
			if (head == "") return shorten(w, 320)
			return head " " shorten(substr(w, p), 319 - ulen(head))
		}
		# the what-text without its "prompt vN, <agent>:" words, as parse_friction drops _STEP1_STATED_RE\047s match
		function unstate(w,    x, y, a, l) {
			x = w
			while (match(x, /^([ \t\047"]|\342\200[\230\231])/)) x = substr(x, RLENGTH + 1)
			if (tolower(substr(x, 1, 8)) != "prompt v" || !match(substr(x, 9), /^[0-9][0-9]?[0-9]?/)) return w
			x = substr(x, 9 + RLENGTH)
			if (x ~ /^[A-Za-z0-9_]/ || !match(x, /^[ ,:;-]+/)) return w
			# the agent may start inside that run, as the regex backtracks: "prompt v27,,:" is agent ","
			for (l = RLENGTH; l > 0; l--) {
				y = substr(x, l + 1)
				if (!match(y, /^[^: \t][^:]*:/)) continue
				a = substr(y, 1, RLENGTH - 1); sub(/[ \t]+$/, "", a)
				if (ulen(a) > 100) return w
				y = substr(y, RLENGTH + 1)
				while (match(y, /^([ \t\047"]|\342\200[\230\231])/)) y = substr(y, RLENGTH + 1)
				return y
			}
			return w
		}
		function row_what(row,    n, f) { # the report\047s own (redacted) friction row: "", unless it splits in five
			n = split(row, f, / [|] /)
			if (n != 5 || f[2] != "step 1" || f[3] != "error") return ""
			return item_what(unstate(f[4]))
		}
		function cut_item(line,    pre, j, tail) { # an Items line the older build cut before " → ", whole
			pre = "- F" s1fline " \302\267 step 1 \302\267 error \302\267 "
			if (s1what == "" || index(line, pre) != 1) return line
			if ((j = index(line, "\342\200\246 \342\206\222 "))) tail = substr(line, j + 3)
			else if (ends(line, "\342\200\246")) tail = ""
			else return line
			return pre s1what tail
		}
		# the helpers step note not-built-<names> as setup_report._helpers_note words it (a test keeps them
		# equal), "" for any other token (B13 round 18 V6)
		function not_built(tok,    n, a, i, what, head, ws, hs) {
			if (tok !~ /^not-built-[a-z]+(\+[a-z]+)*$/) return ""
			n = split(substr(tok, 11), a, "+")
			for (i = 1; i <= n; i++) {
				if (a[i] == "ocr") { what = "the OCR helper"; head = "\"OCR helper:\"" }
				else if (a[i] == "media") { what = "the media helper"; head = "\"media helper:\"" }
				else if (a[i] == "speech") { what = "the speech helper"; head = "\"speech:\"" }
				else return ""
				ws = ws (i == 1 ? "" : i == n ? " and " : ", ") what
				hs = hs (i == 1 ? "" : i == n ? " and " : ", ") head
			}
			if (n == 1) return "not ready: " ws "; its " hs " line in install.out says why"
			return "not ready: " ws "; their " hs " lines in install.out say why"
		}
		function table(    i, k, c, ch, w1, w2, w3, tok, x) { # the Installer table buffered in tb[1..tn]
			for (; blank > 0; blank--) print ""
			ch = tn >= 3 && tb[2] ~ /^\|-+\|-+:\|-+\|$/
			for (i = 1; ch && i <= tn; i++) {
				if (i == 2) continue
				if (split(substr(tb[i], 3, length(tb[i]) - 4), c, " \\| ") != 3) { ch = 0; break }
				S[i] = trim(c[1]); N[i] = trim(c[2]); R[i] = trim(c[3])
				if (i > 2 && match(R[i], / \([^()]*\)$/)) {
					tok = substr(R[i], RSTART + 2, RLENGTH - 3)
					if ((S[i] SUBSEP tok) in words) { R[i] = substr(R[i], 1, RSTART) "(" words[S[i], tok] ")"; ch = 2 }
					else if (S[i] == "helpers" && (x = not_built(tok)) != "") { R[i] = substr(R[i], 1, RSTART) "(" x ")"; ch = 2 }
					# the words of round 18: a helper built that fails its probe is not "not built" (B13 round 19 W38)
					else if (S[i] == "helpers" && index(tok, "not built: the ") == 1) { R[i] = substr(R[i], 1, RSTART) "(not ready: " substr(tok, 12) ")"; ch = 2 }
				}
				# each cell: its "(s)" by its count, after the token lookup, which reads the token as written; the
				# table is padded again (B13 round 14 Q39 "listed N folders", round 16 T23)
				if (i > 2 && (x = plural_all(R[i])) != R[i]) { R[i] = x; ch = 2 }
				if (i > 2 && (x = plural_all(S[i])) != S[i]) { S[i] = x; ch = 2 }
			}
			if (ch == 2) {
				w1 = w2 = w3 = 0
				for (i = 1; i <= tn; i++) if (i != 2) {
					if (ulen(S[i]) > w1) w1 = ulen(S[i])
					if (ulen(N[i]) > w2) w2 = ulen(N[i])
					if (ulen(R[i]) > w3) w3 = ulen(R[i])
				}
				for (i = 1; i <= tn; i++)
					if (i == 2) print "|" dashes(w1 + 2) "|" dashes(w2 + 1) ":|" dashes(w3 + 2) "|"
					else print "| " fill(S[i], w1) " | " lfill(N[i], w2) " | " fill(R[i], w3) " |"
			} else for (i = 1; i <= tn; i++) print tb[i]
			tn = 0
		}
		function quiet(line,    c, n, a, i, x) { # a friction count line of quiet kinds only ("; N legacy" keeps it)
			if (index(line, "- friction (attempt ") != 1 || !index(line, " event line(s): ") || index(line, "; ")) return 0
			c = substr(line, index(line, " event line(s): ") + 16)
			if (c == "none") return 1
			n = split(c, a, ", ")
			for (i = 1; i <= n; i++) {
				x = a[i]
				if (!sub(/^[0-9]+ /, "", x) || !index(quietkinds, " " x " ")) return 0
			}
			return 1
		}
		function left(line) { return index(line, "Send it: ") == 1 || index(line, u) > 0 || index(line, "bring back: ") == 1 || index(line, el) == 1 }
		function old(line) { return index(line, "[warn] install.commit \342\200\224 ") == 1 && index(line, ", but the checkout at ") > 0 && index(line, " (fix: ") > 0 }
		function doctor_line(line, why,    k, p, i, j, a, m, items, rest, e, done) { # the Summary\047s, as c6aa4485 writes it
			k = split(substr(line, 11), p, " \302\267 "); e = 0; done = 0
			for (i = 2; i <= k; i++) {
				if (!done && p[i] ~ /^unexpected [0-9]+: /) {
					rest = substr(p[i], index(p[i], ": ") + 2); m = split(rest, a, ", "); items = ""
					for (j = 1; j <= m; j++) if (!done && a[j] == "install.commit warn") done = 1; else items = items (items == "" ? "" : ", ") a[j]
					if (done) p[i] = "unexpected " (substr(p[i], 12) - 1) (items == "" ? "" : ": " items)
				}
				if (p[i] ~ /^expected [0-9]+: /) e = i
			}
			if (!done) return line
			if (e) p[e] = "expected " (substr(p[e], 10) + 1) substr(p[e], index(p[e], ":")) "; install.commit (" why ")"
			line = "- doctor: " p[1] (e ? "" : " \302\267 expected 1: install.commit (" why ")")
			for (i = 2; i <= k; i++) line = line " \302\267 " p[i]
			return line
		}
		# A Doctor [FAIL] line of a source check under the CloudStorage folder of an app the step 1 list found
		# signed out (s1apps, its apps= tokens), as setup_report._sign_in_stop_fails takes them: its check name,
		# else "". By the redacted path the line names ("~/Library/CloudStorage/OneDrive-<org-1>/..."), never
		# the fix text; "another sync app" (other) names no folder.
		function stopped_fail(line,    name, k, prov, n, t, i, rest) {
			if (!match(line, /^\[FAIL\] source\.[^ ]+\.(listable|volume) \342\200\224 /)) return ""
			name = substr(line, 8, RLENGTH - 12); rest = substr(line, RSTART + RLENGTH)
			# the path is the detail\047s first ~/Library/CloudStorage/ one before the fix: v10\047s volume line
			# opens "File Provider root UUID not checked: ~/Library/..."
			if ((k = index(rest, " (fix: ")) > 0) rest = substr(rest, 1, k - 1)
			if (!(k = index(rest, "~/Library/CloudStorage/"))) return ""
			prov = tolower(substr(rest, k + 23)); k = index(prov, "/"); if (k) prov = substr(prov, 1, k - 1)
			n = split(s1apps, t, ",")
			for (i = 1; i <= n; i++) if (t[i] != "other" && t[i] != "" && (prov == t[i] || index(prov, t[i] "-") == 1)) return name
			return ""
		}
		# The Summary doctor line with those FAILs out of its unexpected list and in "from the sign-in stop (N
		# checks)", after the expected and yours parts, as the renderer orders and words them (B13 round 16
		# T20: a bare number after "stop" read as a name; round 17 U53, U81)
		function stop_bucket(line,    k, p, i, j, a, m, items, moved, nm, out, put) {
			k = split(substr(line, 11), p, " \302\267 "); moved = ""; nm = 0
			for (i = 2; i <= k; i++) if (p[i] ~ /^unexpected [0-9]+: /) {
				m = split(substr(p[i], index(p[i], ": ") + 2), a, ", "); items = ""
				for (j = 1; j <= m; j++) {
					if (a[j] ~ / FAIL$/ && (substr(a[j], 1, length(a[j]) - 5) in mv)) { moved = moved (nm++ ? ", " : "") a[j] }
					else items = items (items == "" ? "" : ", ") a[j]
				}
				p[i] = "unexpected " (substr(p[i], 12) - nm) (items == "" ? "" : ": " items)
			}
			if (!nm) return line
			out = "- doctor: " p[1]; put = 0
			for (i = 2; i <= k; i++) {
				if (!put && p[i] !~ /^(expected|yours) [0-9]+: /) { out = out " \302\267 from the sign-in stop (" pl(nm, "check") "): " moved; put = 1 }
				out = out " \302\267 " p[i]
			}
			return out (put ? "" : " \302\267 from the sign-in stop (" pl(nm, "check") "): " moved)
		}
		function ends(line, tail) { return length(line) >= length(tail) && substr(line, length(line) - length(tail) + 1) == tail }
		# where the no-first-sync words start in a Summary sync line, an older build\047s or lane RA\047s round 34 C817
		# form ("no install run"); NOFS their length
		function nofs_at(line,    j) {
			NOFS = 54
			if ((j = index(line, "no install.sh run with a first-sync step (install.log)"))) return j
			NOFS = 51
			return index(line, "no install run with a first-sync step (install.log)")
		}
		# An older renderer writes "(s)" beside a known count in the lines the current one words by the count (B13
		# round 14 Q39, Q42, Q43, Q81 and Q41, renderer only; round 15 S20): each keyed on the number in its
		# own line, and never inside a <details> block, which holds history (the install.out tail).
		function pl(n, w, many) { return n " " (n == 1 ? w : (many == "" ? w "s" : many)) }
		# Every "word(s)" or "word(ies)" outside <details> and ~~~ fences, by its count, as the current renderer
		# words them all (B13 round 15 S26; round 16 T23, T84, T18): the count is the nearest whole number
		# before it in its clause (back to a ";", "," or "("), at most three words before it, so "5 of 6
		# source(s)" goes by 6 and "2 legacy v4 line(s)" by 2 ("v4" is no number). A plural verb right after
		# it agrees with a count of 1 ("1 conversion was"). An "(s)" with no count in its clause stays. Run
		# at the print and on the Installer table cells, so quiet() and the Doctor header, which read the
		# old "(s)" forms, see them first.
		function plural_all(line,    out, pre, noun, ies, base, cl, i, c, m, ws, j, n, gap, w) {
			out = ""
			while (match(line, /[A-Za-z]+\((s|ies)\)/)) {
				pre = substr(line, 1, RSTART - 1); noun = substr(line, RSTART, RLENGTH); line = substr(line, RSTART + RLENGTH)
				ies = substr(noun, length(noun) - 4) == "(ies)"
				base = substr(noun, 1, length(noun) - (ies ? 5 : 3))
				cl = out pre
				for (i = length(cl); i > 0; i--) { c = substr(cl, i, 1); if (c == ";" || c == "," || c == "(") break }
				m = split(substr(cl, i + 1), ws, " "); n = -1; gap = 0
				for (j = m; j >= 1 && gap <= 3; j--) { if (ws[j] ~ /^[0-9]+$/) { n = ws[j] + 0; break }; gap++ }
				if (n < 0) { out = out pre noun; continue }
				# "entry(ies)" (61474fdf) or "entr(ies)"
				if (ies && base ~ /y$/) base = substr(base, 1, length(base) - 1)
				out = out pre base (n == 1 ? (ies ? "y" : "") : (ies ? "ies" : "s"))
				if (n == 1 && match(line, /^ [a-z]+/) && (w = substr(line, 2, RLENGTH - 1)) in one)
					line = " " one[w] substr(line, RLENGTH + 1)
			}
			return out line
		}
		function fix(line, pat, at, n, to,    i) { # swap the first match of pat, from its at-th character
			if (!match(line, pat)) return line
			return substr(line, 1, RSTART - 1) to substr(line, RSTART + RLENGTH)
		}
		# The exclude-empty waits of the Summary, each up to the next one, by the count that opens it: the clauses
		# that are not "N word(s)" (a count in another clause, a pronoun); plural_all does the rest. The next
		# wait is looked for after the whole count, so "12 empty" is not read as a wait at its "2" (B13 round 16
		# T43), and v10\047s loop.py wrote "if they are meant" (T18).
		function counted(line,    k, seg, out, rest, n) {
			out = ""
			while (match(line, /[0-9]+ empty cloud folder/)) {
				out = out substr(line, 1, RSTART - 1); line = substr(line, RSTART)
				n = substr(line, 1, index(line, " ") - 1) + 0
				rest = index(line, " ")
				k = match(substr(line, rest), /[0-9]+ empty cloud folder/) ? rest + RSTART - 2 : length(line)
				seg = substr(line, 1, k); line = substr(line, k + 1)
				seg = fix(seg, "empty cloud folder\\(s\\) keep the listing", 0, n, n == 1 ? "empty cloud folder keeps the listing" : "empty cloud folders keep the listing")
				seg = fix(seg, "if (they|the folder\\(s\\)) are meant", 0, n, n == 1 ? "if the folder is meant" : "if the folders are meant")
				if (n == 1) seg = fix(seg, "\\(it adds (them|it) to that source", 0, n, "(it adds the folder to that source")
				if (match(seg, /which names the folder(\(s\)|s)?, up to five, and past five how to list the rest/))
					seg = substr(seg, 1, RSTART - 1) "which names the folder" (n == 1 ? "" : "s") (n > 5 ? ", up to five, and past five how to list the rest" : "") substr(seg, RSTART + RLENGTH)
				else if (match(seg, /which names the folder\(s\)/))
					seg = substr(seg, 1, RSTART - 1) "which names the folder" (n == 1 ? "" : "s") substr(seg, RSTART + RLENGTH)
				out = out seg
			}
			return out line
		}
		function status_one(line,    n) { # a Status unknown line of one folder: its own pronouns
			if (index(line, " 1 materialised-and-empty (1 of them still empty on this Mac, by their link count of 2)"))
				line = fix(line, "\\(1 of them still empty on this Mac, by their link count of 2\\)", 0, 1, "(still empty on this Mac, by its link count of 2)")
			# v10 (4a42af9) wrote "(1 of them with a link count of 2: no entry by the folder\047s own metadata)" (B13 round 16 T18)
			if (index(line, " 1 materialised-and-empty (1 of them with a link count of 2: "))
				line = fix(line, "\\(1 of them with a link count of 2: [^)]*\\)", 0, 1, "(still empty on this Mac, by its link count of 2)")
			# "its last walk listed all N file(s)": the current words (B13 round 15 S30, round 16 T23); a zero takes
			# the words of the live render, `its last walk had no file to list` (C2632), the ending " the mirror holds
			# for it" consumed with it, and so do the two later older zero forms, since every render that wrote one
			# put its holds clause before it (B13 round 43 C2425, round 44 C2639; round 45 C2841 with C2867, C2879)
			if (match(line, /its last walk listed all 0+ file\(s\) the mirror holds for it/) ||
				match(line, /its last walk listed every one of the 0+ files the mirror holds for it/) ||
				match(line, /its last walk had no file to list: the mirror holds none for it/))
				line = substr(line, 1, RSTART - 1) "its last walk had no file to list" substr(line, RSTART + RLENGTH)
			else if (match(line, /its last walk listed all [0-9]+ file\(s\)/)) {
				n = substr(line, RSTART + 25) + 0
				line = substr(line, 1, RSTART - 1) "its last walk listed " (n == 1 ? "the one file" : "every one of the " n " files") substr(line, RSTART + RLENGTH)
			}
			if (match(line, /; 1 of [0-9]+ checked; /)) {
				line = fix(line, "; none of them excluded in sources\\.toml now;", 0, 1, "; it is not excluded in sources.toml now;")
				line = fix(line, "; the mirror holds no file below them;", 0, 1, "; the mirror holds no file below it;")
			}
			return line
		}
		function prompt_line(line,    i, j, r, q) { # the copy note gains the stop line\047s second reason
			if (index(line, "- prompt: ") != 1 || index(line, changed)) return line
			if (!(i = index(line, " (older than the installer\047s v"))) i = index(line, " (newer than the installer\047s v")
			if (!i && !(i = index(line, "; older than the installer\047s v"))) i = index(line, "; newer than the installer\047s v")
			if (!i) return line
			r = substr(line, i + 2)
			if (!(j = index(r, ")"))) return line
			q = i + 1 + j
			return substr(line, 1, q - 1) changed substr(line, q)
		}
		# A cut report a renderer before B13 round 33 C718 wrote advises, in a stopped copy too, to write it again
		# "before sending it", and some forms then to send it as it is: the advice and its lead-in that weighs a
		# busy Mac give way to the copy\047s own words, and what follows it goes, a final full stop kept, as the
		# renderer words a stopped copy since C718 (B13 round 35 C916)
		# the load lead-in, by a regex: its word for the cores is no printed text of this installer (a report word)
		function last_load(s,    k, at) {
			k = 0; at = 0
			while (match(substr(s, at + 1), /that is (not )?above its core count/)) { k = at + RSTART; at += RSTART }
			return k
		}
		function idle_off(line,    i, pre, k) {
			if (!(i = index(line, idlehead)) || !index(substr(line, i), idletail)) return line
			pre = substr(line, 1, i - 1)
			if (ends(pre, "if this Mac was busy, ")) pre = substr(pre, 1, length(pre) - length("if this Mac was busy, "))
			else if (ends(pre, "if the Mac was busy, ")) pre = substr(pre, 1, length(pre) - length("if the Mac was busy, "))
			else if ((k = last_load(pre))) pre = substr(pre, 1, k - 1)
			return pre notsent (ends(line, ".") ? "." : "")
		}
		# a launchd job line an older renderer wrote at exit 124, a read that did not finish, as "not installed" or
		# "NOT loaded" (C916): its plist word, "" for none
		function bg_cut(x) {
			if (x == "not installed (no plist, not loaded: launchctl print exited 124)") return "absent"
			if (index(x, "plist present \302\267 NOT loaded (launchctl print exited 124; ") == 1) return "present"
			return ""
		}
		# the Summary\047s background sync line: such a job is not measured, as the renderer words it since C720
		function bg_line(line,    jb, i, x, n, rest) {
			for (jb in bgcut) for (i = 1; i <= 2; i++) {
				x = jb " " (i == 1 ? "not installed" : "plist present but not loaded")
				if (!(n = index(line, ": " x)) && !(n = index(line, "\302\267 " x))) continue
				n += (substr(line, n, 1) == ":" ? 2 : 3)
				rest = substr(line, n + length(x))
				if (rest == "" || rest ~ /^( \302\267 |[:;]| \()/) line = substr(line, 1, n - 1) jb " not measured" rest
			}
			return line
		}
		# A stopped copy of a report whose budget ran out before status started, as a renderer before B13 round 34
		# C820 wrote it (c93fcd96, ed901cd3, 4e0e8604): its lines take the current renderer\047s words by exact
		# strings, each in its own section (B13 round 36 C1108, ruling 115). No head note keys on them: the
		# evidence line such a copy shares with a current render cannot tell the two apart. An Environment probe
		# the budget skipped never ran, so it reads as _probe_ended words a spent budget
		function env_spent(line,    i, rest, sfx) {
			sfx = " exited 124: skipped: the report\047s time budget is used up"
			if (line == "- Xcode Command Line Tools: not measured (xcode-select -p" sfx ")")
				return "- Xcode Command Line Tools: not measured (the report\047s time limit was used up before xcode-select -p ran)"
			if (index(line, "- ") != 1 || !(i = index(line, ": ")) || !ends(line, sfx)) return line
			rest = substr(line, i + 2, length(line) - i - 1 - length(sfx))
			if (rest == "" || index(rest, " exited ")) return line
			return substr(line, 1, i + 1) "not measured (the report\047s time limit was used up before " rest " ran)"
		}
		# the secret scan\047s gitleaks words in lane RA\047s one bracket (C1020): never a second one after it
		function gl_one(line,    i, j, r) {
			if ((i = index(line, "gitleaks (version unknown) ("))) return substr(line, 1, i - 1) "gitleaks (version unknown; " substr(line, i + 28)
			if (!(i = index(line, "gitleaks, version not measured ("))) return line
			r = substr(line, i + 32)
			if (!(j = index(r, ") ("))) return line
			return substr(line, 1, i - 1) "gitleaks (version not measured, " substr(r, 1, j - 1) "; " substr(r, j + 3)
		}
		# the Summary doctor line\047s heartbeat warns whose Doctor line says deletions held, out of its unexpected
		# list and into the current renderer\047s not-judged part for a Loop line never read, before unexpected (C1109\047s
		# words, a stopped copy\047s: no idle tail), the counts fixed as stop_bucket fixes them; its bracket words are
		# the caller\047s: nsw for a spent budget, "it did not finish in time" for a cut status (B13 round 37 C1221, C1223),
		# and the Loop line\047s own NEXT bracket when only that read was cut (B13 round 38 ruling 123, C1409)
		function hb_move(line, why,    k, p, i, j, a, m, items, moved, nm, out, put) {
			k = split(substr(line, 11), p, " \302\267 "); moved = ""; nm = 0
			for (i = 2; i <= k; i++) if (p[i] ~ /^unexpected [0-9]+: /) {
				m = split(substr(p[i], index(p[i], ": ") + 2), a, ", "); items = ""
				for (j = 1; j <= m; j++) {
					if (a[j] in hbk) moved = moved (nm++ ? ", " : "") a[j]
					else items = items (items == "" ? "" : ", ") a[j]
				}
				p[i] = "unexpected " (substr(p[i], 12) - nm) (items == "" ? "" : ": " items)
				break
			}
			if (!nm) return line
			out = "- doctor: " p[1]; put = 0
			for (i = 2; i <= k; i++) {
				if (!put && p[i] ~ /^unexpected [0-9]+/) { out = out " \302\267 not judged (the Loop line was not read: " why ") " nm ": " moved; put = 1 }
				out = out " \302\267 " p[i]
			}
			return out
		}
		# the Summary doctor line\047s helper warns whose Doctor line is ed901cd3\047s probe time-out, out of its
		# unexpected list and into the current renderer\047s not-judged part for a helper that did not answer
		# (setup_report._helper_late_head, a stopped copy\047s words), after any Loop part and before unexpected
		# (B13 round 38 ruling 123, C1410; never swiftc\047s build time-out, and no head-note sentence)
		function late_move(line,    k, p, i, j, a, m, items, moved, nm, out, put) {
			k = split(substr(line, 11), p, " \302\267 "); moved = ""; nm = 0
			for (i = 2; i <= k; i++) if (p[i] ~ /^unexpected [0-9]+: /) {
				m = split(substr(p[i], index(p[i], ": ") + 2), a, ", "); items = ""
				for (j = 1; j <= m; j++) {
					if (a[j] in latek) moved = moved (nm++ ? ", " : "") a[j]
					else items = items (items == "" ? "" : ", ") a[j]
				}
				p[i] = "unexpected " (substr(p[i], 12) - nm) (items == "" ? "" : ": " items)
				break
			}
			if (!nm) return line
			out = "- doctor: " p[1]; put = 0
			for (i = 2; i <= k; i++) {
				if (!put && p[i] ~ /^unexpected [0-9]+/) { out = out " \302\267 not judged (the " latewho " did not answer in time: " notsent ") " nm ": " moved; put = 1 }
				out = out " \302\267 " p[i]
			}
			return out
		}
		FNR == 1 { sec = "" }
		NR == FNR {
			if (index($0, "## ") == 1) sec = $0
			if (sec == "## Doctor" && old($0)) c++
			if (s1note != "" && sec == "## Doctor" && stopped_fail($0)) mv[stopped_fail($0)] = ++nmv
			if (sec == "## Doctor" && ends($0, "(expected: " w ")")) st = 1
			if (index($0, "- installer output: no run of this attempt in the last ") == 1) noout = 1
			# a status the spent budget never started, and the heartbeat warns that hold deletions (C1108)
			if (sec == "## Status" && $0 == "_This section failed: TimeoutError: the report\047s time budget is used up_") spentst = 1
			# a status call_with_timeout cut, never an errno TimeoutError (B13 round 37 ruling 123, C1223)
			if (sec == "## Status" && $0 ~ /^_This section failed: TimeoutError: did not finish within [0-9]+(\.[0-9]+)?s_$/) cutst = 1
			# the first Environment line whose probe the spent budget skipped, in either form an older build
			# wrote: a probe after it was skipped too, the budget only shrinking (C1224, C1225)
			if (!envskip && sec == "## Environment" && index($0, " exited 124: skipped: the report\047s time budget is used up")) envskip = FNR
			if (sec == "## Doctor" && $0 ~ /^\[warn\] heartbeat\./ && index($0, "deletions held")) { split($0, hw, " "); hbk["heartbeat." substr(hw[2], 11) " warn"] = 1 }
			# the Loop line\047s NEXT read cut while status was read (a Loop state, never unknown or not read):
			# its own bracket, for hb_move (C1409)
			if (sec == "## Summary" && index($0, "- Loop: ") == 1 && index($0, "- Loop: unknown") != 1 && index($0, "- Loop: not read") != 1 && match($0, /; NEXT: not read \(it did not finish in time(: a sync held the state file)?\)/)) { nextcut = 1; nextwhy = substr($0, RSTART + 18, RLENGTH - 19) }
			# a helper whose --version probe ed901cd3 timed out, in its exact words only (C1410)
			if (sec == "## Doctor" && ($0 == "[warn] media \342\200\224 media helper: not working (the media helper ran out of time)" || $0 == "[warn] ocr \342\200\224 on-device OCR is not working: the OCR helper ran out of time" || $0 == "[warn] speech \342\200\224 speech: failed (the speech helper ran out of time)")) {
				lh = $0; sub(/^.*\(?the /, "", lh); sub(/ ran out of time\)?$/, "", lh)
				split($0, hw, " "); latek[hw[2] " warn"] = 1; latewho = latewho (latewho == "" ? "" : " and the ") lh
			}
			# the jobs whose line is a cut read at exit 124, for the Summary line before it (C916)
			if (cp && sec == "## Background runs" && match($0, /^- [^ ]+\.(poll|reconcile): /) && bg_cut(substr($0, RLENGTH + 1)) != "") {
				bgj = substr($0, 3, RLENGTH - 4); sub(/^.*\./, "", bgj); bgcut[bgj] = 1
			}
			# an older build\047s words and lane RA\047s (B13 round 34 C817: "no install run during this attempt")
			if (index($0, "- install.sh: no run during this attempt") == 1 || index($0, "- install.sh: no install run during this attempt") == 1) norun = 1
			if (!at && index($0, "<details><summary>the last ") == 1 && $0 ~ / line(s|\(s\))? of /) { at = FNR; inside = 1; next }
			if (inside && $0 == "</details>") inside = 0
			if (inside && left($0)) k++
			if (s1cmd && s1fline != "" && sec == "## Agent friction log" && match($0, "^ *" s1fline "  [0-9][0-9][0-9][0-9]-")) s1row = substr($0, RLENGTH - 4)
			# a git stop after a finished attempt (B13 round 18 V31): the older build files the stopping error
			# F<n> under "Agent friction (...; it does not change the outcome by itself)" beside "failed at step
			# 1"; read here whether that is the whole block and the friction line names F<n> alone
			if (s1cmd && sec == "## Summary") {
				if (index($0, "- **outcome: failed at step 1** (computed: no install.sh run; step 1 logged an error)") == 1 || index($0, "- **outcome: failed at step 1** (computed: no install run; step 1 logged an error)") == 1) s1out = 1
				if (index($0, "- agent friction: ") == 1 && ends($0, " (F" s1fline "); none of these changes the outcome by itself")) s1fr = 1
				if ($0 ~ /^Agent friction \(attempt [0-9]+; it does not change the outcome by itself\):$/) { af = 1; s1att = substr($0, 25, index($0, ";") - 25) }
				else if (af && index($0, "- F" s1fline " ") == 1) mvline = $0
				else if (af && index($0, "- ") == 1) afother++
				else if (af && $0 != "") af = 0
			}
			next
		}
		FNR == 1 && s1out && s1fr && mvline != "" && !afother { s1mv = 1; if (s1item == "") s1item = mvline }
		FNR == 1 && s1row != "" { s1what = row_what(s1row); if (s1mv) s1item = cut_item(s1item) }
		cp && FNR == at {
			# an older renderer\047s own no-run words in its summary, in every form it wrote them (B13 round 36 C1107)
			if ((j = index($0, ": this attempt ran no install.sh"))) $0 = substr($0, 1, j + 1) "this attempt made no install run" substr($0, j + 32)
			n = length($0) - length(saw)
			if (noout && n > 0 && substr($0, n + 1) == saw)
				$0 = substr($0, 1, n) was (norun ? "this attempt made no install run" : "none of this attempt\047s runs is in it") ")</summary>"
			if (k > 0 && $0 ~ /^<details><summary>the last ([0-9]+ )?line(s|\(s\))? of .* \(.*\)<\/summary>$/)
				$0 = substr($0, 1, length($0) - 11) "; " k " of them left out: the bring-back and issue link lines)</summary>"
		}
		index($0, "## ") == 1 { sec = $0; det = 0; fence = 0 }
		index($0, "<details><summary>") == 1 { $0 = plural_all($0) } # its summary is the renderer\047s words
		index($0, "<details>") == 1 { det = 1 }
		!det && (sec == "## Summary" || index($0, "- [policy] label rule: on (") == 1) { $0 = counted($0) }
		!det && sec == "## Status" && index($0, "- ") == 1 { $0 = status_one($0) }
		$0 == "</details>" { det = 0 }
		!det && index($0, "~~~") == 1 { fence = !fence }
		# the Installer output paragraph of a renderer from before ba5e253f lacks its sentence on a fix: line
		# (B13 round 16 T23)
		!det && sec == "## Installer" && index($0, "Installer output: ") == 1 && (j = index($0, nextstep)) && !index($0, "whose stopping [FAIL] lines") {
			$0 = substr($0, 1, j + length(nextstep) - 3) "; " fixline " " substr($0, j + length(nextstep))
		}
		cp && sec == "## Summary" { $0 = prompt_line($0) }
		# an older renderer\047s no-run words before lane RA\047s round 34 C817, in a stopped copy only (the step 1
		# mode reads both forms itself): the outcome\047s computed bracket, the install.sh line and, beside it, the
		# first sync line take the words the renderer writes now; its "this attempt ran none" stays (B13 round 35
		# C910)
		cp && sec == "## Summary" && index($0, "- **outcome: ") == 1 && (j = index($0, "(computed: no install.sh run")) { $0 = substr($0, 1, j + 20) substr($0, j + 24) }
		cp && sec == "## Summary" && index($0, "- install.sh: no run during this attempt") == 1 { $0 = "- install.sh: no install run during this attempt" substr($0, 41) }
		# an older render counted step 1\047s --list-folders runs as install runs: L of the first N runs the log
		# holds, in _install_line\047s words, only when 0 < L <= N (B13 round 37 ruling 123, C1226)
		cp && !det && !fence && sec == "## Summary" && match($0, /^- install\.sh: no install run during this attempt \([0-9]+ earlier in the install log\)$/) {
			n = substr($0, 51) + 0; lr = 0
			for (i = 1; i <= n && i <= length(ENVIRON["OR_RUNKINDS"]); i++) lr += (substr(ENVIRON["OR_RUNKINDS"], i, 1) == "L")
			if (lr > 0 && lr <= n && n <= length(ENVIRON["OR_RUNKINDS"])) {
				if (n > lr) $0 = "- install.sh: no install run during this attempt (" (n - lr) " earlier in the install log, +" lr " --list-folders)"
				else $0 = "- install.sh: no install run during this attempt (" lr " --list-folders run" (lr == 1 ? "" : "s") " earlier in the install log)"
			}
		}
		# and the Loop line\047s bracket, plain or with its damage clause after (B13 round 36 C1107)
		cp && sec == "## Summary" && index($0, "- Loop: ") == 1 && (j = index($0, " when this report was written; this attempt ran no install.sh")) { $0 = substr($0, 1, j + 30) "this attempt made no install run" substr($0, j + 61) }
		cp && norun && sec == "## Summary" && $0 ~ /^- (first )?sync: no install(\.sh)? run with a first-sync step \(install\.log\)/ { j = nofs_at($0); $0 = substr($0, 1, j - 1) "no install run during this attempt (install.log)" substr($0, j + NOFS) }
		# a cut report an older renderer wrote (C916): no advice to send a stopped copy, only on the lines that give
		# it (never Items or the friction log, which quote an agent), and a read at exit 124 not measured, in words
		# with no exit and no seconds: that build gave 124 for a time-out and a spent budget alike, never a real
		# exit, and the old line tells neither apart nor holds the seconds (B13 round 36 C1022, C905, ruling 107)
		cp && !det && !fence && ((sec == "## Summary" && $0 ~ /^- (doctor|evidence|install source|background sync): /) || (sec == "## Doctor" && $0 ~ /^(Not run|Cut off): /)) { $0 = idle_off($0) }
		cp && !det && !fence && sec == "## Summary" && index($0, "- background sync: ") == 1 { $0 = bg_line($0) }
		cp && envskip && envskip < FNR && !det && !fence && sec == "## Environment" && $0 == "- Xcode Command Line Tools: not installed (xcode-select -p exited 124)" {
			$0 = "- Xcode Command Line Tools: not measured (the report\047s time limit was used up before xcode-select -p ran)"
		}
		cp && !det && !fence && sec == "## Environment" && $0 == "- Xcode Command Line Tools: not installed (xcode-select -p exited 124)" { $0 = "- Xcode Command Line Tools: not measured (xcode-select -p did not answer in time)" }
		# an Environment probe the budget skipped proves launchctl print, read after it, was skipped too: only
		# doctor moves the deadline, and it runs last. Keyed on envskip alone, never spentst: a spent Status
		# may follow a real launchctl time-out, which keeps its words (B13 round 39 C1610, as ruling 123)
		cp && envskip && envskip < FNR && !det && !fence && sec == "## Background runs" && match($0, /^- [^ ]+\.(poll|reconcile): /) && (j = bg_cut(substr($0, RLENGTH + 1))) != "" {
			$0 = substr($0, 1, RLENGTH) "not measured (the report\047s time limit was used up before launchctl print ran; plist " j ")"
		}
		cp && !det && !fence && sec == "## Background runs" && match($0, /^- [^ ]+\.(poll|reconcile): /) && (j = bg_cut(substr($0, RLENGTH + 1))) != "" {
			$0 = substr($0, 1, RLENGTH) "not measured (launchctl print did not answer in time; plist " j ")"
		}
		cp && !det && !fence && sec == "## Environment" { $0 = env_spent($0) }
		cp && spentst && !det && !fence && sec == "## Environment" && index($0, "- secret scan: ") == 1 { $0 = gl_one($0) }
		cp && envskip && envskip < FNR && !det && !fence && sec == "## Environment" && index($0, "- secret scan: ") == 1 && (j = index($0, "gitleaks (version unknown; ")) {
			$0 = substr($0, 1, j - 1) "gitleaks (version not measured, the report\047s time limit was used up before gitleaks version ran; " substr($0, j + 27)
		}
		cp && spentst && !det && !fence && sec == "## Status" && $0 == "_This section failed: TimeoutError: the report\047s time budget is used up_" { $0 = "Not run: the report\047s time budget was used up before status started." }
		cp && spentst && !det && !fence && sec == "## Summary" && $0 == "- Loop: unknown (no status loop line); NEXT: not read (it did not finish in time)" {
			$0 = "- Loop: not read (status not started: the report\047s time budget was used up); NEXT: not read (not started: the report\047s time budget was used up)"
			loopspent = 1
		}
		cp && cutst && !spentst && !det && !fence && sec == "## Status" && match($0, /^_This section failed: TimeoutError: did not finish within [0-9]+(\.[0-9]+)?s_$/) {
			$0 = "Cut off: the status call did not finish within " sprintf("%.1f", substr($0, 59, length($0) - 60) + 0) "s, the limit the report gives it."
		}
		cp && cutst && !spentst && !det && !fence && sec == "## Summary" && $0 == "- Loop: unknown (no status loop line); NEXT: not read (it did not finish in time)" {
			$0 = "- Loop: not read (status did not finish in time); NEXT: not read (it did not finish in time)"
		}
		# a renderer from before c6c6a73b (B13 round 12 N26) joins sw_vers\047 product name to its version under a
		# label that says macOS already: the version and build, "?" for none, as setup_report.sw_vers (round 19 W16)
		!det && !fence && sec == "## Environment" && $0 == "- macOS: macOS" { $0 = "- macOS: ?" }
		!det && !fence && sec == "## Environment" && index($0, "- macOS: macOS ") == 1 {
			$0 = "- macOS: " substr($0, 16)
			if (substr($0, 10, 1) == "(") $0 = "- macOS: ? " substr($0, 10)
		}
		# after a finished attempt (V31): the renderer notes, right after the prompt line, that the stop was logged
		# after that attempt finished, which the older build\047s one attempt hides; s1mv is 0 on a second pass
		# (the friction line then says "stopped the run"), so it is added once (B13 round 19 W24)
		s1mv && sec == "## Summary" && index($0, "- prompt: ") == 1 {
			$0 = $0 "\n- note: the step 1 error (F" s1fline ") was logged by another session after attempt " s1att " finished: this session stopped before `install.sh --log-start`, so this report\047s attempt " s1att " holds both sessions."
		}
		sec == "## Summary" && quiet($0) { next }
		# inside the (python ...) bracket the renderer wrote, joined by "; ": one bracket, not two in a row (B13
		# round 11 M27, M52; the rule of G9 and J23/J40). Every renderer writes "setup prompt vN (python X, exe)".
		cp && index($0, "- agentsync: ") == 1 && match($0, /, setup prompt v[0-9]+ \(/) && substr($0, RSTART + 16, RLENGTH - 18) != compat && !index($0, "the installed agentsync, which renders this report") {
			$0 = substr($0, 1, RSTART + RLENGTH - 1) "the installed agentsync, which renders this report; the checkout\047s installer, which stopped this copy, is for setup prompt v" compat ", and the fresh copy\047s step 2 reinstalls agentsync; " substr($0, RSTART + RLENGTH)
		}
		cp && c && sec == "## Doctor" && old($0) { $0 = substr($0, 1, index($0, " (fix: ") - 1) " (expected: " w ")" }
		# a renderer from before B13 round 15 S26 writes "N check(s):" and "N expected warn(s) end in", a newer one
		# "N checks:" and "1 expected warn ends in" / "N expected warns end in": both are read, and a merged
		# count keeps its form (in the newer form, noun and verb go by the sum)
		cp && c && sec == "## Doctor" && $0 ~ /^[0-9]+ checks?(\(s\))?: .*\. Only the lines that are not ok:/ {
			# "its fix" for one warn (B13 round 17 U31); a merged count is 2 or more, so "their"
			if ($0 ~ /not ok:$/) $0 = $0 " " c " expected warn" (c == 1 ? " ends in (expected: <why>) instead of its fix" : "s end in (expected: <why>) instead of their fix") ": nothing for this setup to do."
			else if (match($0, / [0-9]+ expected warn\(s\) end in /)) {
				e = substr($0, RSTART + 1) + 0
				$0 = substr($0, 1, RSTART) (e + c) substr($0, RSTART + 1 + length(e ""))
			} else if (match($0, / [0-9]+ expected warns? ends? in /)) {
				e = substr($0, RSTART + 1) + 0
				$0 = substr($0, 1, RSTART) (e + c) " expected warns end in " substr($0, RSTART + RLENGTH)
				sub(/ instead of its fix:/, " instead of their fix:", $0)
			}
		}
		cp && (c || st) && sec == "## Doctor" && $0 ~ /^[0-9]+ checks?(\(s\))?: .*\. Only the lines that are not ok:/ && !index($0, b) && ends($0, "nothing for this setup to do.") {
			$0 = substr($0, 1, length($0) - 1) b "."
		}
		c && sec == "## Summary" && index($0, "- doctor: ") == 1 { $0 = doctor_line($0, cp ? w : w1) }
		s1note != "" && sec == "## Summary" && index($0, "- doctor: ") == 1 && nmv { $0 = stop_bucket($0) }
		# b781e539 wrote the bracket with no subject: its words are this checkout\047s under cp alone (C1221)
		cp && !det && !fence && sec == "## Summary" && index($0, "- doctor: ") == 1 && (j = index($0, "(the Loop line was not read: not started: ")) {
			$0 = substr($0, 1, j + 28) "its NEXT was " substr($0, j + 29)
		}
		# a Loop line this pass rewrote as not started: the doctor bracket that said its read did not finish
		# says so too (C1222)
		cp && spentst && loopspent && !det && !fence && sec == "## Summary" && index($0, "- doctor: ") == 1 && (j = index($0, "(the Loop line was not read: it did not finish in time")) {
			$0 = substr($0, 1, j + 28) nsw substr($0, j + 54)
		}
		cp && spentst && !det && !fence && sec == "## Summary" && index($0, "- doctor: ") == 1 { $0 = hb_move($0, nsw) }
		cp && cutst && !spentst && !det && !fence && sec == "## Summary" && index($0, "- doctor: ") == 1 { $0 = hb_move($0, "it did not finish in time") }
		cp && nextcut && !spentst && !cutst && !det && !fence && sec == "## Summary" && index($0, "- doctor: ") == 1 { $0 = hb_move($0, nextwhy) }
		cp && latewho != "" && !det && !fence && sec == "## Summary" && index($0, "- doctor: ") == 1 { $0 = late_move($0) }
		# the stop of step 1 (B13 round 16 T11): its cause, as a renderer from N31 on writes it, and the turns
		# v10\047s "ran (step 1))" reads "ran, in step 1" since 92b5fd13 (B13 round 17 U81)
		s1cause != "" && sec == "## Summary" && index($0, "- **outcome: failed at step 1** (computed: no install run: only install.sh --list-folders ran") == 1 && !index($0, "; it stopped: ") && ends($0, ")") {
			if (ends($0, " ran (step 1))")) $0 = substr($0, 1, length($0) - 13) "ran, in step 1; it stopped: " s1cause ")"
			else $0 = substr($0, 1, length($0) - 1) "; it stopped: " s1cause ")"
		}
		s1turns != "" && sec == "## Summary" && index($0, "- expected turns: ") == 1 && !index($0, "list stopped: ") && !index($0, "command stopped before ") { $0 = s1turns }
		# the stop is the Items list\047s first entry, as _sign_in_stop_item puts it (B13 round 17 U26, U107)
		s1item != "" && sec == "## Summary" && $0 ~ /^Items that were not one command \(attempt [0-9]+\):$/ { itm = FNR }
		# a stopped copy of an attempt that ran no install.sh: its first sync is an earlier run\047s (B13 round 17 U28)
		cp && norun && sec == "## Summary" && $0 ~ /^- (first )?sync: [a-z]+ in [0-9]+s[^(]* \(install\.log\)/ && !index($0, "before this attempt") && (j = index($0, " (install.log)")) {
			$0 = substr($0, 1, j - 1) " (install.log: " (ENVIRON["OR_FSSTART"] != "" ? "the install run of " ENVIRON["OR_FSSTART"] : "an earlier install run") ", before this attempt; this attempt ran none)" substr($0, j + 14)
			if ((j = index($0, " (install.log)"))) $0 = substr($0, 1, j - 1) " (install.log: that earlier run)" substr($0, j + 14)
			else if ((j = index($0, " (install.out)"))) $0 = substr($0, 1, j - 1) " (install.out: an earlier run\047s; this attempt ran none)" substr($0, j + 14)
		}
		# a step 1 list stop: an older build says no run has a first-sync step, while install.log holds an
		# earlier one; the renderer words a list-only attempt (setup_report M22) and tags the install.out counts
		# as that earlier run\047s (B13 round 18 V16)
		s1note != "" && sec == "## Summary" && $0 ~ /^- (first )?sync: no install(\.sh)? run with a first-sync step \(install\.log\)/ {
			j = nofs_at($0)
			$0 = substr($0, 1, j - 1) "this attempt ran only install.sh --list-folders, no first sync (install.log)" substr($0, j + NOFS)
			if ((j = index($0, " (install.out")) && !index($0, "before this attempt")) $0 = substr($0, 1, j - 1) " (install.out: " (ENVIRON["OR_FSSTART"] != "" ? "the install run of " ENVIRON["OR_FSSTART"] : "an earlier run\047s") ", before this attempt" substr($0, j + 13)
		}
		# a git stop (step1_cmd_stop_facts) after an install run with a first-sync step: the older build reads only
		# this attempt\047s runs (none, or a --list-folders one) and words it as if install.log had none; only when
		# install.log holds one (OR_FSSTART), whose start is before the error, which no install run follows (B13
		# round 19 W21). Not "ran no install.sh": the attempt can hold a --list-folders run.
		s1cmd && sec == "## Summary" && ENVIRON["OR_FSSTART"] != "" && $0 ~ /^- (first )?sync: no install(\.sh)? run with a first-sync step \(install\.log\)/ {
			tagged = index($0, "before this attempt")
			j = nofs_at($0)
			$0 = substr($0, 1, j - 1) "this attempt ran no first sync (install.log: the install run of " ENVIRON["OR_FSSTART"] ", before this attempt)" substr($0, j + NOFS)
			if (!tagged && (j = index($0, " (install.out"))) $0 = substr($0, 1, j - 1) " (install.out: the install run of " ENVIRON["OR_FSSTART"] ", before this attempt" substr($0, j + 13)
		}
		# a git stop (step1_cmd_stop_facts; B13 round 18 V30): the older build warns that an attempt with no end
		# line may be stale, where the renderer splits off the session that logged the stop and notes why it
		# has no end line; with that line alone in its attempt, the time is one timestamp
		s1cmd && s1fline != "" && sec == "## Summary" && $0 ~ /^- WARNING: attempt [0-9]+ has no "end \| finished" line/ {
			$0 = "- note: the step 1 error (F" s1fline ") was logged by another session after the earlier session\047s `install.sh --log-start`, which has no end line: this session stopped before `install.sh --log-start`, so `install.sh --report-only` had no attempt to close."
		}
		s1cmd && s1one && sec == "## Summary" && index($0, "- time: ") == 1 { $0 = "- time: session: one timestamp (" s1at "), no duration" }
		# after a finished attempt (B13 round 18 V31): F<n> stopped the run, so it is an item, not friction
		s1mv && sec == "## Summary" && index($0, "- agent friction: ") == 1 && ends($0, "; none of these changes the outcome by itself") {
			$0 = substr($0, 1, length($0) - 45) "; F" s1fline " stopped the run (the outcome says so)"
		}
		s1mv && sec == "## Summary" && $0 ~ /^Agent friction \(attempt [0-9]+; it does not change the outcome by itself\):$/ { blank = 0; afdrop = 1; next }
		afdrop && $0 == mvline { blank = 0; afdrop = 0; next }
		s1what != "" && sec == "## Summary" { $0 = cut_item($0) }
		# v10\047s friction words, in both modes (B13 round 17 U27): the rerun the header names, the attempt\047s bits
		# joined by "; ", "line N" for one line, and no "finished" tail beside a count of it
		!det && !fence && (j = index($0, "(a line written after that is not in this report: run setup-report again)")) {
			$0 = substr($0, 1, j - 1) "(a line written after that is not in this report: run `" inst " --report-only` again)" substr($0, j + 73)
		}
		!det && !fence && sec == "## Agent friction log" && $0 ~ /^- attempt [0-9]+ \(lines? [0-9]+(-[0-9]+)?; / {
			# its own names (ax, ak, ay): k is the count of left-out install.out lines (B13 round 18 V22)
			if (match($0, /^- attempt [0-9]+ \(lines [0-9]+-[0-9]+;/)) {
				ax = substr($0, 1, RLENGTH); ak = index(ax, "("); ay = substr(ax, ak + 7, length(ax) - ak - 7); j = index(ay, "-")
				if (substr(ay, 1, j - 1) == substr(ay, j + 1)) $0 = substr(ax, 1, ak) "line " substr(ay, 1, j - 1) ";" substr($0, RLENGTH + 1)
			}
			if (!index($0, "; prompt ") && (j = index($0, ", prompt "))) {
				$0 = substr($0, 1, j - 1) "; prompt " substr($0, j + 9)
				if ((ak = index(substr($0, j), ", agent "))) $0 = substr($0, 1, j + ak - 2) "; agent " substr($0, j + ak + 7)
			}
			if (ends($0, "; finished") && index(substr($0, 1, length($0) - 10), " finished")) $0 = substr($0, 1, length($0) - 10)
		}
		# the last install run\047s commit, and the fetch\047s date, from install.log and FETCH_HEAD (B13 round 17 U27)
		!det && !fence && match($0, /; last install\.sh run: commit -($|[;) ])/) {
			# its own name (lt): k is the count of left-out install.out lines (B13 round 18 review)
			lt = substr($0, RSTART + RLENGTH - 1, 1); lt = (lt == "-" ? "" : lt)
			$0 = substr($0, 1, RSTART - 1) (ENVIRON["OR_LASTRUN"] != "" ? "; last install.sh run: " ENVIRON["OR_LASTRUN"] : "") lt substr($0, RSTART + RLENGTH)
		}
		!det && !fence && ENVIRON["OR_FETCH"] != "" && (j = index($0, "(as of the checkout\047s last fetch)")) {
			$0 = substr($0, 1, j) ENVIRON["OR_FETCH"] substr($0, j + 32)
		}
		cp && sec == "## Doctor" && (j = index($0, heldold)) > 0 { $0 = substr($0, 1, j - 1) heldnow substr($0, j + length(heldold)) }
		cp && sec == "## Doctor" && (j = index($0, heldr33)) > 0 { $0 = substr($0, 1, j - 1) heldnow substr($0, j + length(heldr33)) }
		cp && (index($0, "Send it: ") == 1 || index($0, u) == 1) { next }
		cp && (index($0, u) > 0 || index($0, "bring back: ") == 1 || index($0, el) == 1) { if (shown++) next; $0 = gone }
		cp && (j = index($0, r)) > 0 { $0 = substr($0, 1, j - 1) "A" substr($0, j + length(r)) }
		sec == "## Installer" && index($0, "|") == 1 { tb[++tn] = $0; next }
		tn { table() }
		$0 == "" { blank++; next }
		itm && FNR > itm {
			itm = 0
			if (s1item ~ /(^|[^A-Za-z0-9_])F[0-9]+([^A-Za-z0-9_]|$)/) fcited = 1 # printed here, not below (W15)
			if ($0 == "- none") $0 = s1item
			else if (index($0, "- ") == 1 && !index($0, "the folder list stopped")) { for (; blank > 0; blank--) print ""; print s1item }
		}
		# the one-warn note an older renderer writes itself says "their fix" (e5c5b0e2, dd5d55d5): in either
		# mode and whatever c is, it takes the current words, "its" (B13 round 17 U31; round 18 V27)
		{
			px = (det || fence ? $0 : plural_all($0))
			if (!det && !fence && sec == "## Doctor" && px ~ /^[0-9]+ checks?(\(s\))?: /) sub(/ 1 expected warn ends in \(expected: <why>\) instead of their fix:/, " 1 expected warn ends in (expected: <why>) instead of its fix:", px)
			# an older renderer says the F<n> ids in the Summary are these numbers whether or not the Summary
			# cites one; the renderer only where it does (setup_report: \bF\d+\b), read in the rewritten
			# Summary, which comes first (B13 round 19 W15)
			if (!det && !fence && sec == "## Summary" && px ~ /(^|[^A-Za-z0-9_])F[0-9]+([^A-Za-z0-9_]|$)/) fcited = 1
			if (!det && !fence && sec == "## Agent friction log" && !fcited && px == "Each line is shown with its line number: the F<n> ids in the Summary are these numbers.") px = "Each line is shown with its line number."
			for (; blank > 0; blank--) print ""
			print px
		}
		END { if (tn) table(); if (cp) { print ""; print "Not for sending: see the note at the top of this report." } }' "$REPORT_PATH" "$REPORT_PATH"
}
# The step 1 stop older_report_rewrite step1 words (B13 round 16 T11): when install.log's last run is this
# attempt's step 1 list (args=--list-folders, begun at or after friction_attempt_begin) that failed on a sign-in
# or with no folders (note=not-signed-in or no-folders, its exit 3), S1_NOTE, S1_APPS (its apps= tokens),
# S1_CAUSE (setup_report._list_stop_words) and S1_TURNS (the expected-turns line, as
# setup_report._expected_turns_line words it for a list that stopped, with "none": an unattended stop has no
# sign-in answer to count); else all empty, and 1 is returned. As files, with no agentsync: the installed one is
# older, which is why this runs. S1_ITEM is the Items list's entry for the stop, as setup_report._sign_in_stop_item
# words it, only under its guards: no install run in the attempt, every list run of it failed, and no error line
# in the attempt (a friction stop, which is the Items list's first entry then; B13 round 17 U26, U107).
step1_stop_facts() {
	local facts begin who="" names t n=0 of missing gone app label clause why
	S1_NOTE="" S1_APPS="" S1_CAUSE="" S1_TURNS="" S1_ITEM="" S1_CMD="" S1_AT="" S1_FLINE="" S1_ONE=""
	setup_log_read || return 1
	begin="$(utc_stamp "$(friction_attempt_begin)")"
	facts="$(BEGIN_AT="$begin" LC_ALL=C awk '
		match($0, / run=[^ ]+ /) { r = substr($0, RSTART + 5, RLENGTH - 6); if (r != last) { last = r; st = ""; fl = "" } }
		index($0, " start install.sh ") { st = $1 " " ($0 ~ / args=--list-folders$/) }
		index($0, " step=list-folders ") { fl = $0 }
		END {
			split(st, a, " ")
			if (a[2] != 1 || fl !~ / result=failed / || fl !~ / note=(not-signed-in|no-folders)( |$)/) exit
			b = ENVIRON["BEGIN_AT"]; if (b != "" && a[1] < b) exit
			n = fl; sub(/.* note=/, "", n); sub(/ .*/, "", n)
			printf "%s|%s|%s|%s|%s\n", n, v(fl, "apps"), v(fl, "missing"), v(fl, "synced"), (other ? "" : "item")
		}
		# the attempt\047s other runs: an install run, or a list that did not fail, keeps the item out
		index($0, " start install.sh ") && (ENVIRON["BEGIN_AT"] == "" || $1 >= ENVIRON["BEGIN_AT"]) && $0 !~ / args=--list-folders$/ { other = 1 }
		index($0, " step=list-folders ") && (ENVIRON["BEGIN_AT"] == "" || $1 >= ENVIRON["BEGIN_AT"]) && $0 !~ / result=failed( |$)/ { other = 1 }
		# a list that ended on the Allow click (exit 4) makes the attempt that click\047s, as _list_stopped reads it
		index($0, " step=list-folders ") && (ENVIRON["BEGIN_AT"] == "" || $1 >= ENVIRON["BEGIN_AT"]) && $0 ~ / note=(denied|tcc-pending)( |$)/ { other = 1 }
		function v(l, k,    x) { if (!match(l, " " k "=[^ ]*")) return ""; x = substr(l, RSTART + length(k) + 2, RLENGTH - length(k) - 2); return x }
	' "$SETUP_LOG" 2>/dev/null)" || return 1
	[ -n "$facts" ] || return 1
	IFS='|' read -r S1_NOTE S1_APPS missing of item <<<"$facts"
	case "$missing" in *[!0-9]* | "") missing="" ;; esac
	case "$of" in *[!0-9]* | "") of="" ;; esac
	if [ "$S1_NOTE" = no-folders ]; then
		S1_CAUSE="no folders are synced yet"
	else
		# the apps by setup_report._SIGN_IN_APPS, a token none of them dropped; joined "A, B and C"
		names=()
		IFS=',' read -r -a t <<<"$S1_APPS"
		# each token from its app's name, as list_folders writes it: an app name in lower case on a line of this
		# script would be a report word (report_word), and an organisation of that name would go unreplaced
		for t in ${t[@]+"${t[@]}"}; do
			t="$(printf '%s' "$t" | LC_ALL=C tr '[:upper:]' '[:lower:]')" app=""
			[ "$t" != other ] || app="another sync app"
			for label in OneDrive "Google Drive" Dropbox Box Egnyte; do
				[ "$(printf '%s' "${label// /}" | LC_ALL=C tr '[:upper:]' '[:lower:]')" != "$t" ] || app="$label"
			done
			[ -n "$app" ] || continue
			t="$app"
			case " ${names[*]+"${names[*]}"} " in *" $t "*) continue ;; esac
			names+=("$t")
		done
		n=${#names[@]}
		if [ "$n" -eq 0 ]; then
			if [ "${of:-0}" -gt 0 ]; then S1_CAUSE="a sync app is not signed in"; else S1_CAUSE="OneDrive is not signed in"; fi
		else
			who="${names[$((n - 1))]}"
			[ "$n" -eq 1 ] || who="$(IFS=,; printf '%s' "${names[*]:0:$((n - 1))}" | LC_ALL=C sed 's/,/, /g') and $who"
			if [ "$n" -eq 1 ]; then S1_CAUSE="$who is not signed in"; else S1_CAUSE="$who are not signed in"; fi
		fi
	fi
	if [ "$S1_NOTE" = not-signed-in ] && [ "${of:-0}" -gt 0 ]; then
		if [ -z "$missing" ] && [ "$of" -gt 1 ]; then
			gone="some of the $of folders this Mac already syncs are"
		elif [ -n "$missing" ] && [ "$missing" -gt 0 ] && [ "$missing" -lt "$of" ]; then
			gone="$missing of the $of folders this Mac already syncs"
			if [ "$missing" -eq 1 ]; then gone="$gone is"; else gone="$gone are"; fi
		elif [ "$of" -eq 1 ]; then
			gone="the 1 folder this Mac already syncs is"
		else
			gone="the $of folders this Mac already syncs are"
		fi
		if [ "$of" -eq 1 ]; then t="it is"; else t="they are"; fi
		S1_TURNS="- expected turns: none (step 1's list stopped: $S1_CAUSE, so $gone missing; $t kept: no folder question and no Allow click)"
		clause="$S1_CAUSE, so $gone missing" why="an unattended run goes to the report"
	else
		S1_TURNS="- expected turns: none (step 1's list stopped: $S1_CAUSE, so no folder was listed: no folder question and no Allow click)"
		clause="$S1_CAUSE, so no folder was listed" why="on this stop step 1 goes to the report"
	fi
	# step 1: the shim fires only for the current prompt's step 1 list, as S1_TURNS says
	[ "$item" != item ] || friction_attempt_errors || S1_ITEM="- install.sh · step 1 · the folder list stopped: $clause (not logged: $why)"
	return 0
}
# Whether the friction log's last attempt (after its last Attempt: line) has an error line: a friction stop
friction_attempt_errors() {
	local f
	f="$(friction_read_path)"
	[ -f "$f" ] || return 1
	LC_ALL=C awk "$FRICTION_AWK"'/^Attempt:/ { e = 0; next } /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[^|]*[|][^|]*[|] error [|]/ { e = 1 }
		END { exit !e }' "$f" 2>/dev/null
}
# The step 1 stop of step 1's own command, before install.sh --log-start (a git or Xcode stop), when the
# installed build is older (B13 round 17 U34): friction.md's last event line, an end line aside, is a step 1
# error stating "prompt vN, <agent>:" (track()\047s stated()), and install.log has no install run (a --list-folders
# one aside) started at or after it. S1_TURNS is the renderer's line for that attempt (_expected_turns_line,
# unstarted); S1_NOTE and S1_APPS stay empty, so no FAIL moves to the sign-in stop, and S1_CAUSE too: the
# renderer names no cause beside "step 1 logged an error". The attempt split and its note are not shimmed.
# S1_CMD=1 marks this stop for older_report_rewrite (B13 round 18 V30, V31), with S1_AT, the error line's stamp,
# S1_FLINE, its line number (the report's F<n>), and S1_ONE=1 when it is the only event line, an end line aside,
# of the attempt parse_friction splits off: counted from the last Attempt: line, a stated step 1 error that
# opens a header-less attempt (track()), or one past the gap after an end line, each with the unbroken run of
# step 1 lines dated at or after the open attempt's end line, which late_run moves with it (the renderer's
# attempt is then that line alone: one timestamp; B13 round 19 W74).
step1_cmd_stop_facts() {
	local f at
	S1_NOTE="" S1_APPS="" S1_CAUSE="" S1_TURNS="" S1_ITEM="" S1_CMD="" S1_AT="" S1_FLINE="" S1_ONE=""
	f="$(friction_read_path)"
	[ -f "$f" ] && setup_log_read || return 1
	at="$(LC_ALL=C awk -v gap="$NEW_SESSION_GAP" -v s1="$STEP1_ERROR_RE" "$FRICTION_AWK"'
		{ q = track($0) }
		/^Attempt:/ { ev = (endat != "" ? run : 0); endat = ""; run = 0 }
		NH { NH = 0; last = ""; ev = 0; endat = ""; run = 0; next }
		/^Attempt:/ || /^[-* ]*(Prompt|Agent|Outcome|Run):/ { last = ""; next }
		/^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z [|]/ {
			if (/[|] end [|] finished[[:space:]]*$/) { endat = substr($0, 1, 20); run = 0; next }
			if (q || (endat != "" && $0 ~ s1 && secs($0) - secs(endat) > gap)) { if (!q) restate($0); ev = (endat != "" ? run : 0); endat = ""; run = 0 }
			if (endat != "" && $0 ~ /^[0-9TZ:-]+ [|] step 1 [|]/ && substr($0, 1, 20) >= endat) run++; else run = 0
			last = $0; nr = NR; ev++
		}
		END { if (last ~ s1 && stated(last)) print substr(last, 1, 20) "|" nr "|" (ev == 1) }' "$f" 2>/dev/null)"
	[ -n "$at" ] || return 1
	S1_FLINE="${at#*|}" S1_ONE="${at##*|}"
	S1_FLINE="${S1_FLINE%|*}" at="${at%%|*}"
	AT="$at" LC_ALL=C awk 'index($0, " start install.sh ") && $1 >= ENVIRON["AT"] && $0 !~ / args=--list-folders$/ { found = 1 }
		END { exit found }' "$SETUP_LOG" 2>/dev/null || return 1
	S1_TURNS="- expected turns: none (step 1's command stopped before install.sh --log-start, before the folder list: no folder question and no Allow click)"
	S1_CMD=1 S1_AT="$at"
	[ "$S1_ONE" = 1 ] || S1_ONE=""
	# a --list-folders run started at or after the error that ended rc=0 resolves it, as the renderer's
	# stopping_error reads it: nothing stopped the run, so the error stays friction and the time is not one stamp
	AT="$at" LC_ALL=C awk 'match($0, / run=[^ ]+ /) { r = substr($0, RSTART + 5, RLENGTH - 6) }
		index($0, " start install.sh ") && $1 >= ENVIRON["AT"] && $0 ~ / args=--list-folders$/ { list[r] = 1 }
		(r in list) && index($0, " end rc=0 ") { found = 1 }
		END { exit !found }' "$SETUP_LOG" 2>/dev/null && S1_FLINE="" S1_ONE=""
	# any run started at or after it is in the renderer's attempt too, with its start and end: no one timestamp
	AT="$at" LC_ALL=C awk 'index($0, " start install.sh ") && $1 >= ENVIRON["AT"] { found = 1 } END { exit !found }' \
		"$SETUP_LOG" 2>/dev/null && S1_ONE=""
	return 0
}
# The report of this attempt's own step 1 stop rendered by the installed agentsync, which is older than this
# checkout (its install.commit warn says so: nothing reinstalled it), in this checkout's words where they are
# the renderer's only (older_report_rewrite step1; B13 round 16 T11). A report already in them passes unchanged.
step1_report_note() {
	local tmp
	LC_ALL=C grep -q '^\[warn\] install\.commit .*, but the checkout at ' "$REPORT_PATH" 2>/dev/null || return 0
	step1_stop_facts || step1_cmd_stop_facts || return 0
	tmp="$(mktemp "${REPORT_PATH%/*}/.step1-report.XXXXXX" 2>/dev/null)" || return 1
	if older_report_rewrite step1 >"$tmp" && [ -s "$tmp" ]; then
		if cmp -s "$tmp" "$REPORT_PATH"; then rm -f "$tmp"; return 0; fi
		chmod 600 "$tmp" 2>/dev/null || true
		mv -f "$tmp" "$REPORT_PATH" || { rm -f "$tmp"; return 1; }
	else
		rm -f "$tmp"
		return 1
	fi
}
# The report the installed agentsync rendered, when that build is not this checkout's: one Run metadata line
# after its agentsync line names both commits, so a reader knows its words are that build's (B13 round 36
# C1103). The build is read from the stamp beside the binary, a file (uv links ~/.local/bin/agentsync into its
# tool folder, which holds .agentsync-install-source), and the checkout from its files, never git; whatever the
# Doctor section holds, so a timed-out doctor hides nothing. Once per report; the NEXT is unchanged.
rendered_by_note() {
	local a h tmp line
	a="$(installed_build_commit)"
	h="$(git_head_file "$repo")"
	[ "${#a}" -ge 12 ] && [ "${#h}" -ge 12 ] && [ "${a:0:12}" != "${h:0:12}" ] || return 0
	! LC_ALL=C grep -q '^- rendered by: ' "$REPORT_PATH" 2>/dev/null || return 0
	line="- rendered by: the installed agentsync, installed from ${a:0:12}; this checkout is at ${h:0:12}, so this report uses that build's words (step 2 reinstalls agentsync)"
	tmp="$(mktemp "${REPORT_PATH%/*}/.rendered-by.XXXXXX" 2>/dev/null)" || return 1
	if LINE="$line" LC_ALL=C awk 'index($0, "### Run metadata") == 1 { meta = 1 }
		{ print }
		meta && !done && index($0, "- agentsync: ") == 1 { print ENVIRON["LINE"]; done = 1 }' "$REPORT_PATH" >"$tmp" && [ -s "$tmp" ]; then
		if cmp -s "$tmp" "$REPORT_PATH"; then rm -f "$tmp"; return 0; fi
		chmod 600 "$tmp" 2>/dev/null || true
		mv -f "$tmp" "$REPORT_PATH" || { rm -f "$tmp"; return 1; }
	else
		rm -f "$tmp"
		return 1
	fi
}
stopped_report_note() { # KEPT-REPORT-PATH
	local tmp shown="$1" note="> This report is of an attempt started by a copy of the setup prompt that does not match this installer: do not send it or bring it back."
	case "$shown" in "$HOME"/*) shown='~'"${shown#"$HOME"}" ;; *) shown="${shown##*/}" ;; esac
	[ ! -f "$1" ] || note="$note The report of the last attempt that was not stopped is $shown."
	# A cut stopped copy in the idle advice only a renderer before B13 round 33 C718 gives one: the rewrite drops
	# the advice, and this says a line of the part that was cut may be a read that did not finish (B13 round 35
	# C916). Its words blame no cause and name no line: that renderer gives the advice for the report's time
	# limit, a state file a sync held and the doctor's own wait alike. Never keyed on the time limit alone: a
	# newer renderer's cut copy is right as it is.
	! LC_ALL=C grep -qE "^- (doctor|evidence): .*write the report again when this Mac is idle" "$REPORT_PATH" ||
		note="$note An agentsync older than this installer wrote it, and its Summary says part of it was cut off before it finished: a line in that part may be a read that did not finish, not a fact about this Mac."
	tmp="$(mktemp "${REPORT_PATH%/*}/.stopped-report.XXXXXX" 2>/dev/null)" || return 1
	if {
		printf '%s\n\n' "$note" &&
			older_report_rewrite copy |
			stopped_run_labels
	} >"$tmp"; then
		mv -f "$tmp" "$REPORT_PATH" || { # no temp file stays beside the report (B13 round 11 M84)
			rm -f "$tmp"
			return 1
		}
	else
		rm -f "$tmp"
		return 1
	fi
}

# A listing the step-5 status warned was held gets no answer from a run that ends before its closing status after
# its sync ran: step 6's exit 78, 80 or another code, or a --confirm-install-agent wait that failed after a sync that
# exited 0. Its note says the end of this run answers a sync that succeeds (B13 round 15 S11); this end says, per
# listing, that it does not and which command does (B13 round 15 S64). Nothing more runs. A dry run, a skipped sync
# and a busy lock's (75) listed nothing for this run, and a closing status (LOOP_OUT) answers through
# cleared_listings. Called from on_exit, before the report and the issue-link line, so install.out holds it and that
# link stays the last line before NEXT; defined before on_exit can run, and SYNC_GO and SYNC_RC are unset before
# step 6 (set -u).
unanswered_listings() {
	[ "${SYNC_GO:-0}" -eq 1 ] && [ "$DRY_RUN" -eq 0 ] && [ "$REPORT_ONLY" -eq 0 ] || return 0
	[ -n "${SYNC_RC:-}" ] && [ "$SYNC_RC" != 75 ] && [ -z "$LOOP_OUT" ] || return 0
	[ -n "$DOCTOR_LOG" ] && [ -s "$DOCTOR_LOG" ] || return 0
	LC_ALL=C awk '/^\[warn\] heartbeat\./ && index($0, "deletions held") { print substr($2, 11) }' "$DOCTOR_LOG" |
		LC_ALL=C sort -u | while IFS= read -r id; do
		say "heartbeat.$id: this run ended before its closing status, so it does not say whether its sync cleared it: $AGENTSYNC status does"
	done
}
# A Loop line whose read the report cut (B13 round 34 ruling 97, C821): the loop hook's time-out
# (setup_report._NOT_IN_TIME, with or without its `: a sync held the state file` tail), a state file a sync held
# (_BUSY_WHY), or a Status call that did not finish (ruling 96's `status did not finish in time`), behind the stage
# or as the stage, or a call the spent budget never started (lane RA's _NOT_STARTED, `status not started: the
# report's time budget was used up` as the stage, `not started: ...` as the NEXT half: B13 round 35 ruling 107, C904);
# never `no loop hook`, a crash or `status failed`, which more time does not change. Every older alternate stays, for
# an older installed build's report. A test keeps the words equal to setup_report's.
REPORT_LOOP_CUT='^- Loop: (.*; NEXT: )?not read \((it did not finish in time|the state file is busy: a sync holds it|status did not finish in time|(status )?not started: the report)'
# Whether AGENTSYNC_REPORT_TIME_LIMIT can help the cut a report says (B13 round 34 ruling 97, C834): a doctor or
# evidence line cut, a cut Loop read, or a line saying the report's own budget was spent (Run metadata's install
# source, a Background job line, Status's `Not run:`) scale with it; git, xcode-select and launchctl print keep their
# fixed 3 s and 5 s caps, so when only those timed out, by their seconds, it names no variable; a wait the spent
# budget shortened below its cap names the report's time limit instead (lane RA's words, B13 round 36 ruling 115,
# C1040: `launchctl print did not answer within the report's time limit`), which does. An older build's
# install source words name no seconds and keep the clause (B13 round 35 C976). A report that already ran at 60 s,
# setup_report._TIME_LIMIT_MAX_S (its `- time limit: 60s, from ...` or `- time limit: 60s: ... so 60 was used`
# line; a test keeps the 60 equal), has no more time to give, so it never names the variable (C922, C929). A doctor
# line counts only cut (`cut off` or `not started`): a helper whose --version did not answer, which lane E makes a
# WARN and lane RA files under `not judged (the <helper>[ and the <helper>] did not answer in time: ...)`
# (setup_report._helper_late_head, one helper or more, a stopped copy too), never names it (C915). The grep reads
# those words as the report writes them: until B13 round 36 ruling 114 (C1071) it read a form with no `the`, which
# no build wrote, so a helper time-out alone named the variable. A test builds the line from the report itself.
report_time_helps() { # REPORT
	! LC_ALL=C grep -qE '^- time limit: 60s[,:] ' "$1" || return 1
	LC_ALL=C grep -qE '^- doctor: (cut off|not started)|^- evidence: .*write the report again when this Mac is idle' "$1" && return 0
	LC_ALL=C grep -qE "$REPORT_LOOP_CUT" "$1" && return 0
	LC_ALL=C grep -qE "^- install source: .*(the report's time limit|, time limit\)|\(time limit\))|^- [^ ]+\.(poll|reconcile): not measured \((the report's time limit was used up before launchctl print ran|launchctl print did not answer within the report's time limit)|^Not run: the report's time budget was used up before status started" "$1" && return 0
	LC_ALL=C grep -qE '^- doctor: .*not judged \((the )?(OCR|media|speech) helper( and the (OCR|media|speech) helper)* did not answer in time' "$1" && return 1
	! LC_ALL=C grep -qE '^- install source: .*did not answer within [0-9]|^- [^ ]+\.(poll|reconcile): not measured \(launchctl print did not answer within [0-9]' "$1"
}
on_exit() {
	local rc=$? suffix="" link secs stopped=0 kept="$REPORT_PATH" back="${REPORT_PATH%/*}/bring-back.md" tell ver held wrote up uthem
	local limit
	trap - EXIT
	# A signal from here on (a coding tool's timeout during the report) is recorded, and the run finishes:
	# on_signal's exit came with the EXIT trap gone, so no report step line, bring-back.md, issue link or NEXT
	# was written, and install.log kept the provisional "end rc=0" of a run that exited 143 (B13 round 21 Y16).
	# The report child is not killed: bash runs a trap only once the $( ) returns, and with_timeout caps it.
	EXITING=1
	trap 'SIG_RC=129' HUP
	trap 'SIG_RC=130' INT
	trap 'SIG_RC=143' TERM
	set +e
	[ "$PARSED" -eq 1 ] || exit "$rc"
	# Any other exit that set no NEXT (a command set -e stopped on) still ends on one, and the report's Recent
	# errors have its line; set before step_end, which clears STEP. The exit code stays.
	if [ "$rc" -ne 0 ] && [ -z "$NEXT_MSG" ]; then
		[ -n "$LAST_ERROR" ] || {
			LAST_ERROR="install.sh stopped in step ${STEP:-unknown}: a command exited $rc (its message, if any, is above)"
			printf 'error: %s\n' "$LAST_ERROR" >&2
		}
		NEXT_MSG="fix the error above, then re-run: ${RERUN:-$SELF$RERUN_ARGS}"
	fi
	# add-source's held stderr, when a signal ended the run inside the call: bash runs the trap once the
	# pipeline ends, and on_signal's exit came before the loop printed it, so its error was lost and the file
	# was left in TMPDIR. Printed here, before the report reads install.out for it (B13 round 19 W39).
	[ -z "${ERRF:-}" ] || { [ ! -s "$ERRF" ] || cat "$ERRF" >&2; rm -f "$ERRF"; }
	[ -z "${MARK:-}" ] || rm -f "$MARK"
	[ -z "$TICKER" ] || kill "$TICKER" 2>/dev/null
	[ -z "$WAIT_TICKER" ] || kill "$WAIT_TICKER" 2>/dev/null
	[ -z "$WAIT_WATCHDOG" ] || kill "$WAIT_WATCHDOG" 2>/dev/null
	[ -z "${WAIT_CHILD:-}" ] || stop_waited # a signal ended the wait: the tool it waited on is stopped too
	[ -z "${AGENTSYNC_PINS:-}" ] || rm -f "$AGENTSYNC_PINS" # a run stopped during step 2's reinstall
	[ -z "$UV_TMP" ] || rm -rf "$UV_TMP" # step 1's download, after a failure or a stop
	# a launcher swap that did not finish: the old bundle goes back where it was, unless the new one got there
	if [ -n "$APP_STAGE" ]; then
		[ -e "$APP_DEST" ] || [ ! -e "$APP_STAGE/old.app" ] || mv "$APP_STAGE/old.app" "$APP_DEST"
		rm -rf "${APP_STAGE:?}"
	fi
	[ -z "$LAUNCHER_OUT" ] || rm -rf "$LAUNCHER_OUT"
	if [ "$STEP" = agentsync ] && [ "${AGENTSYNC_DONE_BEFORE_SIGNAL:-0}" -eq 1 ]; then
		step_end "done" 0 stopped-after-install # the reinstall ended 0 before the signal (C1119)
	else
		step_end failed "$rc"
	fi
	if [ "$STARTED" -eq 1 ]; then
		END_AT="$(utc_now)"
		secs=$SECONDS
		# B13 round 48 ruling 227 (C3467): a run that ends on a no-folder NEXT says so on its end line, one more
		# key=value an older reader skips, so the report credits no route from a run that asked for folders
		case "$NEXT_MSG" in "no folder is synced yet"* | "no folder to sync yet"*) END_KEY=" next=no-folder" ;; esac
		log_at "$END_AT" "end rc=$rc seconds=$secs$END_KEY" # provisional: the report reads a finished run
		END_LINE="$END_AT run=$RUN_ID end rc=$rc seconds=$secs$END_KEY"
	fi
	unanswered_listings
	if [ "$REPORT" -eq 1 ]; then
		# A copy of the prompt that is not this installer's started the attempt (--log-start said so and
		# stopped it). Its own text may still end at this report: the NEXT says what to do instead, and
		# nothing invites sending it: the report goes to its own file (stopped_report_note), no bring-back
		# file is written (the last one stays as it is), and no "bring back:" or issue link line is printed.
		# So for any other run that writes a report after such an attempt, with no --log-start since (a plain
		# install.sh the stopped copy's Doctor asked for): it was reported "fully one command" with an issue
		# link titled for the old copy (B13 round 20 X19). Its own NEXT stays, since its work is real and a
		# later stand-alone run is legitimate; one clause says why nothing is to be sent (stopped=2).
		if tell="$(friction_attempt_stopped)"; then
			stopped=1
			[ "$REPORT_ONLY" -eq 1 ] || stopped=2
			REPORT_PATH="$SETUP_DIR/stopped-copy-report.md"
		fi
		# A stopped run still finishes its report, and a further stop is only recorded (Y16): say so now, since
		# bash runs no trap inside the report's $( ), and nothing else says why the run has not ended yet.
		if [ -n "$SIG_RC" ] || [ "${NEXT_MSG#this run was stopped }" != "$NEXT_MSG" ]; then
			printf 'finishing the setup report before this run stops, up to about 120 s; stopping again does not end it sooner\n' >&2
		fi
		write_report "$rc"
		case $? in
		0)
			suffix=" [setup report: $REPORT_PATH]"
			if [ "$stopped" -eq 2 ]; then
				stopped_report_note "$kept" || warn "could not mark $REPORT_PATH as not to be sent"
				[ "$REPORT_BY" != agentsync ] || rendered_by_note || warn "could not name the build that rendered $REPORT_PATH" # B13 round 37 C1215
				NEXT_MSG="${NEXT_MSG:+$NEXT_MSG; }the last setup attempt was a copy of the prompt this installer stopped at step 1; its report is not to be sent, so paste the current prompt into a new session to report a setup"
			elif [ "$stopped" -eq 1 ]; then
				stopped_report_note "$kept" || warn "could not mark $REPORT_PATH as not to be sent"
				[ "$REPORT_BY" != agentsync ] || rendered_by_note || warn "could not name the build that rendered $REPORT_PATH" # B13 round 37 C1215
				# What to do instead is the fix the stop logged: copy the prompt again, or, for a copy newer
				# than a checkout that does not follow main, point the checkout there (B13 round 5 F17, F18).
				# Only a fix this installer writes for a newer copy is repeated; any other text in that column
				# (an older installer's, a hand edit) gets the copy-again sentence. The version this installer
				# is for is said once, of the installer: inside the copy-again sentence's own brackets, or
				# after "this installer" for a newer copy's fix, where a bracket at its end read as part of
				# its last clause and came right before the bring-back one (B13 round 6 G9, G19).
				ver=""
				case "$tell" in
				"copy the prompt again from $PROMPT_SOURCE (\"Set up on a new Mac: one prompt\") and paste it into a new session"[:\;]* | \
					"point this Mac's checkout at main of $CANON_REPO "*)
					ver=", which is for setup prompt v$SETUP_PROMPT_COMPAT"
					;;
				*) tell="copy the prompt again from $PROMPT_SOURCE (\"Set up on a new Mac: one prompt\"; this installer is for setup prompt v$SETUP_PROMPT_COMPAT) and paste it into a new session" ;;
				esac
				# R18: bring-back.md is named only where one exists, and not as "finished": a failed
				# attempt's report writes it too. Its bracket stands after "bring it back", which it is about:
				# after the fix it read as part of the fix's last clause (B13 round 7 H18). No colon inside
				# it, as the fix's colon follows.
				held=""
				[ ! -f "$back" ] || held=" ($back was not touched and still holds the report of the last attempt that was not stopped)"
				NEXT_MSG="this report is of an attempt started by a copy of the setup prompt that does not match this installer$ver, so do not send it or bring it back$held: $tell"
			else
				# A stopped copy's report from before is stale from here (it names this file as the last
				# report that was not stopped), and nothing this attempt prints names it (B13 round 4 Q20).
				# A dry run (2) and a report not written (*) leave it.
				rm -f "$SETUP_DIR/stopped-copy-report.md"
				# an older installed agentsync rendered a step 1 stop: before bring-back.md embeds the report
				[ "$REPORT_BY" != agentsync ] || step1_report_note || warn "could not reword $REPORT_PATH in this checkout's words"
				[ "$REPORT_BY" != agentsync ] || rendered_by_note || warn "could not name the build that rendered $REPORT_PATH"
				if write_bring_back; then wrote=1; else wrote=0; warn "could not write $back${BACK_WHY:+: $BACK_WHY}"; fi
				link="$(report_issue_link)"
				if [ -n "$link" ]; then
					[ "$REPORT_ONLY" -eq 0 ] ||
						NEXT_MSG="review $back and copy that one file back privately, or paste the setup report into the issue the link above opens (nothing is sent for you)"
					say "$ISSUE_LINK_PREFIX$link" # the last line before NEXT (step 3 of the setup prompt names it)
				fi
				# not "that one file" while it lacks a kept patch: the remedy first, with a link or without one (B13
				# round 14 Q20, Q29); the command by name, since an agent relays this line where "this command" is
				# none (B13 round 18 V17, V79, as round 15 S23 for section 3's line); still no file name
				if [ "$REPORT_ONLY" -eq 1 ] && [ "$wrote" -eq 1 ] && [ "$BACK_UNREAD" -gt 0 ]; then
					up="$BACK_UNREAD kept patch files" uthem="them readable (chmod u+r on the files"
					[ "$BACK_UNREAD" != 1 ] || { up="1 kept patch file" uthem="it readable (chmod u+r on the file"; }
					NEXT_MSG="$back does not hold $up this account cannot read (see the warning above): make $uthem in $SETUP_DIR/local-work) and run $LOCAL_WORK_AGAIN again, then review $back and copy that one file back privately${link:+, or paste the setup report into the issue the link above opens} (nothing is sent for you)"
				fi
				# Local-work branches with commits of their own and no patch (only counted when no patch is unread):
				# only section 3 said how to add them (B13 round 21 Y23). Advice beside the review, never a step
				# before it, as the cut-off clause below: a branch at an older commit of origin/main counts while
				# format-patch writes nothing for it, so it comes back on every run, and the line says so, naming
				# section 3's command (B13 round 23 A27: "a branch that writes nothing" named none). No branch
				# is named.
				if [ "$REPORT_ONLY" -eq 1 ] && [ "$wrote" -eq 1 ] && [ "$BACK_BRANCHES" -gt 0 ]; then
					up="$BACK_BRANCHES local-work branches"
					[ "$BACK_BRANCHES" != 1 ] || up="1 local-work branch"
					NEXT_MSG="$back does not carry the commits of $up (its section 3 says how to add them as patches, then run $LOCAL_WORK_AGAIN again; a branch for which section 3's format-patch command writes no patch holds no new commit, and this line then comes back on every run); either way, review $back and copy that one file back privately${link:+, or paste the setup report into the issue the link above opens} (nothing is sent for you)"
				fi
				# B13 round 19 W3: a part the report's time limit cut off (its doctor on a busy Mac) asked for the
				# report again only inside the report. The NEXT the agent relays says so too, as advice beside the
				# review, never a step before it: a doctor that is always slow would hold the bring-back or loop an
				# agent. The marker is setup_report._IDLE_AGAIN, which the doctor, evidence, install source and
				# background sync lines write when cut, and so does an evidence line whose only gap is a state file a
				# sync held (B13 round 20 X37): the words name no cause, the Summary does. An older installed
				# agentsync without it adds nothing. Before the remedy for an unreadable patch, which keeps its words.
				# Read only at the start of those four lines (lane RA's round 33 ruling 83, C702 and C720: a git or a
				# launchctl the report could not ask): the Summary and the friction log both repeat an agent's notes
				# word for word, and a note that quoted the advice faked a cut-off (B13 round 21 Y66). The Loop line
				# writes no marker when its read is cut, so the second grep reads its own words (REPORT_LOOP_CUT,
				# B13 round 34 ruling 97, C821). A Mac that stays busy gets more time, which the report's own
				# AGENTSYNC_REPORT_TIME_LIMIT clamps and an older build ignores, and which this run's environment
				# passes on (ruling 83: C726); named only where it can help (report_time_helps, C834).
				if [ "$REPORT_ONLY" -eq 1 ] && [ "$wrote" -eq 1 ] && [ -f "$REPORT_PATH" ] &&
					{ LC_ALL=C grep -qE '^- (doctor|evidence|install source|background sync): .*write the report again when this Mac is idle' "$REPORT_PATH" ||
						LC_ALL=C grep -qE "$REPORT_LOOP_CUT" "$REPORT_PATH"; }; then
					# Y23's branch NEXT already owns the one "either way" before the review: "also" then joins the
					# two pieces of advice (B13 round 22 Z44: the line said "either way" twice)
					join="; either way, "
					case "$NEXT_MSG" in *"; either way, "*) join="; also, " ;; esac
					limit=""
					! report_time_helps "$REPORT_PATH" || limit=", or put AGENTSYNC_REPORT_TIME_LIMIT=60 in front of that command if it stays busy"
					NEXT_MSG="part of the report was cut off or not measured (its Summary says which, and why): if this Mac was busy, run $LOCAL_WORK_AGAIN again once it is idle$limit$join$NEXT_MSG"
				fi
				# A bring-back.md this run could not write is not named as the file to review, with a link or
				# without one: the files it would hold are, the ones not redacted as private, and one an earlier
				# attempt wrote is said to be that, not this one (B13 round 12 N71). It is left as it is.
				if [ "$REPORT_ONLY" -eq 1 ] && [ "$wrote" -eq 0 ]; then
					held=""
					# inside the one bracket, and the path once (B13 round 13 O14: two brackets side by side)
					[ ! -f "$back" ] || held="; the one there now is an earlier attempt's file, not this one's, so do not send it"
					NEXT_MSG="$back could not be written (see the warning above$held): copy $REPORT_PATH back privately${link:+, or paste it into the issue the link above opens}, and if $SETUP_DIR/fix-request.md or $SETUP_DIR/local-work holds anything, copy it back privately too (it is not redacted); or fix the cause and run this command again (nothing is sent for you)"
				fi
			fi
			;;
		2) ;; # a dry run: printed, not written
		*)
			if [ "$REPORT_ONLY" -eq 1 ]; then
				rc=1
				NEXT_MSG="the setup report could not be written (see the warning above); send ${SETUP_LOG%/*}/friction.md instead"
			fi
			;;
		esac
	fi
	# a signal while this ran: its code is the run's, with on_signal's error, and the NEXT says to run again
	# first, before what the run had said (a second signal after on_signal's keeps that NEXT)
	if [ -n "$SIG_RC" ]; then
		rc="$SIG_RC"
		case "$NEXT_MSG" in
		"this run was stopped "*) ;;
		*)
			LAST_ERROR="install.sh was stopped by a signal ($(rc_meaning "$rc")) before it finished"
			stop_line "$rc"
			NEXT_MSG="this run was stopped while it wrote its report ($(rc_meaning "$rc")); it is safe to re-run: ${RERUN:-$SELF$RERUN_ARGS}${NEXT_MSG:+; the run had said: $NEXT_MSG}"
			;;
		esac
	fi
	finish_setup_log "$rc"
	# Last, so it also covers what this run wrote and what the agent wrote before it: --report-only is the
	# prompt's last command and comes right after the agent's last write to fix-request.md.
	[ "$DRY_RUN" -eq 1 ] || {
		tighten_setup_tree "$SETUP_DIR"
		warn_setup_tree_open "$SETUP_DIR"
	}
	[ -z "$DOCTOR_LOG" ] || rm -f "$DOCTOR_LOG"
	[ -z "$SYNC_OUT" ] || rm -f "$SYNC_OUT"
	[ -z "$LOOP_OUT" ] || rm -f "$LOOP_OUT"
	[ -z "${HELD:-}" ] || rm -f "$HELD" # step 4 held line file, when the run ended inside the loop (J13)
	[ -z "$NEXT_MSG" ] || say "NEXT: $NEXT_MSG$suffix"
	[ "$JSON_OPEN" -eq 0 ] || json_end "$rc"
	stop_capture
	exit "$rc"
}
# The issue link the setup report ends with (its last line, when it starts with $ISSUE_URL), else empty.
# Byte-wise: the shell report can hold a byte that is not UTF-8 (a log line's), where BSD sed stops.
# Empty too for a report that says it is for a private copy only (a "Private only:" line, either writer's,
# at the start of a line): no line, issue link or NEXT, then offers the public issue (B13 round 6 G47, G65).
report_issue_link() {
	local l
	# in the Redaction part only: a friction line that quotes an earlier report's is not this report's flag
	! LC_ALL=C awk '$0 == "## Redaction" { r = 1 } r && index($0, "Private only:") == 1 { f = 1 } END { exit !f }' \
		"$REPORT_PATH" 2>/dev/null || return 0
	l="$(LC_ALL=C sed '/^[[:space:]]*$/d' "$REPORT_PATH" 2>/dev/null | LC_ALL=C tail -1)"
	case "$l" in
	"$ISSUE_URL"*) printf '%s' "$l" ;;
	esac
}

# A signal (a coding tool's timeout sends SIGTERM) still ends through on_exit: the log's end line, the report
# and a NEXT line that says to run the same command again.
on_signal() {
	local prev=$? # the status of the command the signal waited for: the trap keeps it
	# on_exit has begun (a signal before it set its own traps): record it, and let it finish
	[ "$EXITING" -eq 0 ] || {
		SIG_RC="$1"
		return 0
	}
	LAST_ERROR="install.sh was stopped by a signal ($(rc_meaning "$1")) before it finished"
	stop_line "$1"
	NEXT_MSG="this run was stopped before it finished ($(rc_meaning "$1")); it is safe to re-run: ${RERUN:-$SELF$RERUN_ARGS}"
	# a SIGTERM to install.sh alone is acted on once the foreground uv run ends: one that ended 0 installed
	# agentsync, so its step is done, not failed (on_exit; B13 round 36 C1119). The stamp is still not written,
	# so a re-run reinstalls.
	if [ "${AGENTSYNC_UV_RUNNING:-0}" -eq 1 ] && [ "$prev" -eq 0 ]; then AGENTSYNC_DONE_BEFORE_SIGNAL=1; fi
	exit "$1"
}
# What macOS calls the app behind a ~/Library/CloudStorage entry ("OneDrive-Contoso" -> OneDrive).
provider_label() {
	case "$1" in
	OneDrive* | SharedLibraries*) printf 'OneDrive' ;;
	GoogleDrive*) printf 'Google Drive' ;;
	*) printf '%s' "${1%%-*}" ;;
	esac
}
# Whether CloudStorage folder $1 shows provider $2's app signed out, by ops/doctor.py's _missing_source_fix
# rule: 0 signed out (the provider folder gone with no other folder of that app, the name before its first "-",
# beside it; or there and holding no folder or file the list would show, a stale one: hidden entries do not
# count); 2 the provider folder gone while another folder of that app is there (another account: doctor names
# the sign-in with that account, or the path); 1 signed in; 3 a SharePoint library folder
# (OneDrive-SharedLibraries-<org>) gone, or there and showing nothing, beside its organization's OneDrive-<org>:
# a library not synced on this Mac, never a sign-in (doctor's B13 round 12 N53 branch and round 13 O52; B13
# round 13 O41, O48, O57). The organization is read as org_of reads it: the text after the prefix, trimmed, and
# never empty or Personal. A symlink, dangling or not, is there, as lexists reads it, and a provider folder
# this account cannot read counts as signed in, as doctor reads it (B13 round 12 N61). Arguments: CS PROVIDER.
signed_out() {
	local f app="${2%%-*}" org=""
	case "$2" in
	OneDrive-SharedLibraries-*)
		org="${2#OneDrive-SharedLibraries-}"
		org="${org#"${org%%[![:space:]]*}"}"
		org="${org%"${org##*[![:space:]]}"}"
		case "$org" in
		"" | Personal) org="" ;;
		*) [ -e "$1/OneDrive-$org" ] || [ -L "$1/OneDrive-$org" ] || org="" ;;
		esac
		;;
	esac
	if [ -e "$1/$2" ] || [ -L "$1/$2" ]; then
		[ -r "$1/$2" ] && [ -x "$1/$2" ] || return 1
		for f in "$1/$2"/*; do
			[ ! -e "$f" ] && [ ! -L "$f" ] || return 1
		done
		[ -z "$org" ] || return 3
		return 0
	fi
	[ -z "$org" ] || return 3
	for f in "$1/$app" "$1/$app"-*; do
		[ ! -e "$f" ] && [ ! -L "$f" ] || return 2
	done
	return 0
}
# This terminal app's name, as System Settings lists it, when the terminal says (else empty).
terminal_app() {
	case "${TERM_PROGRAM:-}" in
	Apple_Terminal) printf 'Terminal' ;;
	iTerm.app) printf 'iTerm' ;;
	vscode) printf 'Visual Studio Code' ;;
	WarpTerminal) printf 'Warp' ;;
	ghostty) printf 'Ghostty' ;;
	*) printf '%s' "${TERM_PROGRAM:-}" ;;
	esac
}
# uv, where step 1 finds it: on PATH, else where its installer puts it; empty when there is none.
find_uv() {
	if command -v uv >/dev/null 2>&1; then
		command -v uv
	elif [ -x "$HOME/.local/bin/uv" ]; then
		printf '%s' "$HOME/.local/bin/uv"
	fi
}
# The installed agentsync's own interpreter (uv's tool environment: the path step 2 names TOOL_PY), when
# there is one. `uv tool dir` only prints a path.
tool_python() {
	local uv dir="$HOME/.local/share/uv/tools"
	uv="$(find_uv)"
	[ -z "$uv" ] || dir="$("$uv" tool dir 2>/dev/null || printf '%s' "$dir")"
	[ ! -x "$dir/agentsync/bin/python" ] || printf '%s' "$dir/agentsync/bin/python"
}
# Whether the last install's stamp names this clean checkout at the same commit. A commit of "-" (unread) or
# one ending in -dirty never matches.
stamp_is_current() { # STAMP AGENTSYNC SOURCE COMMIT
	case "$4" in "" | - | *-dirty) return 1 ;; esac
	[ -x "$2" ] && [ -f "$1" ] && [ "$(cat "$1" 2>/dev/null)" = "commit=$4 source=$3" ]
}
# Whether the tool environment ENV holds pypandoc_binary's pypandoc as pip installed it: every file its RECORD
# lists under pypandoc/ with a hash (the pandoc binary and the Python that finds it) is there, of the size and
# sha256 RECORD gives (urlsafe base64, unpadded), and the pandoc is executable. Nothing is run: a fresh copy's
# first start can take a minute (B13 round 16 T54).
bundled_pandoc_intact() { # ENV
	local r rec="" site path want size f got
	for r in "$1"/lib/python3*/site-packages/pypandoc_binary-*.dist-info/RECORD; do
		[ ! -f "$r" ] || rec="$r"
	done
	[ -n "$rec" ] && LC_ALL=C grep -q '^pypandoc/files/pandoc,sha256=' "$rec" || return 1
	site="${rec%/*/RECORD}"
	[ -x "$site/pypandoc/files/pandoc" ] || return 1
	while IFS=, read -r path want size; do
		f="$site/$path"
		if [ ! -f "$f" ] || [ "$(LC_ALL=C wc -c <"$f" | LC_ALL=C tr -d ' ')" != "$size" ]; then
			return 1
		fi
		got="$(LC_ALL=C /usr/bin/openssl dgst -sha256 -binary "$f" | LC_ALL=C /usr/bin/openssl base64 -A |
			LC_ALL=C tr '+/' '-_' | LC_ALL=C tr -d '=')" || return 1
		[ "sha256=$got" = "$want" ] || return 1
	done < <(LC_ALL=C grep '^pypandoc/[^,]*,sha256=' "$rec")
}
# Whether step 2 skips the reinstall: the stamp is current and the bundled pandoc is whole. Doctor's fix for a
# bundled pandoc that is missing or changed is a re-run of install.sh, which reinstalls under the sync locks
# and the TLS setting below, and at uv.lock's versions (B13 round 16 T54, T59, T60, T65); a bare `uv tool
# upgrade` had none of those and moved every dependency. One test for step 2 and for step 1's word on what step
# 2 will do, so the two cannot disagree (B13 round 11 M37).
install_is_current() { # STAMP AGENTSYNC SOURCE COMMIT
	stamp_is_current "$@" && bundled_pandoc_intact "${1%/*}"
}
# The same, for a step 2 run from this checkout with uv's tool folders as step 2 reads them (step 1 runs
# before step 2 sets UV, TOOL_DIR and COMMIT); prints the commit when it holds.
checkout_is_installed() {
	local uv c bin="$HOME/.local/bin" dir="$HOME/.local/share/uv/tools"
	uv="$(find_uv)"
	[ -n "$uv" ] && [ -e "$repo/.git" ] || return 1
	bin="$("$uv" tool dir --bin 2>/dev/null || printf '%s' "$bin")"
	dir="$("$uv" tool dir 2>/dev/null || printf '%s' "$dir")"
	c="$(checkout_commit "$repo")"
	case "$c" in *" dirty "*) return 1 ;; esac
	install_is_current "$dir/agentsync/.agentsync-install-source" "$bin/agentsync" "$repo" "$c" && printf '%s' "$c"
}
SYNCED_MARK="[synced]" # what --list-folders writes before a folder the config already syncs
# A sync reads the whole tree under a synced folder, so a listed folder inside one is synced too, and one
# that holds one would be read twice if it were added. Each gets its own mark.
INSIDE_MARK="[inside a synced folder]"
CONTAINS_MARK="[contains a synced folder]"
# A folder the config holds paused or retired is in sources.toml but not synced, and --source-local leaves it
# so: its row opens with one of these in the same slot as $SYNCED_MARK, and none is counted as synced (B13
# round 47 ruling 214, C3332)
PAUSED_MARK="[paused]"
RETIRED_MARK="[retired]"
# A folder inside one the config holds paused or retired is not synced either, and --source-local would add a
# folder a held one already names: its row takes one of these in the same slot, ranked below $SYNCED_MARK,
# $INSIDE_MARK, $PAUSED_MARK and $RETIRED_MARK and above $CONTAINS_MARK, counted with the held rows and refused
# when pasted (B13 round 48 ruling 220, C3506; data integrity: such a row was offered as a plain folder)
INSIDE_PAUSED_MARK="[inside a paused folder]"
INSIDE_RETIRED_MARK="[inside a retired folder]"
HELD_INSIDE_TAIL="; a folder marked $INSIDE_PAUSED_MARK or $INSIDE_RETIRED_MARK above is inside such a folder, so it is not synced either, and --source-local leaves it so too"
# A row list_shown printed with a control character escaped opens with this mark, before any other: two
# folders can show as one escaped text, so such a row is never a folder to paste (B13 round 36 C1001, C1072)
# B13 round 38 C1447 (ruling 129): the escaped form covers the line separators (since 62b46915d, C932) and, since
# 8528ea2a4, bidi and zero-width characters, none of them a control character, so the words say "hidden or
# control"; $ESCAPED_MARK_OLD and $ESCAPED_KEPT_MARK_OLD, the words before it, are still read in install.out and
# refused when pasted.
ESCAPED_MARK="[name holds a hidden or control character: rename it to sync it]"
ESCAPED_MARK_OLD="[name holds a control character: rename it to sync it]"
# A row with no control character whose name is another folder's escaped form there (a literal \n or ?, beside a
# folder named with a newline or another control character) opens with this mark in the same slot, so both rows
# of such a pair are marked and neither is choosable (B13 round 37 ruling 121, C1242, C1308, C1201, C1213, C1229)
TWIN_MARK="[name reads as another folder there: rename one of them to sync it]"
# An escaped row the config already keeps ([synced] or [inside a synced folder]) opens with this one instead,
# ESCAPED_MARK's opening words with no rename, since that folder already syncs (C1202, C1236)
ESCAPED_KEPT_MARK="[name holds a hidden or control character]"
ESCAPED_KEPT_MARK_OLD="[name holds a control character]"
# The folders the config already syncs (see "Folders already synced" in the header), read by the interpreter
# $1: prints their number, then how many of them the file $2 (one folder path per line) does not hold, then
# each of those as "$SYNCED_MARK <path>" (the path the config has, sorted), then each local folder the config
# holds paused or retired that the file does not hold, as "$PAUSED_MARK <path>" or "$RETIRED_MARK <path>"
# (sorted; counted in neither number), then each line of the file, with "$SYNCED_MARK " before a folder that is
# one of them, "$INSIDE_MARK " before one inside one of them, "$PAUSED_MARK " or "$RETIRED_MARK " before a held
# folder that is no synced one and is inside none, "$INSIDE_PAUSED_MARK " or "$INSIDE_RETIRED_MARK " before one
# inside a held folder (B13 round 48 ruling 220, C3506), and "$CONTAINS_MARK " before one that holds one. So every
# synced or held folder is printed once with its mark, the ones no line of the file names first (B13 round 47
# C3332: a held folder was listed unmarked, and --source-local left it held). Both sides go through agentsync's own rule, so a folder the config
# names through a link is still that folder. Both are then compared the way macOS names a folder, in any
# case and in either Unicode form (NFC + casefold, agentsync's own key for "the same path"): a config path
# typed in lower case, or with a composed é where the disk holds e and an accent, is that folder. Fails when
# that agentsync cannot load the config, and stops after 10 s. It uses only names every agentsync since
# 2026-09-29 has: step 1 of the setup prompt runs this before step 2 updates the tool. The one exception is
# provider_link_resolved (2026-10-13), whose import is guarded: an older agentsync gets the same single
# readlink written here with the standard library alone (B13 round 7 H7; round 6 imported it bare, so step 1
# marked nothing on every Mac set up before that day), returning the root form H34 gave the function (B13 round
# 8 J38: the copy kept the link text form, and a /tmp link under a /private/tmp home matched no listed folder). A new agentsync name goes in the same way, and
# tests/test_install_oneshot.py pins the list. -I: nothing from the folder this runs in is imported.
synced_folders() { # PYTHON LIST
	with_timeout 10 "$1" -I -c '
import os, sys, unicodedata
from pathlib import Path
from agentsync.config import canonical_source_root, load_config

try:
    from agentsync.paths import provider_link_resolved
except ImportError:  # an agentsync from before 2026-10-13: step 2 has not updated it yet

    def provider_link_resolved(path):
        p = Path(os.path.expanduser(str(path)))
        base = Path(os.path.expanduser("~/Library/CloudStorage"))
        roots = {base}
        try:
            roots.add(base.resolve())
        except (OSError, RuntimeError):
            pass
        for root in sorted(roots):
            try:
                rel = p.relative_to(root)
            except ValueError:
                continue
            if not rel.parts:
                return p
            entry = root / rel.parts[0]
            try:
                target = Path(os.path.normpath(entry.parent / os.readlink(entry)))
            except OSError:
                return p
            # in the form of the root that held p, as paths.provider_link_resolved returns it since H34 (B13
            # round 8 J38): under a home reached through a link, a link written in the other form names the
            # same folder
            return root.joinpath(target.name, *rel.parts[1:]) if target.parent in roots else p
        return p


def key(path):
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", str(path)).casefold()).rstrip("/") + "/"


# A folder stored through a provider entry that links to another provider folder is the folder listed by its
# real name: one readlink of that entry, nothing inside a domain, and the stored path is kept (B13 round 6 G39).
# A local folder the config holds paused or retired is not synced: held apart, never in synced or line 1,
# and not when a live source is that folder or a folder above it, which syncs it (B13 round 47 C3332)
synced, held = {}, {}
for s in load_config(Path(sys.argv[1])).sources:
    if s.kind.value == "local" and s.state.value == "live" and s.path is not None:
        synced.setdefault(key(provider_link_resolved(s.path)), str(s.path))
    elif s.kind.value == "local" and s.state.value in ("paused", "retired") and s.path is not None:
        held.setdefault(key(provider_link_resolved(s.path)), (str(s.path), s.state.value))
held = {k: v for k, v in held.items() if not any(k.startswith(f) for f in synced)}
with open(sys.argv[2], "rb") as fh:  # a newline in a name travels as RS, 0x1e (B13 round 35 C932)
    listed = [os.fsdecode(line).replace("\x1e", "\n") for line in fh.read().split(b"\n") if line]
same, inside, contains, paused, retired = (mark + " " for mark in sys.argv[3:8])
hmark = {"paused": paused, "retired": retired}
# a folder inside a held one, ranked after the held marks and before contains (C3506)
inmark = {"paused": sys.argv[8] + " ", "retired": sys.argv[9] + " "} if len(sys.argv) > 9 else {}
shown, body = set(), []
for p in listed:
    # a folder given through a provider link is the folder it leads to, as a config path is (B13 round 49 C3664)
    folder = key(canonical_source_root(provider_link_resolved(Path(p))))
    if folder in synced:
        shown.add(folder)
        body.append(same + p)
    elif any(folder.startswith(s) for s in synced):
        body.append(inside + p)
    elif folder in held:
        shown.add(folder)
        body.append(hmark[held[folder][1]] + p)
    elif inmark and any(folder.startswith(h) for h in held):
        body.append(inmark[next(v for h, v in held.items() if folder.startswith(h))[1]] + p)
    elif any(s.startswith(folder) for s in synced):
        body.append(contains + p)
    else:
        body.append(p)
first = sorted(same + path for k, path in synced.items() if k not in shown)
heldfirst = sorted(hmark[state] + path for k, (path, state) in held.items() if k not in shown)
rows = [*first, *heldfirst, *body]
out = [str(len(synced)), str(len(first)), *(row.replace("\n", "\x1e") for row in rows)]
sys.stdout.buffer.write(os.fsencode("\n".join(out) + "\n"))
' "$CONFIG" "$2" "$SYNCED_MARK" "$INSIDE_MARK" "$CONTAINS_MARK" "$PAUSED_MARK" "$RETIRED_MARK" \
	"$INSIDE_PAUSED_MARK" "$INSIDE_RETIRED_MARK"
}
# The sources the manifest still mirrors (present file rows) whose [[source]] block is gone from the config,
# read by the interpreter $1 as cycle.vanished_sources reads them, which step 2's status FAILs on and every sync
# refuses (B13 round 16 T6, T30): prints how many match no folder of the file $2 (the list's unmarked folders,
# one per line), then each listed folder that one --source-local adds back: the folder the manifest recorded as
# that source's root (meta scope_root:<id>, "<run>:<path>", which every sync since 2026-10-06 writes), whose
# derive_source_id (the configured ids taken, as add-source derives it) is that id. A name alone never matches:
# a folder of the same name elsewhere is another folder. A source the inbox step 2 adds back is none.
# A read-only open of the manifest that leaves no -wal or -shm beside it, for a build older than
# manifest.open_read_only and doctor._probe_uri, whose rule this is (B13 round 31 C526; round 33 C727: a plain
# mode=ro open of a WAL database makes both, 0400 over a 0400 manifest, so --list-folders, which says it installs
# nothing, left them, and step 2's chmod then named three files): with both sides there, or a -journal, a plain
# mode=ro, which makes nothing then; with no -wal or an empty one and no -shm, immutable=1, which takes no lock, so
# the caller checks manifest_stamps before and after; a -wal with frames and no -shm, which any open makes, is not
# read: None. Python, spliced in front of each reader that opens the manifest.
MANIFEST_RO_PY='
import os, stat
def manifest_ro_uri(db):
    real = os.path.realpath(db)
    def side(suffix):
        try:
            return os.lstat(real + suffix)
        except OSError:
            return None
    plain = db.as_uri() + "?mode=ro"
    wal, shm, journal = side("-wal"), side("-shm"), side("-journal")
    if journal is not None or (wal is not None and shm is not None):
        return plain
    if wal is not None and not (stat.S_ISREG(wal.st_mode) and wal.st_size == 0):
        return None
    return plain + "&immutable=1"
def manifest_stamps(db):
    real, out = os.path.realpath(db), []
    for name in (real, real + "-wal"):
        try:
            st = os.stat(name)
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return out
'
# A reader of its own, after synced_folders and allowed to fail: the list and its marks do not depend on it.
# The manifest is opened read-only (manifest.open_read_only, an in-memory copy, or MANIFEST_RO_PY on a build
# without it; never agentsync's Manifest, which migrates it), with the
# same query as setup_report._live_refusal, and a manifest it cannot read is none. Only names every agentsync
# since 2026-09-29 has, PRESENT_STATES behind a guard. Prints no source id: the report names none either.
vanished_folders() { # PYTHON LIST
	with_timeout 5 "$1" -I -c "$MANIFEST_RO_PY"'
import os, sqlite3, sys
from pathlib import Path
from agentsync.config import canonical_source_root, derive_source_id, load_config
from agentsync.paths import expand

try:
    from agentsync.model import PRESENT_STATES

    states = [st.value for st in PRESENT_STATES]
except ImportError:
    states = ["live", "dataless", "quarantined", "refused"]
config = load_config(Path(sys.argv[1]))
configured = {s.id for s in config.sources}
db = expand(config.state_paths.db)
vanished, roots = set(), {}
if db.is_file():
    try:
        before = None
        try:
            from agentsync.manifest import open_read_only

            conn = open_read_only(db, 1.0)
        except ImportError:
            uri = manifest_ro_uri(db)
            # only an immutable read is checked: a plain one reads a running sync through its locks
            before = manifest_stamps(db) if uri and "immutable" in uri else None
            conn = sqlite3.connect(uri, uri=True, timeout=1.0) if uri else None
        if conn is not None:
            marks = ", ".join("?" for _ in states)
            try:
                rows = conn.execute(
                    "SELECT source_id, COUNT(*) FROM items WHERE is_dir = 0 "
                    f"AND state IN ({marks}) GROUP BY source_id",
                    states,
                ).fetchall()
                vanished = {str(sid) for sid, n in rows if str(sid) not in configured and n}
                try:
                    roots = dict(
                        conn.execute("SELECT key, value FROM meta WHERE key LIKE ?", ("scope_root:%",)).fetchall()
                    )
                except sqlite3.Error:
                    roots = {}
            finally:
                conn.close()
            if before is not None and manifest_stamps(db) != before:  # a checkpoint under the read: none
                vanished, roots = set(), {}
    except (sqlite3.Error, OSError):
        vanished, roots = set(), {}
inbox = canonical_source_root(expand(config.docs_repo).parent / "inbox")
if not any(s.path is not None and s.path == inbox for s in config.sources):
    vanished.discard(derive_source_id(inbox, configured))
with open(sys.argv[2], "rb") as fh:  # a newline in a name travels as RS, 0x1e (B13 round 35 C932)
    listed = [os.fsdecode(line).replace("\x1e", "\n") for line in fh.read().split(b"\n") if line]
back = {}
for p in listed:
    folder = canonical_source_root(Path(p))
    sid = derive_source_id(folder, configured)
    root = str(roots.get("scope_root:" + sid, "")).partition(":")[2]
    if sid in vanished and sid not in back and root == str(folder):
        back[sid] = p
out = [str(len(vanished) - len(back)), *(p.replace("\n", "\x1e") for p in back.values())]
sys.stdout.buffer.write(os.fsencode("\n".join(out) + "\n"))
' "$CONFIG" "$2"
}
# What step 2's config step will stop on in the config $CONFIG, read by the interpreter $1 (B13 round 17 U12):
# prints "policy" when policy.load_policy refuses it (a policy.toml beside it, a [policy] value), "governance"
# when governance.load_governance refuses its [governance] table, and "state" when the manifest is a file that
# is no database or a damaged one (doctor.manifest_unreadable, the read-only probe init's exit 65 uses), one
# word a line. load_config alone, which the readers above use, reads neither policy.toml nor [governance], so
# the list said "(none is needed)" over a config step 2 then stopped on. Also "remote" when that table loads
# and the docs repo has a git remote it does not allow (governance.remote_policy_findings, the check
# cli._refuse_remotes makes before init and add-source exit 1; never after "governance", which stops first),
# and "state-table" when the schema reads but a table's or an index's first page does not (SELECT 1 from each
# table NOT INDEXED and through each index INDEXED BY, read only: status reads the schema and some tables, so
# such damage stopped step 2 with nothing said at step 1; damage deeper in a table still shows only at a read
# of it) (B13 round 18 V9, V21, V36). A plain SELECT 1 from a table is answered from its smallest covering
# index, so it read neither the table's own pages nor any other index, and the real schema's items page said
# "(none is needed)" (round 19 W1, W10); an error other than a damaged page (an older SQLite refusing an
# INDEXED BY) skips that one b-tree. This checkout's manifest_unreadable reads every table's (round 19 W41) and
# every index's (round 20 X50) root page the same way, so an installed build of it says "state", and
# "state-table" comes only from an older one, whose damage step 2's reinstalled build stops on at its config
# step (round 20 X72). "state-owner" when another account owns the state folder or the manifest, and
# "state-access" when this account lacks read and write on one (and search on the folder), as doctor's
# state_dir lines judge them: the manifest probes, whose open fails as CANTOPEN, said nothing, and step 2 then
# stopped at its config step (round 20 X9, X29); then no other read of the file is made. "state-refused" when
# no chmod fixes it (its own mode already allows it, so an ACL or a sandbox refuses it, a folder above it this
# account cannot search, a volume mounted read-only, or a doctor.state_path_fix fix that is no chmod: the
# person's, round 21 Y24; round 22 Z79: the read-only volume, whatever the file's mode), and
# "state-side-owner", "state-side-access" or "state-side-refused" for the -wal or the -shm, which init opens
# past, so only step 2's status or sync may stop on it (round 21 Y57). "state-notfile" when the manifest's path
# is a folder (or a socket or a fifo, or a symlink to one or a link loop: round 23 A46), not a file: it passes stat, owner and access, so no word was said, and
# every build's init stops on it at step 2's config step; its fix keeps history only by a person's choice
# (MANIFEST_FIX), so it is the person's (round 22 Z11). "state-notdir", judged first and alone, when something
# that is not a folder sits where the state folder or a folder above it belongs (stat follows a symlink, so one to
# a real folder passes): the access probe gave the agent a chmod of that file (round 23 A2, A6, A21, A32, A80).
# "state-lost" when no manifest is there while heartbeat.json beside it records a pass (manifest.manifest_lost,
# inlined, as the installed build may predate it): every init step 2 reinstalls stops on it, and the choice
# is the person's (round 24 ruling 7: B3, B24, B33, B41, B48, B69, B83, B85; step 1 said "(none is needed)").
# "state-side-notfile" when a -wal or -shm is a folder, a fifo, a socket or a link, not a file (a link only
# beside a manifest that is no link: beside one, SQLite keeps its sides at the target, round 27 P35): no mode
# fixes it, and moving it aside is the person's (round 24 B52: it got the agent's chmod words), with a
# "sideodd-<side>-<kind>" line for each such side, read apart, to name it (round 27 P119). "state-file-notfile",
# with its "role-<which>" line, when the lock, the heartbeat or a governance file is not a regular file where
# one belongs, as the installed build's own doctor.state_not_a_file finds it: init stops on it before anything
# else here (round 27 ruling 16). "state-dir-write" when the
# state folder is this account's own and it can open but not write it while the manifest, its -wal and its -shm
# are all there for it, which init opens past: step 2 stops at its status step, on the chmod 700 (B12).
# "state-file-owner", "state-file-access" or "state-file-refused" for the lock, the heartbeat, governance/ or its
# holds.json, purge queue, suppressed.json or audit.jsonl, the files status checks by name, each by the access
# its step needs, when nothing above is said (A17, A83; round 24 B10, B54, B59, B81, B105), with a
# "role-<which>" line the list reads apart, to name it (B13). Fixed words only,
# never the error's text, which can quote a host or a label (a finding names the remote's URL). A reader of
# its own, after synced_folders and allowed to fail: a name an older agentsync lacks reads nothing for that
# check (manifest_unreadable falls back to the same read-only schema read; the remote check catches every
# exception, a git call's included, so it cannot take the other words with it). -I: nothing from the folder
# this runs in is imported.
config_errors() { # PYTHON [MISPLACED: misplaced_reader's line]
	with_timeout 5 "$1" -I -c "$MANIFEST_RO_PY"'
import errno, json, os, sqlite3, stat, sys
from pathlib import Path
from agentsync.config import ConfigError, load_config
from agentsync.paths import expand

config = load_config(Path(sys.argv[1]))
words = []
try:
    from agentsync.policy import load_policy
except ImportError:
    load_policy = None
if load_policy is not None:
    try:
        load_policy(config)
    except ConfigError:
        words.append("policy")
try:
    from agentsync.governance import load_governance
except ImportError:
    load_governance = None
if load_governance is not None:
    try:
        gov = load_governance(config.config_path)
    except ConfigError:
        words.append("governance")
    else:
        try:
            from agentsync.governance import remote_policy_findings

            repo = expand(config.docs_repo)
            if (repo / ".git").exists() and remote_policy_findings(repo, gov):
                words.append("remote")
        except Exception:
            pass
db = expand(config.state_paths.db)
try:
    from agentsync.ops.doctor import state_path_fix
except ImportError:  # an older agentsync: a mode that refuses this account is fixed by a chmod

    def state_path_fix(root, path):
        return "chmod"


try:  # a manifest, -wal or -shm judged at its resolved path, against its resolved folder (lane B round 28 I52)
    from agentsync.ops.doctor import own_path_fix
except ImportError:  # an older build: the same judge, inlined

    def own_path_fix(p):
        r = Path(os.path.realpath(p))
        return state_path_fix(r.parent, r)


# a state folder, manifest, -wal or -shm this account cannot open: another account owns one, or it lacks read
# and write (and search, for the folder) for this one; its probes below could not open it either. The folder
# and the manifest stop the config step; a -wal or -shm only a status or a sync that writes it. One of this
# account whose mode already allows it (an ACL, a sandbox), that a folder above it hides, that is on a volume
# mounted read-only (whatever its mode: a chmod fails there), or whose fix doctor.state_path_fix gives as no
# chmod, is for the person to fix: no chmod changes it
def not_a_file(p):
    """No regular file, a symlink judged by what it points to (round 23 A46): a link to a folder, or a loop."""
    mode = p.lstat().st_mode
    if stat.S_ISLNK(mode):
        try:
            mode = p.stat().st_mode
        except FileNotFoundError:  # a dangling link: no manifest yet
            return False
        except OSError as exc:
            return exc.errno == errno.ELOOP
    return not stat.S_ISREG(mode)


try:
    notfile = not_a_file(db)
except OSError:
    notfile = False


def lost(p):
    """manifest.manifest_lost, inlined, since the installed build that runs this may predate it (round 24
    ruling 7): no manifest, in a folder this account can use, while heartbeat.json beside it records a pass. A
    symlink to a missing file is a missing manifest, as manifest_lost reads it since round 24 B64 (round 25 D33:
    this copy predated it, so step 1 predicted no stop for a dangling link). A regular file, not a link,
    shorter than 100 bytes, the header of a manifest, is lost too, as lane B round 28 I92 reads it (SQLite
    opens 0 or 1 byte as a new database): lostshort says so, and a link through a file is to nothing. A link
    to such a short file is judged as that file (lane B round 29 C202: SQLite opens what the link reaches)."""
    global lostshort
    lostshort = False
    try:
        st = p.lstat()
        if stat.S_ISLNK(st.st_mode):
            st = p.stat()  # to nothing: a missing manifest, below; to a file: judged as that file (C202)
        if not stat.S_ISREG(st.st_mode) or st.st_size >= 100:
            return False
        lostshort = True
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return False
    if not os.access(p.parent, os.R_OK | os.W_OK | os.X_OK):
        return False  # a folder this account cannot use: its own word comes first
    # never a blocking open: a fifo at heartbeat.json held this probe until with_timeout killed it, and every
    # word with it (round 25 D46; round 26 E31, E56). One that is there but cannot be read (not a regular
    # file, a link that reaches no file through a file or a loop, not UTF-8 or JSON, not an object, refused)
    # cannot rule earlier passes out: "unread", lost all the same, as manifest.lost_words reads it since lane
    # B round 27 P111 (ruling 17: it was read as no record, a first start); none there is a first start, and a
    # link to nothing is one that cannot be read, as lane B round 29 C118 reads it (agentsync renames a
    # regular file there, so a person made the link: step 2 started a new manifest unasked)
    hb = p.parent / "heartbeat.json"
    try:
        hb.lstat()
    except OSError:
        return False
    try:
        fd = os.open(hb, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:  # a link to nothing: no read, never a first start (C118)
        return "unread"
    except PermissionError:  # refused by its own mode alone: the chmod 600 of the agent first (ruling 21)
        try:
            st = hb.stat()
            ro = bool(os.statvfs(hb).f_flag & os.ST_RDONLY)
        except (OSError, AttributeError):
            return "unread"
        mine = st.st_uid == os.getuid() and stat.S_ISREG(st.st_mode) and not ro
        return "unread-mode" if mine and st.st_mode & 0o600 != 0o600 else "unread"
    except OSError:
        return "unread"
    try:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return "unread"
            raw = b"".join(iter(lambda: os.read(fd, 65536), b""))
        finally:
            os.close(fd)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return "unread"
    if not isinstance(data, dict):
        return "unread"
    return any(
        isinstance(e, dict) and (bool(e.get("last_success_at")) or (type(e.get("run_id")) is int and e["run_id"] >= 1))
        for e in data.values()
    )


def gone_link(p):
    """A symlink whose target folder does not exist or refuses a write, as doctor words a dangling manifest link
    over earlier passes (round 25 D71, D79: D-L1c): moving heartbeat.json aside alone leaves a link no sync can
    create its manifest through, so the link is removed first."""
    try:
        if not stat.S_ISLNK(p.lstat().st_mode):
            return False
        folder = Path(os.path.realpath(p)).parent
        return not (folder.is_dir() and os.access(folder, os.W_OK | os.X_OK))
    except OSError:
        return False


# something that is not a folder (a file, a symlink to one, a fifo) where the state folder or a folder above it
# belongs: stat follows a symlink, so a symlink to a real folder passes; it is no mode, owner or ACL to fix,
# and every build stops on it, so it is judged first and alone (round 23 A2, A6, A21, A32, A80)
try:
    notdir = not stat.S_ISDIR(db.parent.stat().st_mode)
except NotADirectoryError:
    notdir = True
except OSError as exc:  # a symlink loop where the folder belongs is no folder either (the review)
    notdir = exc.errno == errno.ELOOP
access = dirwrite = sidestatus = None
try:  # where sqlite keeps the -wal and -shm: beside a linked manifest target (doctor.manifest_sides, ruling 18)
    from agentsync.ops.doctor import manifest_sides
except ImportError:  # an older build: beside the manifest, as it judges them
    manifest_sides = None
sides = tuple(manifest_sides(db)) if manifest_sides else (db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"))
try:  # SQLite opens the sides beside the target of a manifest link, so a side link beside one stops nothing
    dblink = stat.S_ISLNK(db.lstat().st_mode) and manifest_sides is None  # judged at the target with the helper
except OSError:
    dblink = False


def side_kind(p):
    """What is at a -wal or -shm that is not a file a sync can open, by its own lstat, in fixed words (folder,
    fifo, socket, symlink, other), or None. Any link, to a file or to nothing: SQLite opens a side with
    O_NOFOLLOW, so init stops on it (measured; lane B round 26 E62), but beside a manifest that is a link,
    SQLite keeps its sides beside the target and a link here is none of its business, whatever it points to:
    skipped before any stat follows it, as doctor does (B13 round 27 P35: a link to a folder or a loop there
    said init stops, while doctor, status, sync and init all passed it). A fifo at the -wal this account can
    open stops nothing: SQLite removes it as it closes (measured, round 26 E15, E55); one it cannot open
    stops init, as a folder there does."""
    try:
        mode = p.lstat().st_mode
    except OSError:
        return None
    if stat.S_ISLNK(mode):
        return None if dblink else "symlink"
    if p.name.endswith("-wal") and stat.S_ISFIFO(mode) and os.access(p, os.R_OK | os.W_OK):
        return None
    for test, word in ((stat.S_ISDIR, "folder"), (stat.S_ISFIFO, "fifo"), (stat.S_ISSOCK, "socket")):
        if test(mode):
            return word
    return None if stat.S_ISREG(mode) else "other"


for p in () if notdir else (db.parent, db, *sides):
    if p == db and notfile:  # judged below, whatever its mode: it is no file to chmod (the review of Z11)
        continue
    if p in sides:  # a folder (or a link) where a -wal or -shm belongs: no mode fixes it (round 24 B52)
        kind = side_kind(p)
        if kind is not None:
            # every one stops init since lane B E65 (cli._not_a_file_stop, doctor.state_not_a_file), a folder
            # at the -shm this account can read included; that one, alone, add-source opens past (measured), so
            # on the --source-local path step 2 stops at its status step on it (B13 round 27 ruling 16: P15,
            # P56, P114; round 26 E15 measured it before E65)
            access = "state-side-notfile"
            sidestatus = kind == "folder" and p.name.endswith("-shm") and os.access(p, os.R_OK)
            break
        try:
            if stat.S_ISLNK(p.lstat().st_mode) or stat.S_ISFIFO(p.lstat().st_mode):
                continue  # a link beside a manifest link, or a fifo at the -wal it can open: no mode to read
        except OSError:
            pass
    # a -wal or -shm this account cannot read stops init as the manifest does, empty or not; only one it can
    # read but not write is opened past, to status or a sync (round 23 A78)
    word = "state-" if p in (db.parent, db) or not os.access(p, os.R_OK) else "state-side-"
    try:
        st = p.stat()
    except PermissionError:
        access = word + "refused"
        break
    except OSError:
        continue
    if st.st_uid != os.getuid():
        access = word + "owner"
        break
    # beside a WAL-mode manifest (header bytes 18 and 19 both 2) an empty -wal with no -shm holds nothing and the
    # next open removes it: no stop, whatever its mode. The plain open this probe ran before C727 removed it first,
    # so it was never judged (round 21 Y57); beside a rollback-journal manifest it stays, and is judged (PM-wal)
    if word == "state-side-" and p.name.endswith("-wal") and st.st_size == 0 and not os.path.lexists(str(p)[:-3] + "shm"):
        head = b""
        try:
            if stat.S_ISREG(os.stat(db).st_mode):
                with open(db, "rb") as fh:
                    head = fh.read(20)
        except OSError:
            pass
        if len(head) == 20 and head[18] == 2 and head[19] == 2:
            continue
    if not os.access(p, os.R_OK | os.W_OK | (os.X_OK if p == db.parent else 0)):
        want = 0o700 if p == db.parent else 0o600
        try:
            ro = bool(os.statvfs(p).f_flag & os.ST_RDONLY)
        except (OSError, AttributeError):
            ro = False
        if ro or st.st_mode & want == want:  # a volume mounted read-only: no chmod writes there
            fix = ""
        elif word == "state-side-":
            fix = "chmod"
        elif p == db.parent:
            fix = state_path_fix(Path(os.path.realpath(db.parent)), Path(os.path.realpath(p)))
        else:  # beside the target of a linked manifest, where sqlite keeps them, as the state_dir.files FAIL
            fix = own_path_fix(p)  # of doctor judges it: its folder is no state folder (B13 round 28 I52)
        ok = fix == "chmod" or fix.startswith(("chmod 600 ", "chmod 700 "))
        if ok and p == db.parent and os.access(p, os.R_OK | os.X_OK) and all(
            f.is_file() and not f.is_symlink() and f.stat().st_uid == os.getuid() and os.access(f, os.R_OK | os.W_OK)
            for f in (db, *sides)
        ):
            # a folder it can open but not write, holding the manifest, its -wal and its -shm, which init opens
            # past (it creates none there), so step 2 stops at its status step on the chmod 700; without
            # either side file init stops on creating it (round 24 B12)
            dirwrite = True
            continue
        access = word + ("access" if ok else "refused")
        break
if access is None and dirwrite:
    access = "state-dir-write"
# the files status checks by name, judged as above: step 2 stops on them at its status step, past the config
# step, so only when nothing above stops it first (round 23 A17, A83). Each by the access the step that uses
# it needs, as setup_report._refused_files reads them (round 24 B10, B54, B59, B81): the lock read and write
# (the sync opens it so, and status FAILs one it cannot: B58, lane B), the heartbeat, holds.json, the purge
# queue and suppressed.json read alone (each writer replaces its file through the folder: a 0400 one stopped
# nothing, while step 1 said step 2 stops on it), governance/ read, write and search (status FAILs a hold it
# cannot write there, B61; whoever owns it, since round 25 D45: lane B keys status on what a hold does, so a
# folder of another account that this one can use passes), holds.json, the purge queue and suppressed.json also
# when another account owns them in a sticky governance/ another account owns, where no rename replaces them
# (governance.sticky_blocker of D45, inlined for an older installed build), and audit.jsonl write alone (status opens it to append, round 23 A79: it was left
# out as read by no check). Access is judged before the owner: a file of another account that this one can
# use as it needs stops nothing (B105). want: the bits of the owner a chmod would give, so a mode of its own
# that already has them is an ACL or a volume mounted read-only, for the person. role: which one, in fixed
# words (B13)
checked = role = None
if not (notdir or notfile) and (access is None or access.startswith("state-side-") or access == "state-dir-write"):
    sp = config.state_paths
    gov = db.parent / "governance"
    rw, r = os.R_OK | os.W_OK, os.R_OK
    try:  # followed; the owner of a sticky folder may rename any file in it, so only one of another account blocks
        gst = gov.stat()
        sticky = bool(gst.st_mode & stat.S_ISVTX) and gst.st_uid != os.getuid()
    except OSError:
        sticky = False
    for p, need, want, name in (
        (expand(sp.lock), rw, 0o600, "lock"),
        (expand(sp.heartbeat), r, 0o400, "heartbeat"),
        (gov, rw | os.X_OK, 0o700, "governance"),
        (gov / "holds.json", r, 0o400, "holds"),
        (db.parent / "hold-record.json", r, 0o400, "record"),  # lane B round 29 C199: read by every lost-hold check
        (db.parent / "purge-record.json", r, 0o400, "precord"),  # lane B round 30 C381: read by the purge readers
        (gov / "purge-queue.json", r, 0o400, "queue"),
        (gov / "suppressed.json", r, 0o400, "suppressed"),
        (gov / "audit.jsonl", os.W_OK, 0o200, "audit"),
    ):
        try:
            st = p.stat()
        except PermissionError:
            checked, role = "state-file-refused", name
            break
        except OSError:
            continue
        if not (stat.S_ISDIR if want == 0o700 else stat.S_ISREG)(st.st_mode):  # no mode fixes the wrong kind
            continue
        try:
            theirs = sticky and name in ("holds", "queue", "suppressed") and p.lstat().st_uid != os.getuid()
        except OSError:
            theirs = False
        if os.access(p, need) and not theirs:
            continue
        role = name
        if st.st_uid != os.getuid():
            checked = "state-file-owner"
            break
        try:
            ro = bool(os.statvfs(p).f_flag & os.ST_RDONLY)
        except (OSError, AttributeError):
            ro = False
        if ro or st.st_mode & want == want:
            fix = ""
        else:
            fix = state_path_fix(Path(os.path.realpath(db.parent)), Path(os.path.realpath(p)))
        ok = fix == "chmod" or fix.startswith(("chmod 600 ", "chmod 700 "))
        checked = "state-file-" + ("access" if ok else "refused")
        break
if access in ("state-side-access", "state-dir-write") and checked in ("state-file-owner", "state-file-refused"):
    access = None  # the stop of the person is the one to say: the chmods of the agent alone would not end it
# a lock, heartbeat or governance file that is not a regular file where one belongs (a folder, a fifo, a
# link...): init stops on it before it opens anything (cli._not_a_file_stop), so ahead of the lost manifest
# and every access word, while step 1 said "(none is needed)" (B13 round 27 ruling 16: P113, P125, P142).
# Judged by doctor.state_not_a_file of this checkout, the build step 2 installs, else of the installed build
# (misplaced_reader, run apart and passed in; B13 round 28 I96), never re-implemented here: its first finding,
# the manifest and its sides included, so a side or a manifest init stops on first keeps its own word below;
# nothing when neither build can say
misplaced = misodd = None
if not notdir:  # its reader, run apart (misplaced_reader): "<role> <kind>", "-" for none, nothing when it failed
    mis = (sys.argv[2] if len(sys.argv) > 2 else "").split()
    if mis and mis[0] != "-":
        misplaced, misodd = mis[0], (mis[1] if len(mis) > 1 else None)
if misplaced:
    checked, role = "state-file-notfile", misplaced  # its role- line, as the status-step files give theirs
    if misodd:
        words.append("misodd-" + misodd)  # read apart from the words, as sideodd- is (B13 round 28 I20, I35)
if notdir:
    words.append("state-notdir")
elif misplaced:
    pass
elif (lostdb := lost(db)):  # step 2 reinstalls this checkout, whose init stops on it before any other open (ruling 7):
    words.append("state-lost")  # a shut -wal left beside it would get a chmod that ends nothing (the review)
    if lostshort:  # there, but too short to be one: the damaged manifest fix (lane B round 28 I92)
        words.append("lost-short")
    elif gone_link(db):
        words.append("lost-link")  # read apart from the words, as a role- line is (round 25 D79)
    elif db.is_symlink():  # a link to nothing in a folder a sync can write: named as one (round 26 E19)
        words.append("lost-dangling")
    # heartbeat.json there but unreadable: named so (round 27 P111, ruling 17), beside the link kind, a fact
    # of its own (B13 round 28 I56: a link beside it was said to record earlier passes)
    if lostdb in ("unread", "unread-mode"):
        words.append("lost-unread")
    if lostdb == "unread-mode":  # heartbeat.json of this account, at a mode that refuses it (I42, ruling 21)
        words.append("lost-hbmode")
elif access:
    words.append(access)
    if sidestatus:
        words.append("side-status")  # read apart from the words, as a role- line is (round 26 E15)
    if access == "state-side-notfile":  # each side that is not a file, and what is there (B13 round 27 P119)
        for s in sides:
            if side_kind(s):
                words.append("sideodd-" + ("wal" if s.name.endswith("-wal") else "shm") + "-" + side_kind(s))
elif notfile:  # a folder (or a socket, a fifo) where the manifest belongs: every build stops on it
    words.append("state-notfile")
elif db.is_file():
    # A build with _probe_uri: its manifest_unreadable reads every table and index and leaves no file. An older
    # one opens plain, which makes the side files, so never that one: this rule, then the b-trees below (C727).
    whole = True
    try:
        from agentsync.ops.doctor import _probe_uri, manifest_unreadable
    except ImportError:
        whole = False

        def manifest_unreadable(path):
            uri = manifest_ro_uri(path)
            if uri is None:
                return None
            before = manifest_stamps(path)
            try:
                conn = sqlite3.connect(uri, uri=True, timeout=0.5)
                try:
                    conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
                finally:
                    conn.close()
            except sqlite3.OperationalError:
                return None
            except sqlite3.DatabaseError as exc:
                # an immutable read that a checkpoint moved under is no finding
                return exc if "immutable" not in uri or manifest_stamps(path) == before else None
            return None

    if manifest_unreadable(db) is not None:
        words.append("state")
    else:
        # That build read them just now: nothing more to open.
        uri = None if whole else manifest_ro_uri(db)
        if uri is not None:
            try:
                before = manifest_stamps(db)
                found = False
                conn = sqlite3.connect(uri, uri=True, timeout=0.5)
                try:
                    # every table and index (a view or trigger has no b-tree); upper case, as the shell report
                    # reads a lower-case word in the strings of this program as one it prints
                    trees = conn.execute("SELECT type, name, TBL_NAME FROM sqlite_master WHERE ROOTPAGE > 0").fetchall()
                    for kind, name, table in trees:
                        q = "\"%s\"" % name.replace("\"", "\"\"")
                        if kind == "table":
                            q += " NOT INDEXED"
                        else:
                            q = "\"%s\" INDEXED BY %s" % (table.replace("\"", "\"\""), q)
                        try:
                            conn.execute("SELECT 1 FROM %s LIMIT 1" % q).fetchall()
                        except sqlite3.DatabaseError as exc:
                            if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (11, 26):
                                found = True
                                break
                finally:
                    conn.close()
                # an immutable read that a checkpoint moved under is no finding
                if found and ("immutable" not in uri or manifest_stamps(db) == before):
                    words.append("state-table")
            except sqlite3.Error:
                pass
if checked:
    words.append(checked)
    words.append("role-" + role)  # read apart from the words: step 1 names the file (B13)
sys.stdout.write("".join(w + "\n" for w in words))
' "$CONFIG" "${2:-}"
}
# A newline in a folder name travels in the list's files as RS (0x1e), so each folder is one line for wc, sort,
# the cap and every loop (B13 round 35 C932): list_real gives the name back for a test on disk, and list_shown
# prints rows, or list_esc one path, with a control character escaped in place (newline \n, tab \t, CR \r, any
# other ?, a C1 control, U+2028/U+2029 or a bidi or zero-width character ? too), the path prefix and its mark
# kept, so a name never starts a line
# of its own, a NEXT: line least of all. A name that itself holds RS reads as holding a newline. An escaped row
# opens with $ESCAPED_MARK and a space, so it equals no other row, a raw backslash-n or ? twin's included (a row
# with no control character prints byte for byte as before), and --source-local refuses it pasted, or a folder
# whose escaped form is another folder's in the same parent, either way round (B13 round 36 C1001, C1116, C1072,
# C1002). list_plain escapes the same way with no mark, for the comparison and for a path in an error. Since B13
# round 37 ruling 121 the plain member of such a pair opens with $TWIN_MARK (list_twins finds it over its whole
# parent), a kept escaped row with $ESCAPED_KEPT_MARK, and a plain row with neither prints byte for byte as before.
LIST_RS=$'\036'
list_real() { # ROW: sets LIST_REAL
	local nl=$'\n'
	LIST_REAL="${1//$LIST_RS/$nl}"
}
LIST_ESC_AWK='function blank(s, i,    c, t) { # the bytes of a blank str.isspace() names at I (a space too), else 0
	c = substr(s, i, 1)
	if (c == " ") return 1
	if (c == "\302") return (substr(s, i + 1, 1) == "\240") ? 2 : 0
	t = substr(s, i + 1, 2)
	if (c == "\341") return (t == "\232\200") ? 3 : 0
	if (c == "\342") return (t ~ /^\200[\200-\212\257]$/ || t == "\201\237") ? 3 : 0
	if (c == "\343") return (t == "\200\200") ? 3 : 0
	return 0
}
function esc(s,    o, i, c, j, k, e, x) {
	o = ""
	for (i = 1; i <= length(s); i++) {
		c = substr(s, i, 1)
		# B13 round 48 ruling 220 (C3419, C3527): a blank Python\047s strip trims (U+0020, U+00A0, U+1680,
		# U+2000-U+200A, U+202F, U+205F, U+3000) only at a path part\047s start or end, next to a slash or either end
		# of the text, where a trim or the eye can drop it, every blank of that run, a space as \040: so a folder
		# ending in one is never listed as the folder without it (C3333), and a blank inside a name is listed
		# plain, the folder step 2 adds by its path. B13 round 49 ruling 233 (C3602, C3637, C3608, C3609): the
		# blank rule blankrule names, set only by add_forms\047 alias awk and list_plain_spellings, so step 1\047s
		# list stays byte for byte: unset, today\047s edge rule; r47, round 47\047s (C3333: every non-ASCII blank
		# anywhere, an ASCII space never); none, rounds 40 to 46 (no blank). Under escq a lone U+0020 is never
		# escaped, so no "?" is made up for an ASCII space, as setup_report.folder_spellings makes none
		if (blank(s, i)) {
			j = i
			while ((k = blank(s, j)) > 0) j += k
			e = (i == 1 || substr(s, i - 1, 1) == "/" || j > length(s) || substr(s, j, 1) == "/")
			while (i < j) {
				k = blank(s, i)
				x = (blankrule == "") ? e : (blankrule == "r47" && k > 1)
				o = o ((x && !(escq && k == 1)) ? oct(s, i, k) : substr(s, i, k))
				i += k
			}
			i--
			continue
		}
		if (c == "\036") o = o "\\n"
		else if (c == "\t") o = o "\\t"
		else if (c == "\r") o = o "\\r"
		# every other escaped character is its UTF-8 bytes in octal, so DEL and U+200B are two rows, never
		# one "?" (B13 round 40 C1802); escq set gives the "?" form of rounds 36 to 39, an alias only
		else if (c ~ /[[:cntrl:]]/) o = o oct(s, i, 1)
		# a C1 control (U+0080-U+009F, NEL among them) and U+2028, U+2029: line breaks to Python\047s
		# splitlines, which the report reads install.out with, though not to LC_ALL=C (C932 review), anywhere
		else if (c == "\302" && substr(s, i + 1, 1) ~ /[\200-\237]/) { o = o oct(s, i, 2); i++ }
		# and the bidi and zero-width ones, which reorder or hide what a path reads as: U+200B-U+200F,
		# U+202A-U+202E, U+2060, U+2066-U+2069, U+FEFF and U+061C (U-B11), anywhere
		else if (c == "\342" && substr(s, i + 1, 2) ~ /^(\200[\213-\217\250-\256]|\201[\240\246-\251])$/) { o = o oct(s, i, 3); i += 2 }
		else if (c == "\357" && substr(s, i + 1, 2) == "\273\277") { o = o oct(s, i, 3); i += 2 }
		else if (c == "\330" && substr(s, i + 1, 1) == "\234") { o = o oct(s, i, 2); i++ }
		else o = o c
	}
	return o
}
function oct(s, i, n,    k, o) { # the N bytes of S from I, each \ooo; one "?" under escq (the old form)
	if (escq) return "?"
	if (!octn) { for (k = 1; k < 256; k++) octb[sprintf("%c", k)] = sprintf("\\%03o", k); octn = 1 }
	o = ""
	for (k = 0; k < n; k++) o = o octb[substr(s, i + k, 1)]
	return o
}
# what esc escapes anything in: a quick test for the bytes it can escape first, then esc itself (ruling 220)
function escd(s) { return s ~ /[[:cntrl:] \302\330\341\342\343\357]/ && esc(s) != s }
function kept(s) { return (synced != "" && index(s, synced) == 1) || (inside != "" && index(s, inside) == 1) }
# a row the config holds paused or retired, or one inside such a folder (B13 round 48 ruling 220, C3426, C3506):
# never offered, so an escaped one takes the kept escaped mark, which says no rename, and no row of it a twin mark
function held(s) {
	return (paused != "" && index(s, paused) == 1) || (retired != "" && index(s, retired) == 1) ||
		(inpaused != "" && index(s, inpaused) == 1) || (inretired != "" && index(s, inretired) == 1)
}
function bare(s) {
	if (synced != "" && index(s, synced) == 1) return substr(s, length(synced) + 1)
	if (inside != "" && index(s, inside) == 1) return substr(s, length(inside) + 1)
	if (contains != "" && index(s, contains) == 1) return substr(s, length(contains) + 1)
	if (paused != "" && index(s, paused) == 1) return substr(s, length(paused) + 1)
	if (retired != "" && index(s, retired) == 1) return substr(s, length(retired) + 1)
	if (inpaused != "" && index(s, inpaused) == 1) return substr(s, length(inpaused) + 1)
	if (inretired != "" && index(s, inretired) == 1) return substr(s, length(inretired) + 1)
	return s
}
function shown(s,    b) {
	b = bare(s)
	if (escd(b)) return ((keptmark != "" && (kept(s) || held(s))) ? keptmark : mark) substr(s, 1, length(s) - length(b)) esc(b)
	return (twinmark != "" && !kept(s) && !held(s) && (bare(s) in twin)) ? twinmark s : s
}
'
list_shown() { # rows on stdin [TWINS: a file of the rows list_twins found]
	LC_ALL=C awk -v mark="$ESCAPED_MARK " -v keptmark="$ESCAPED_KEPT_MARK " -v twinmark="$TWIN_MARK " \
		-v synced="$SYNCED_MARK " -v inside="$INSIDE_MARK " -v contains="$CONTAINS_MARK " -v tf="${1:-}" \
		-v paused="$PAUSED_MARK " -v retired="$RETIRED_MARK " -v inpaused="$INSIDE_PAUSED_MARK " \
		-v inretired="$INSIDE_RETIRED_MARK " \
		"$LIST_ESC_AWK"'BEGIN { if (tf != "") while ((getline l < tf) > 0) twin[l] = 1 } { print shown($0) }'
}
# The rows on stdin (marks allowed) whose bare path has no control character but holds a \ or a ?, and has a twin
# by escaped_twin's own dir test over its whole parent, the test step 2 runs, never over the listed rows alone: the
# plain rows list_shown marks $TWIN_MARK (B13 round 37 ruling 121, C1229, C1242). Only such a name lists its parent.
# Read under a denied or asking provider too, so a look-alike another provider listed is marked: a kept row, the
# only kind that can sit under a provider never listed, is skipped (list_shown never marks it), and each test runs
# under the time left before list_folders' $TWIN_DEADLINE when a provider was denied or is asking (unbounded when
# none was; $LIST_TIMEOUT outside list_folders), a test cut short marking nothing and none run once it is spent
# (B13 round 38 C1464, and the lane's review: a slow listing alone never leaves a look-alike unmarked). Step 2's refusal keeps its unbounded escaped_twin.
list_twins() {
	local p t end="${TWIN_DEADLINE-$((SECONDS + LIST_TIMEOUT))}"
	while IFS= read -r p; do
		if [ -z "$end" ]; then # no provider denied or asking: unbounded, as before C1464
			! escaped_twin "$p" dir </dev/null || printf '%s\n' "$p"
			continue
		fi
		t=$((end - SECONDS))
		[ "$t" -gt 0 ] || break
		! with_timeout "$t" escaped_twin "$p" dir </dev/null >/dev/null 2>&1 || printf '%s\n' "$p"
	done < <(LC_ALL=C awk -v synced="$SYNCED_MARK " -v inside="$INSIDE_MARK " -v contains="$CONTAINS_MARK " \
		-v paused="$PAUSED_MARK " -v retired="$RETIRED_MARK " -v inpaused="$INSIDE_PAUSED_MARK " \
		-v inretired="$INSIDE_RETIRED_MARK " \
		"$LIST_ESC_AWK"'{ s = bare($0); if (!kept($0) && !held($0) && !escd(s) && (index(s, "\\") || index(s, "?"))) print s }')
}
list_plain() { # rows on stdin, escaped as list_shown escapes them, with no mark
	LC_ALL=C awk -v mark="" "$LIST_ESC_AWK"'{ print shown($0) }'
}
# B13 round 49 ruling 233 (C3608): rows on stdin in every lossless spelling step 1's list has given them, with no
# mark: today's edge rule, round 47's (every non-ASCII blank escaped anywhere) and rounds 40 to 46's (no blank),
# each row's three lines in that order; never the lossy "?" form, under which a gone folder could read as one on
# disk. Encoded from the names on disk, so no listed name is decoded (C2060).
list_plain_spellings() {
	LC_ALL=C awk -v mark="" "$LIST_ESC_AWK"'{ print shown($0); blankrule = "r47"; print shown($0); blankrule = "none"; print shown($0); blankrule = "" }'
}
list_esc() { # PATH: as its row shows, a twin's mark included
	local t
	t="$(printf '%s\n' "$1" | list_twins)"
	printf '%s\n' "$1" | list_shown <(printf '%s\n' "$t")
}
list_esc_kept() { # PATH of a folder the config keeps: escaped as list_shown escapes it, with $ESCAPED_KEPT_MARK
	printf '%s\n' "$1" | LC_ALL=C awk -v mark="$ESCAPED_KEPT_MARK " "$LIST_ESC_AWK"'{ print shown($0) }'
}
# 0 when the last part of the path $1 holds a character list_shown escapes
name_escaped() {
	local p="$1"
	while [ "${#p}" -gt 1 ]; do # as escaped_twin cuts a trailing / or /. off (the lane's review)
		case "$p" in */) p="${p%/}" ;; */.) p="${p%/.}" ;; *) break ;; esac
	done
	LIST_NAME="${p##*/}" LC_ALL=C awk "$LIST_ESC_AWK"'BEGIN { exit !escd(ENVIRON["LIST_NAME"]) }'
}
# A folder step 1 cannot show apart from another (B13 round 36 C1001, C1072, C1002): true when another folder
# in the parent of the path $1 shows, once escaped as list_shown escapes it, as $1 itself does with $2 "dir" (a
# folder that is there), or as the text $1 reads with no $2 (a path that is not). Only a name holding a control
# character, a \ or a ? can have such a twin, so no other name lists its parent. With "dir", two folders whose
# names travel as one text (a newline and an RS) are twins too, each the other's, so both are refused (B13 round
# 37 ruling 121, C1300).
escaped_twin() {
	local p="$1" parent name nl=$'\n'
	# a trailing / or /. names the same folder, so it is cut off, never a way past the test (the lane's review)
	while [ "${#p}" -gt 1 ]; do
		case "$p" in */) p="${p%/}" ;; */.) p="${p%/.}" ;; *) break ;; esac
	done
	parent="${p%/*}" name="${p##*/}"
	[ -n "$parent" ] || parent=/
	[ -n "$name" ] && [ -d "$parent" ] || return 1
	LIST_NAME="$name" LC_ALL=C awk "$LIST_ESC_AWK"'BEGIN { s = ENVIRON["LIST_NAME"]
		exit !(escd(s) || index(s, "\\") || index(s, "?")) }' || return 1
	find "$parent" -mindepth 1 -maxdepth 1 -type d -print0 2>/dev/null | LC_ALL=C tr '\n\0' '\036\n' |
		LIST_SELF="${p//$nl/$LIST_RS}" LIST_DIR="${2:-}" LC_ALL=C awk -v mark="" "$LIST_ESC_AWK"'
		BEGIN { self = ENVIRON["LIST_SELF"]; t = (ENVIRON["LIST_DIR"] == "dir" ? shown(self) : self) }
		$0 == self { same++ }
		$0 != self && shown($0) == t { found = 1 }
		END { exit !(found || (ENVIRON["LIST_DIR"] == "dir" && same > 1)) }'
}
list_name() { # PATH: as list_plain shows it, for an error
	local nl=$'\n'
	printf '%s\n' "${1//$nl/$LIST_RS}" | list_plain
}
# --list-folders: the folders 1-2 levels inside each ~/Library/CloudStorage/<provider>, names only (find reads
# directory entries and their metadata; no file is opened, so nothing is downloaded). Sets NEXT_MSG; returns
# 0 listed, 3 none or a synced folder under CloudStorage whose app is signed out (B13 round 11 M4, round 12
# N41, N46, N61), 4 denied or still asking.
list_folders() {
	local cs="$HOME/Library/CloudStorage" tmp e label rc total providers=0 denied="" asking="" term max=200
	local deadline=$((SECONDS + LIST_TOTAL)) t py why lacks marks synced="" unlisted="" unread="" kept="" built
	local heldn=0 heldtail="" # the rows marked $PAUSED_MARK or $RETIRED_MARK, and their NEXT clause (C3332)
	local heldin="" # how many of them are inside a held folder (C3506), empty for none
	local TWIN_DEADLINE="" # list_twins' bound, set to deadline's only once a provider was denied or asked (C1464)
	local line missing=0 gone=0 gonepaths="" others=0 other="" libs=0 libpaths="" apps="" tokens="" tok="" stuck=0 more=""
	local unreadable="" unread_next="" # B13 round 49 C3684: the provider folders this account cannot read
	local addable
	local sn them ungone first one mirror pages vback=0 vother=0 vpaths="" vreal="" vplain="" vtail="" vlog="" cerr="" ctail="" clog="" stail="" crole="" clink="" cunread="" lwhat="" lfix="" lfact="" lown="" chbmode="" cshort="" cmis="" cmisread="" sfix="" cside="" codd="" fnoun="" stopsat="" chold="" ccut="" rcut="" rrc=0 rt0=0"" rtail="" cfg_abs=""
	step_start list-folders
	tmp="$(tmp_make -d)"
	: >"$tmp/list0"
	if [ -d "$cs" ] && ! ls "$cs" >/dev/null 2>"$tmp/err"; then
		if grep -q 'Operation not permitted' "$tmp/err"; then
			denied="OneDrive"
		elif grep -q 'Permission denied' "$tmp/err"; then
			unreadable="$(list_name "$cs")" # its mode or owner, never a sign-in (B13 round 49 C3684)
		fi
	fi
	for e in "$cs"/*; do
		[ -d "$e" ] || continue
		providers=$((providers + 1))
		label="$(provider_label "$(basename "$e")")"
		rc=0
		: >"$tmp/err"
		# at most $LIST_TIMEOUT s per provider and $LIST_TOTAL s for all: a provider left without time counts
		# as still asking (the likely reason the ones before it were slow)
		t=$((deadline - SECONDS))
		[ "$t" -le "$LIST_TIMEOUT" ] || t="$LIST_TIMEOUT"
		if [ "$t" -le 0 ]; then
			rc=143
		else
			with_timeout "$t" find "$e" -mindepth 1 -maxdepth 2 -name '.*' -prune -o -type d -print0 \
				>>"$tmp/list0" 2>"$tmp/err" || rc=$?
		fi
		if grep -q 'Operation not permitted' "$tmp/err"; then
			case ", $denied," in *", $label,"*) ;; *) denied="${denied:+$denied, }$label" ;; esac
		elif [ "$rc" -eq 143 ]; then
			case ", $asking," in *", $label,"*) ;; *) asking="${asking:+$asking, }$label" ;; esac
		else
			# B13 round 49 ruling 237 (C3684): the provider folder itself refused by its mode or owner, which
			# the empty branch read as a sign-in; a subfolder it cannot read lists as before
			if ! { [ -r "$e" ] && [ -x "$e" ]; } || [ "$(tail -1 "$tmp/err")" = "find: $e: Permission denied" ]; then
				unreadable="${unreadable:+$unreadable, }$(list_name "$e")"
			fi
			[ ! -s "$tmp/err" ] || warn "listing $e: $(tail -1 "$tmp/err")"
		fi
	done
	if [ -n "$unreadable" ]; then
		case "$unreadable" in
		*", "*) unread_next="$unreadable cannot be read by this account (Permission denied: their owner or permissions refuse them; not a sign-in and not a macOS privacy setting): giving this account read access to those folders (Finder > Get Info > Sharing & Permissions, or their owner and mode) is the person's, not the agent's" ;;
		*) unread_next="$unreadable cannot be read by this account (Permission denied: its owner or permissions refuse it; not a sign-in and not a macOS privacy setting): giving this account read access to that folder (Finder > Get Info > Sharing & Permissions, or its owner and mode) is the person's, not the agent's" ;;
		esac
	fi
	LC_ALL=C tr '\n\000' '\036\n' <"$tmp/list0" >"$tmp/list" # one folder a line, a newline in it as RS
	total="$(wc -l <"$tmp/list" | tr -d ' ')"
	case "$LIST_MAX" in '') ;; all) max="$total" ;; *) max="$LIST_MAX" ;; esac
	# a cut keeps every folder 1 level inside a provider (a top folder or a SharePoint library) before any 2 levels
	# inside, so the cut hides subfolders first and no library goes whole for a busy personal OneDrive sorted
	# ahead of it: under the default cap every one of them, past 200 too, only deeper rows cut; an explicit
	# --limit stays at most NUMBER, top folders first. The rows kept stay in sort order, and the cap the "(N
	# more)" line and its NEXT count from is the number shown (B13 round 47 C3336, ruling 216). awk reads it
	# all: no SIGPIPE for sort under pipefail
	sort "$tmp/list" | CS="$cs/" LC_ALL=C awk -v m="$max" -v alltops="$([ -n "$LIST_MAX" ] || echo 1)" '{
		row[NR] = $0
		r = substr($0, length(ENVIRON["CS"]) + 1)
		top[NR] = (substr($0, 1, length(ENVIRON["CS"])) == ENVIRON["CS"] && index(r, "/") > 0 && index(substr(r, index(r, "/") + 1), "/") == 0)
		tops += top[NR]
	}
	END {
		sub2 = m - tops
		for (k = 1; k <= NR; k++) if (top[k] ? (alltops || kept++ < m) : (sub2-- > 0)) print row[k]
	}' >"$tmp/shown"
	[ "$total" -le "$max" ] || max="$(wc -l <"$tmp/shown" | tr -d ' ')"
	# A Mac that already runs agentsync (field report 2026-10-07): the person chose its folders once, so the
	# list says which they are and nobody is asked again. Only with a config: without one the output is what
	# it always was. Also when a provider was denied or is still asking: the marks need only the config and
	# the lines that were listed, and the list still ends on that click (exit 4). And also when nothing was
	# listed: a Mac whose synced folders are all elsewhere is set up all the same.
	if [ -f "$CONFIG" ]; then
		py="$(tool_python)"
		# The warning names the cause in fixed words (B13 round 7 H14, H16, H27): an agentsync that is installed
		# and cannot run the reader is not a missing one. Of what the reader wrote, only the name of an import an
		# older agentsync lacks is used: an error line can quote the config.
		why="no agentsync is installed"
		marks="no-tool"
		if [ -n "$py" ]; then
			marks="failed"
			rc=0
			synced_folders "$py" "$tmp/shown" >"$tmp/marked" 2>"$tmp/rerr" || rc=$?
			lacks="$(LC_ALL=C sed -n "s/.*cannot import name '\([A-Za-z_][A-Za-z0-9_]*\)'.*/\1/p" "$tmp/rerr" | LC_ALL=C tail -1)"
			if [ "$rc" -eq 0 ]; then
				synced="$(sed -n 1p "$tmp/marked")"
				unlisted="$(sed -n 2p "$tmp/marked")"
			elif [ "$rc" -eq 124 ] || [ "$rc" -eq 143 ]; then
				why="the reader took over 10 s"
				marks="timeout"
			elif [ -n "$lacks" ]; then
				why="the installed agentsync is older than this installer: it has no $lacks"
				marks="older:$lacks"
			else
				# the class of the error, never its text
				lacks="$(LC_ALL=C tail -1 "$tmp/rerr" | LC_ALL=C sed -En 's/^([A-Za-z_]+[.])*([A-Za-z]+(Error|Exception)):.*$/\2/p')"
				marks="failed${lacks:+:$lacks}"
				# words that blame neither the config nor agentsync: a SyntaxError in agentsync's own module and a
				# config that is not UTF-8 (a UnicodeDecodeError, not a ConfigError) both end here (B13 round 10 L37)
				why="the installed agentsync failed while reading it${lacks:+ and raised $lacks}"
			fi
		fi
		case "$synced/$unlisted" in
		/* | */ | *[!0-9/]*)
			synced=""
			# logged as synced=unreadable, never in $synced, which stays a number; marks= says why in a fixed
			# word, with at most the name an older agentsync lacks or the class of its error (B13 round 7 H8, H16)
			unread=" synced=unreadable marks=$marks"
			warn "could not read which folders $CONFIG already syncs ($why), so none is marked below"
			;;
		esac
		# the held rows, read off their marks: never in $synced or line 1 (B13 round 47 C3332)
		# and the rows inside a held folder, counted with them, their clause only when one shows (C3506)
		[ -z "$synced" ] || heldn="$(LC_ALL=C awk -v p="$PAUSED_MARK " -v r="$RETIRED_MARK " \
			-v ip="$INSIDE_PAUSED_MARK " -v ir="$INSIDE_RETIRED_MARK " \
			'NR > 2 && (index($0, p) == 1 || index($0, r) == 1) { n++ } NR > 2 && (index($0, ip) == 1 || index($0, ir) == 1) { m++ } END { print n + m " " m + 0 }' "$tmp/marked")"
		heldin="${heldn#* }" heldn="${heldn%% *}"
		[ "$heldin" != 0 ] || heldin=""
		[ "$heldn" -eq 0 ] || heldtail="; a folder marked $PAUSED_MARK or $RETIRED_MARK above is in sources.toml but not synced, and --source-local leaves it so: setting a folder to live is the person's own edit of sources.toml, never the agent's${heldin:+$HELD_INSIDE_TAIL}"
		# A source still mirrored whose [[source]] block is gone (B13 round 16 T6, T30): step 2's status FAILs on
		# it, so the NEXT says which, never "none is needed". Read only once the folders were read and with no
		# provider denied or still asking (that exit 4 comes first); a reader that fails changes nothing.
		if [ -n "$synced" ] && [ -z "$denied$asking" ]; then
			tail -n +3 "$tmp/marked" | LC_ALL=C grep -v '^\[' >"$tmp/unmarked" || true
			# a reader stopped at its own limit (this Mac busy) is no all-clear: ccut drops "(none is needed)"
			# below; one that fails with an error still says nothing (U12; B13 round 40 C1867, C1876)
			rrc=0 rt0=$SECONDS
			vanished_folders "$py" "$tmp/unmarked" >"$tmp/vanished" 2>/dev/null || rrc=$?
			! at_limit "$rrc" "$rt0" 5 || ccut=1
			if [ "$rrc" -eq 0 ]; then
				vother="$(sed -n 1p "$tmp/vanished")"
				case "$vother" in
				'' | *[!0-9]*) vother=0 ;;
				*)
					while IFS= read -r line; do
						vback=$((vback + 1))
						vpaths="${vpaths:+$vpaths; }$(list_esc "$line")"
						list_real "$line"
						vreal="$LIST_REAL" # the one folder's real path, for its command (B13 round 36 C1001)
						# and as it shows with no mark, for the one clause that gives that command (C1251, C1276)
						vplain="$(list_name "$vreal")"
					done < <(sed -n '2,$p' "$tmp/vanished")
					;;
				esac
			fi
			# what step 2's config step stops on, in fixed words; a reader that fails says nothing (U12)
			# the misplaced file as this checkout's code judges it, the build step 2 installs, else the installed
			# build's (B13 round 28 I96)
			rrc=0 rt0=$SECONDS
			cmisread="$(misplaced_reader "$py" "$repo/src")" || rrc=$?
			! at_limit "$rrc" "$rt0" 10 || rcut=1
			if [ -z "$cmisread" ]; then
				rrc=0 rt0=$SECONDS
				cmisread="$(misplaced_reader "$py")" || rrc=$?
				! at_limit "$rrc" "$rt0" 10 || rcut=1
			fi
			# a checkout reader at its limit cuts the all-clear whatever the installed build answers: that verdict is the
			# older build's, not the one step 2 installs (B13 round 42 C2313)
			[ -z "$rcut" ] || ccut=1
			rcut="" rrc=0 rt0=$SECONDS
			config_errors "$py" "$cmisread" >"$tmp/cerr" 2>/dev/null || rrc=$?
			! at_limit "$rrc" "$rt0" 5 || ccut=1
			if [ "$rrc" -eq 0 ]; then
				cerr="$(LC_ALL=C grep -E '^(policy|governance|state|remote|state-table|state-access|state-owner|state-refused|state-side-access|state-side-owner|state-side-refused|state-side-notfile|state-dir-write|state-notfile|state-lost|state-notdir|state-file-access|state-file-owner|state-file-refused|state-file-notfile)$' "$tmp/cerr" | LC_ALL=C tr '\n' ',' || true)"
				cerr="${cerr%,}"
				crole="$(LC_ALL=C grep -E '^role-(lock|heartbeat|governance|holds|record|precord|queue|suppressed|audit)$' "$tmp/cerr" | LC_ALL=C head -n 1 || true)"
				clink="$(LC_ALL=C grep -xE 'lost-(link|dangling)' "$tmp/cerr" | LC_ALL=C head -n 1 || true)"
				cunread="$(LC_ALL=C grep -x 'lost-unread' "$tmp/cerr" | LC_ALL=C head -n 1 || true)"
				chbmode="$(LC_ALL=C grep -x 'lost-hbmode' "$tmp/cerr" | LC_ALL=C head -n 1 || true)"
				cshort="$(LC_ALL=C grep -x 'lost-short' "$tmp/cerr" | LC_ALL=C head -n 1 || true)"
				cside="$(LC_ALL=C grep -x 'side-status' "$tmp/cerr" | LC_ALL=C head -n 1 || true)"
				codd="$(LC_ALL=C grep -xE 'sideodd-(wal|shm)-(folder|fifo|socket|symlink|other)' "$tmp/cerr" | LC_ALL=C sed 's/^sideodd-//' | LC_ALL=C tr '\n' ' ' || true)"
				cmis="$(LC_ALL=C grep -xE 'misodd-(folder|fifo|socket|other|damaged|symlink-(loop|nothing|file|folder|fifo|socket)|dir-(file|fifo|socket|other|symlink-(loop|nothing|file|fifo|socket|other)))' "$tmp/cerr" | LC_ALL=C sed 's/^misodd-//' | LC_ALL=C head -n 1 || true)"
			fi
			# a hold the hold list lost, as this checkout's governance judges it, else the installed build's
			# (B13 round 29 ruling 27: C122, C197, C206)
			rrc=0 rt0=$SECONDS
			chold="$(lost_hold_reader "$py" "$repo/src")" || rrc=$?
			! at_limit "$rrc" "$rt0" 10 || rcut=1
			if [ -z "$chold" ]; then
				rrc=0 rt0=$SECONDS
				chold="$(lost_hold_reader "$py")" || rrc=$?
				! at_limit "$rrc" "$rt0" 10 || rcut=1
			fi
			# a checkout reader at its limit cuts the all-clear whatever the installed build answers: that verdict is the
			# older build's, not the one step 2 installs (B13 round 42 C2313)
			[ -z "$rcut" ] || ccut=1
		fi
	fi
	# Every synced folder is printed with its mark, so the reader can name each: the ones the list does not
	# reach (deeper than it goes, outside ~/Library/CloudStorage, past its cap) come first, then the list. A list
	# that shows no folder (signed out, an empty provider folder, the only provider denied) is not promised: the
	# line is the plain one (B13 round 11 M9). One folder is "1 folder", kept by a re-run as "it" (B13 round 14
	# Q39, Q44); the prefix up to the colon, which the prompt quotes and the report reads, is as before.
	sn="$synced folders" them=them
	[ "$synced" != 1 ] || { sn="1 folder" them=it; }
	# a held folder is marked when no folder is live too: then only that line is not said (C3332)
	if [ "${synced:-0}" -gt 0 ] || [ "$heldn" -gt 0 ]; then
		if [ "${synced:-0}" -eq 0 ]; then
			:
		elif [ "$unlisted" -eq 0 ] || [ ! -s "$tmp/shown" ]; then
			say "already synced on this Mac: $sn (marked $SYNCED_MARK below)"
		else
			# a synced folder gone from disk is never listed, so it is first too, but not "outside the list": it is
			# counted apart, with the same guard as the gone check below, which reads no provider folder while one
			# was denied or is still asking (B13 round 15 S10). Only a folder under $cs: the ones the gone check
			# decides, with a NEXT clause and gone=; one missing elsewhere stays outside the list (B13 round 16 T46)
			ungone=0
			if [ -z "$denied$asking" ]; then
				while IFS= read -r line; do
					line="${line#"$SYNCED_MARK "}"
					case "$line" in "$cs/"*) ;; *) continue ;; esac
					list_real "$line"
					[ -e "$LIST_REAL" ] || ungone=$((ungone + 1))
				done < <(sed -n "3,$((2 + unlisted))p" "$tmp/marked")
			fi
			if [ "$ungone" -eq 0 ]; then
				first="the $unlisted outside the list"
			elif [ "$ungone" -eq "$unlisted" ]; then
				first="the $unlisted not on disk"
			else
				first="the $((unlisted - ungone)) outside the list and the $ungone not on disk"
			fi
			say "already synced on this Mac: $sn (marked $SYNCED_MARK below: first $first, then the list)"
		fi
		# read while a provider was denied or is still asking too, bounded by the list's deadline (C1464)
		[ -z "$denied$asking" ] || TWIN_DEADLINE=$deadline
		tail -n +3 "$tmp/marked" | list_twins >"$tmp/twins"
		tail -n +3 "$tmp/marked" | list_shown "$tmp/twins"
		# A synced folder under CloudStorage that is not on disk, decided by its provider folder as doctor decides
		# it: that folder gone with no other folder of its app beside it, or there and listing nothing, means the
		# app is signed out (or not set up yet), so this list asks for the sign-in (B13 round 11 M4). A provider
		# folder that lists other folders is signed in: the folder was renamed, moved or deleted there, or is not
		# synced on this Mac, and a sign-in would never bring it back, so step 2's doctor names it (B13 round 12
		# N41, N61). The causes are the wait's and the fixes doctor's: put it back, sync it in its app, or fix the
		# path (B13 round 16 T72); only causes go in the parenthesis, which the prompt's step 1 reads.
		# Not read while a provider was denied or is still asking: its exit 4 comes first, and a read of the
		# provider folder that the list just timed out on could wait on the same prompt, past LIST_TOTAL.
		[ -n "$denied$asking" ] || while IFS= read -r line; do
			case "$line" in "$SYNCED_MARK $cs/"*) ;; *) continue ;; esac
			line="${line#"$SYNCED_MARK "}"
			list_real "$line"
			[ ! -e "$LIST_REAL" ] || continue
			line="$(list_esc_kept "$line")" # as the list shows it, for the NEXT: a synced folder (C1202, C1236)
			e="${LIST_REAL#"$cs/"}"
			e="${e%%/*}"
			rc=0
			signed_out "$cs" "$e" || rc=$?
			case "$rc" in
			0)
				missing=$((missing + 1))
				label="$(provider_label "$e")"
				case ", $apps," in *", $label,"*) ;; *) apps="${apps:+$apps, }$label" ;; esac
				# the log names the app by a fixed word, never the folder's own text (B13 round 13 O5): its label
				# in lower case with no space (googledrive). Not written out here: a lower-case word on a line of
				# this script that is not a comment is a report word, which report_word would keep in clear
				case "$label" in
				OneDrive | "Google Drive" | Dropbox | Box | Egnyte) tok="$(printf '%s' "${label// /}" | LC_ALL=C tr '[:upper:]' '[:lower:]')" ;;
				*) tok=other ;;
				esac
				case ",$tokens," in *",$tok,"*) ;; *) tokens="${tokens:+$tokens,}$tok" ;; esac
				;;
			2)
				others=$((others + 1))
				other="${other:+$other; }$line"
				;;
			3)
				libs=$((libs + 1))
				libpaths="${libpaths:+$libpaths; }$line"
				;;
			*)
				gone=$((gone + 1))
				gonepaths="${gonepaths:+$gonepaths; }$line"
				;;
			esac
		done <"$tmp/marked"
	else
		[ -z "$denied$asking" ] || TWIN_DEADLINE=$deadline
		list_twins <"$tmp/shown" >"$tmp/twins"
		list_shown "$tmp/twins" <"$tmp/shown"
	fi
	[ "$total" -le "$max" ] || say "($((total - max)) more)"
	if [ "$JSON_RUN" -eq 1 ]; then # the rows printed above, marks and all, for json_end
		if [ "${synced:-0}" -gt 0 ] || [ "$heldn" -gt 0 ]; then
			LIST_ROWS="$(tail -n +3 "$tmp/marked" | list_rows_json "$tmp/twins")"
		else
			LIST_ROWS="$(list_rows_json "$tmp/twins" <"$tmp/shown")"
		fi
	fi
	# B13 round 49 C3694: how many shown rows synced_folders left unmarked, the ones a --source-local can add
	# (1, as before, when it wrote none)
	addable=1
	[ ! -f "$tmp/unmarked" ] || addable="$(LC_ALL=C wc -l <"$tmp/unmarked" | tr -d ' ')"
	rm -rf "$tmp"
	# The words for those sources: a listed folder one --source-local adds back under the same id, else only
	# the block put back; never "on disk" or "not signed in", the words the prompt's other step 1 cases read.
	# Logged as a count, never an id (B13 round 16 T6, T30). The command names the folder as every NEXT does
	# (shown_arg: a $ or a backtick in a OneDrive name must not expand when pasted; B13 round 17 U88), from its
	# real path, never the shown text, which may be escaped (B13 round 36 C1001); the listing before it is the
	# list's own text.
	# A folder --source-local refuses, one step 1 cannot show apart from another, is added again only once it is
	# renamed, so its words name the rename, never a command that stops (B13 round 36 C1001 review)
	if [ "$vback" -eq 1 ] && escaped_twin "$vreal" dir; then
		vtail="; 1 folder in the list above is still mirrored but has no [[source]] block in $CONFIG: $vpaths. Step 2's status fails on it until it is added again, once it is renamed in its sync app and $SELF --list-folders is run again (step 1 cannot show its name apart from another folder there), or its [[source]] block is put back, as it was or retired"
	elif [ "$vback" -eq 1 ]; then
		vtail="; 1 folder in the list above is still mirrored but has no [[source]] block in $CONFIG: $vplain. Step 2's status fails on it until it is added again (one --source-local $(shown_arg "$vreal")) or its [[source]] block is put back, as it was or retired"
	elif [ "$vback" -gt 1 ]; then
		vtail="; $vback folders in the list above are still mirrored but have no [[source]] block in $CONFIG: $vpaths. Step 2's status fails on each until it is added again (one --source-local for each) or its [[source]] block is put back, as it was or retired"
	fi
	if [ "$vother" -eq 1 ]; then
		vtail="$vtail; 1 source that no folder in the list above adds back is still mirrored but has no [[source]] block in $CONFIG. Step 2's status fails on it until its [[source]] block is put back, as it was or retired"
	elif [ "$vother" -gt 1 ]; then
		vtail="$vtail; $vother sources that no folder in the list above adds back are still mirrored but have no [[source]] block in $CONFIG. Step 2's status fails on each until its [[source]] block is put back, as it was or retired"
	fi
	[ $((vback + vother)) -eq 0 ] || vlog=" vanished=$((vback + vother))"
	# A config step 2's config step will stop on (U12): what it is, in fixed words, and whose. An installed
	# agentsync older than this checkout's is not the one step 2 runs (it reinstalls first), so then only if this
	# checkout's rejects it too, as the marks=failed clause below words it.
	if [ -n "$cerr" ]; then
		case ",$cerr," in *",policy,"*) ctail="an invalid [policy] in policy.toml" ;; esac
		case ",$cerr," in *",governance,"*) ctail="${ctail:+$ctail and }an invalid [governance] value in $CONFIG" ;; esac
		# "state-table" is a damaged table or index root page an installed build's probe did not read: this
		# checkout's reads each one (round 19 W41, round 20 X50), so step 2, which reinstalls it, stops at its
		# config step as for "state". The words "at its status or its first sync" were false for an index: a
		# status and a sync with nothing new read none, and step 2 passed (round 20 X1, X25, X71, X72).
		case ",$cerr," in *",state,"* | *",state-table,"*) ctail="${ctail:+$ctail and }agentsync's state file, which cannot be read" ;; esac
		case ",$cerr," in *",remote,"*) ctail="${ctail:+$ctail and }a git remote on the docs repo that [governance] does not allow" ;; esac
		# A state folder or manifest this account cannot open is no damage, and its stop is the config step's
		# whatever build step 2 installs (it cannot open the file either), so these clauses have no reinstall
		# hedge. Another account's file or folder needs a sudo chown, the person's; this account's own needs the
		# chmods, each of which the agent runs once when step 2's NEXT names it (round 20 X9, X26, X29; round 21
		# Y24; round 23 A37), and one no chmod fixes (an ACL, a folder above it this account cannot search, a
		# volume mounted read-only: round 22 Z79) is the person's too. The noun covers the folder (round 21 Y14).
		# A -wal or -shm this account can read but not write is no config step's stop: init passes, and an
		# empty one leaves no stop once the manifest is opened, while one that holds frames or a -shm in use
		# fails status and the sync, so its clause names status and keeps that condition (round 21 Y57). It said
		# "may fail" where the prompt relays what "step 2 stops on": it says "stops at its status step ... while
		# it holds unwritten changes or is in use", as the config step's tails say "stops" (round 22 Z36). One
		# this account cannot read stops init as the manifest does, so it takes the config step's words (round 23
		# A78). The lock, the heartbeat and governance/ with its files stop step 2 at its status step, by the
		# same owners: "state-file-*", whose cases come first, since a later case wins (A17, A83). A step 2 stop
		# can take more than one chmod (a shut folder and the file in it, a -wal and a -shm), so the words are
		# plural, once each (A37). One no chmod of it fixes says so, not "though its mode allows it": a read-only
		# volume refuses whatever the mode (A75). It says "no change of its mode", naming whose: "a chmod of it"
		# read as false under an error whose fix is "chmod -N" (an ACL) or a chmod of a folder above it, which is
		# the person's too (round 24 B5, B15). A status-step file "cannot be used as its step needs", not "cannot
		# be opened": a 0400 lock or a 0500 governance/ opens, but cannot be written (the lane's review of B10).
		# A folder, a socket or a link at either side, and a fifo at the -shm, stop init (sqlite's IOERR or
		# CANTOPEN, and since lane B's E65 init's own not-a-file guard, a folder at the -shm this account can
		# read included), while a fifo at the -wal it can open stops nothing, as SQLite removes it on close
		# (measured, round 26 E15, E55); add-source opens past that readable -shm folder alone (measured), so
		# its tail names the status step on the --source-local path (B13 round 27 ruling 16: P15, P56, P114).
		# Something that is not a folder where the state folder or a
		# folder above it belongs is no mode, owner or ACL: moving it aside is the person's, and its case comes
		# last (round 23 ruling 4: A2, A6, A21, A32, A80). A folder where the manifest belongs goes aside with
		# heartbeat.json, as doctor.MANIFEST_FIX says: moved alone, the next run stops on a lost manifest (round
		# 24 ruling 8: B7, B21, B86). That lost manifest, "state-lost", stops the config step of the build step 2
		# installs (round 23 A29), and keeping or starting over is the person's (ruling 7: B3, B24, B33, B83).
		# The file the probe stopped on, in fixed words: "a file or folder agentsync's status checks" could not
		# be named when the prompt asks the agent to say what the tail names (round 24 B13). The probe stops at
		# the first, so the status line's clause covers the others. A governance file in doctor's words, as
		# misplaced_words names it (B13 round 28 ruling 22).
		case "$crole" in
		role-lock) fnoun="agentsync's lock file" ;;
		role-heartbeat) fnoun="agentsync's heartbeat file" ;;
		role-governance) fnoun="agentsync's governance folder" ;;
		role-holds) fnoun="agentsync's hold list" ;;
		role-record) fnoun="agentsync's hold record" ;;
		role-precord) fnoun="agentsync's purge record" ;;
		role-queue) fnoun="agentsync's purge queue" ;;
		role-suppressed) fnoun="agentsync's suppression list" ;;
		role-audit) fnoun="agentsync's audit trail" ;;
		*) fnoun="a file or folder agentsync's status checks in its state folder (the lock, the heartbeat, or the governance folder or a file in it)" ;;
		esac
		stail=""
		case ",$cerr," in *",state-file-owner,"*) stail="; step 2 stops at its status step on $fnoun, which another account owns, so this one cannot use it as its step needs (not damage): fixing that is the person's (a sudo chown; the agent runs no sudo), and ~/.local/bin/agentsync status prints it, and any other of the files it checks there that this account cannot open, on its lock, heartbeat or governance lines" ;; esac
		case ",$cerr," in *",state-file-access,"*) stail="; step 2 stops at its status step on $fnoun, which this account cannot use as its step needs (a mode, not damage): the chmods that fix it are the agent's to run, once each, as step 2's NEXT names them, and ~/.local/bin/agentsync status prints it, and any other of the files it checks there that this account cannot open, on its lock, heartbeat or governance lines" ;; esac
		case ",$cerr," in *",state-file-refused,"*) stail="; step 2 stops at its status step on $fnoun, which this account is refused, and no change of its mode fixes that (an ACL, a folder above it this account cannot search, or a volume mounted read-only, whatever its mode; not damage): fixing that is the person's, and ~/.local/bin/agentsync status prints it, and any other of the files it checks there that this account cannot open, on its lock, heartbeat or governance lines" ;; esac
		case ",$cerr," in *",state-owner,"*) stail="; step 2 stops at its config step on agentsync's state folder or a file in it, which another account owns, so this one cannot open it (not damage): fixing that is the person's (a sudo chown; the agent runs no sudo), and ~/.local/bin/agentsync status prints it on its state_dir lines" ;; esac
		case ",$cerr," in *",state-access,"*) stail="; step 2 stops at its config step on agentsync's state folder or a file in it, which this account cannot open (a mode, not damage): the chmods that fix it are the agent's to run, once each, as step 2's NEXT names them, and ~/.local/bin/agentsync status prints it on its state_dir lines" ;; esac
		case ",$cerr," in *",state-refused,"*) stail="; step 2 stops at its config step on agentsync's state folder or a file in it, which this account is refused, and no change of that folder's or file's mode fixes that (an ACL, a folder above it this account cannot search, or a volume mounted read-only, whatever its mode; not damage): fixing that is the person's, and ~/.local/bin/agentsync status prints it on its state_dir lines" ;; esac
		case ",$cerr," in *",state-side-owner,"*) stail="; step 2 stops at its status step on the -wal or -shm of agentsync's state file while it holds unwritten changes or is in use (an empty one may not stop it), which another account owns (not damage): fixing that is the person's (a sudo chown; the agent runs no sudo), and ~/.local/bin/agentsync status prints it on its state_dir.files line" ;; esac
		case ",$cerr," in *",state-side-access,"*) stail="; step 2 stops at its status step on the -wal or -shm of agentsync's state file while it holds unwritten changes or is in use (an empty one may not stop it), which this account cannot write (a mode, not damage): the chmods that fix it are the agent's to run, once each, when step 2 stops on them, and ~/.local/bin/agentsync status prints it on its state_dir.files line" ;; esac
		case ",$cerr," in *",state-side-refused,"*) stail="; step 2 stops at its status step on the -wal or -shm of agentsync's state file while it holds unwritten changes or is in use (an empty one may not stop it), which this account is refused, and no change of its mode fixes that (an ACL, or a volume mounted read-only, whatever its mode; not damage): fixing that is the person's, and ~/.local/bin/agentsync status prints it on its state_dir.files line" ;; esac
		case ",$cerr," in *",state-dir-write,"*) stail="; step 2 stops at its status step on agentsync's state folder, which this account can open but not write (a mode, not damage): the chmod 700 that fixes it is the agent's to run, once, as step 2's NEXT names it, and ~/.local/bin/agentsync status prints it on its state_dir line" ;; esac
		# which side and what is there, as the error line names it (B13 round 27 P119); a folder at the -shm this
		# account can read stops init since lane B's E65, and only add-source opens past it, measured both ways
		# (ruling 16: P15, P56, P114; round 26 E15 measured the status step before E65)
		side_words "$codd"
		stopsat="at its config step"
		[ "$cside" != side-status ] || stopsat="$STOPS_BOTH"
		# both, when both are not files: each named, as step 2's NEXT names them (B13 round 28 I30: "move it
		# aside" left the second for a second stop)
		sfix="fixing that is the person's (keeping a copy, they move it aside$SHUT_OPEN), and ~/.local/bin/agentsync status prints it on its state_dir.files line"
		[ "$SIDE_N" -le 1 ] || sfix="fixing them is the person's (keeping a copy, they move each aside$SHUT_OPEN), and ~/.local/bin/agentsync status prints each on its state_dir.files lines"
		case ",$cerr," in *",state-side-notfile,"*) stail="; step 2 stops $stopsat on $SIDE_NOUN, which $SIDE_IS (not damage): $sfix" ;; esac
		# a lock, heartbeat or governance file that is not a file, by the installed doctor.state_not_a_file: init
		# stops on it, add-source opens past it (measured both ways; B13 round 27 ruling 16: P113, P125, P142)
		misplaced_words "${crole#role-}" "$cmis" || MISPLACED_NOUN="$fnoun" MISPLACED_CHECK="lock, heartbeat or governance"
		case ",$cerr," in *",state-file-notfile,"*) stail="; step 2 stops $STOPS_BOTH on $MISPLACED_NOUN, which $MISPLACED_IS ($MISPLACED_WHY): fixing that is the person's ($MISPLACED_FIX), and ~/.local/bin/agentsync status prints it on its $MISPLACED_CHECK line" ;; esac
		case ",$cerr," in *",state-notfile,"*) stail="; step 2 stops at its config step on agentsync's state file, manifest.sqlite, which is a folder or something else that is not a file (not damage of its contents): fixing that is the person's (keeping a copy, they put the file back, or move the folder aside and heartbeat.json with it, so the next sync starts a new manifest$SHUT_OPEN), and ~/.local/bin/agentsync status prints it on its state_dir.manifest line" ;; esac
		# a lost manifest that is a symlink into a folder that is gone or refuses a write: the link goes first, as
		# status's fix says (round 25 D79: D-L1c; lane B's D71), or moving heartbeat.json aside leads to a second stop
		# a lost manifest that is a symlink to nothing in a folder a sync can write: named as the link ls lists,
		# whose moves both work through it (round 26 E19; doctor names it so). The link is named first, as step
		# 2's NEXT and the error line above it name it, so no clause reads as heartbeat.json's (B13 round 28 I4,
		# I17, I33: "records earlier passes and is a symlink" made heartbeat.json the link)
		# heartbeat.json beside it there but unreadable: still lost, as lane B words it (round 27 P111, ruling 17),
		# beside the link kind too, never "records earlier passes" (B13 round 28 ruling 21: I56), and with no
		# "(not damage, not a mode)": damaged JSON or a mode is one of its causes (I5, I33)
		lwhat="" lfix="they restore the file from a copy they trust, or move heartbeat.json aside, keeping a copy, so the next sync starts a new manifest"
		case "$clink" in
		lost-dangling) lwhat="a symlink to a file that does not exist; the manifest is " ;;
		lost-link) lwhat="a symlink into a folder that does not exist or refuses a write; the manifest is " lfix="they remove the link first; then $lfix" ;;
		esac
		# the link's fact, then the manifest's in doctor's own shape and words (manifest.LOST_MANIFEST): the
		# sync's error line, doctor and the report said it three ways in two orders (B13 round 29 C154)
		lfact="missing though heartbeat.json beside it records earlier passes (not damage, not a mode)"
		[ -z "$lwhat" ] || lfact="missing, but heartbeat.json records earlier passes (not damage, not a mode)"
		[ -z "$cunread" ] || lfact="missing, and heartbeat.json beside it cannot be read, so earlier passes cannot be ruled out"
		# there, but empty or too short to be a manifest: lane B's words and the damaged manifest's fix, moved
		# aside with heartbeat.json, as doctor.lost_fix gives it (B13 round 28 I92)
		if [ -n "$cshort" ]; then
			lfix="keeping a copy, they restore it from a copy they trust, or move it aside and heartbeat.json with it, so the next sync starts a new manifest"
			lfact="empty or too short to be a manifest, though heartbeat.json beside it records earlier passes"
			[ -z "$cunread" ] || lfact="empty or too short to be a manifest, and heartbeat.json beside it cannot be read, so earlier passes cannot be ruled out"
		fi
		# heartbeat.json is this account's own, at a mode that refuses it: its chmod 600 is the agent's, first, as
		# status's NEXT leads with it, and only the stop that may follow is the person's (B13 round 28 ruling 21,
		# lane B's I42: the person was asked to choose over a record no one had read)
		! round28_pending || lfix="$ROUND28_FIRST${lfix/they remove the link first; /they remove the link; }" # a round 28 hold record goes with heartbeat.json (C351); its lead says "first" once (B13 round 31 ruling 60: C543, lane B's words)
		lown="fixing that is the person's ($lfix)"
		[ -z "$chbmode" ] || lown="heartbeat.json's mode refuses this account (a mode, not damage), so the chmod 600 that fixes it is the agent's to run first, once, as step 2's NEXT names it; if the manifest is still lost then, fixing that is the person's ($lfix)"
		case ",$cerr," in *",state-lost,"*) stail="; step 2 stops at its config step on agentsync's state file, manifest.sqlite, which is $lwhat$lfact: $lown, and ~/.local/bin/agentsync status prints it on its state_dir.manifest line" ;; esac
		case ",$cerr," in *",state-notdir,"*) stail="; step 2 stops at its config step on agentsync's state folder, which is not a folder (a file or something else is where it or a folder above it belongs; not damage, not a mode): fixing that is the person's (they move it aside, keeping a copy), and ~/.local/bin/agentsync status prints it on its state_dir line" ;; esac
		git_ro_resolve
		if [ -z "$ctail" ]; then
			:
		elif checkout_is_installed >/dev/null; then
			ctail="; step 2 stops at its config step on $ctail: fixing that is the person's, and ~/.local/bin/agentsync status prints the error"
		else
			ctail="; step 2 reinstalls agentsync first, and if this checkout's agentsync rejects it too, step 2 stops at its config step on $ctail: fixing that is the person's, and ~/.local/bin/agentsync status prints the error"
		fi
		ctail="$ctail$stail"
		clog=" config_err=$cerr"
		# A purge queue or suppression list that also lost a purge the audit trail records stops step 2 again, at
		# its status step, once that is fixed: named after it, with its words and its own word in the log, so the
		# person meets no second stop unwarned; never when the file that stops first is that list itself. A purge
		# run by hand stops on a damaged purge record, so that fix comes after the first (B13 round 32 C607;
		# rehearsal probe LOSTQPR). An older build prints neither word: the tail is as before. One case per list,
		# the suppression list first, as status's NEXT leads: status FAILs both in the one stop (ruling 86: C776).
		lost_list_tail "$chold" "$crole" "once that is fixed, step 2 stops again at its status step on" ", once the first is fixed, "
		ctail="$ctail$LIST_TAIL"
		clog="$clog$LIST_LOG"
		# a hold the hold list lost fails the same status step (ruling 86: every stop that follows is named), never
		# when the file that stops first is the hold list, its record or the folder that holds them
		case ",$chold,:$crole" in
		*:role-holds | *:role-record | *:role-governance) ;;
		*,lost-hold,*)
			local hlead="once that is fixed, step 2 stops again at its status step on"
			[ -z "$LIST_TAIL" ] || hlead="the same stop names"
			ctail="$ctail; $hlead agentsync's hold list, which no longer lists a hold its records keep as set and not released (not damage, not a mode): fixing that is the person's (they put the hold list back from the copy kept, or the records owner sets the hold again or releases it), and ~/.local/bin/agentsync status prints it on its governance.hold line"
			clog="$clog,state-hold-lost"
			;;
		esac
		# with governance/ gone, the folder's words, once (B13 round 32 ruling 63); never when governance/ that is
		# not a folder is the file that stops first
		if [ "$crole" != role-governance ] && folder_gone_words "$chold"; then
			ctail="$ctail; once that is fixed, step 2 stops again at its status step on agentsync's governance folder, which is missing (the folder where agentsync keeps any hold list, its audit trail, the purge queue and any suppression list), $GONE_WHAT (not damage, not a mode): fixing that is the person's ($GONE_FIX), and ~/.local/bin/agentsync status prints it on its $GONE_CHECK $GONE_LINE"
			clog="$clog$GONE_LOG"
		fi
	elif [ -n "$chold" ] && [ "$chold" != none ]; then
		# A suppression list or purge queue that lost a purge the audit trail records fails step 2's status
		# first, on its governance.suppressed or governance.purge_queue line (the suppression list's first when
		# both lost one: governance_lost, which status's NEXT leads with, reads it before the queue, and each list
		# has its own case, the one stop naming both; B13 round 30 ruling 40, C311; round 31 C532's order; round
		# 33 ruling 86: C776); then a hold the hold list lost (holds.json moved aside
		# or rewritten as no holds, or a hold only a record names) on its governance.hold line (B13 round 29
		# ruling 27: C122, C197, C206). Each fix is the person's, and step 1 said "(none is needed)" over that
		# stop. Only when nothing else is predicted: a config-step stop comes first, and a list that cannot be
		# read is the misplaced or access tail's. Fixed words: no scope, owner, reason, selector or time.
		ctail="" clog=""
		lost_list_tail "$chold" "" "step 2 stops at its status step on" ""
		ctail="$LIST_TAIL" clog="$LIST_LOG"
		# governance/ itself gone, the audit trail with it, under a hold its records keep: the folder is put back
		# whole, as status's governance.hold FAIL says from the build's lost_hold_words, never the hold list
		# alone (B13 round 31 ruling 60: C507; round 30 C313). Its own word; `lost-hold` matches only itself
		case ",$chold," in
		*,lost-hold-govgone,* | *,lost-queue-govgone,* | *,lost-suppressed-govgone,*)
			# ruling 63: governance/ gone, whatever its records keep, named once in the folder's words
			folder_gone_words "$chold"
			ctail="$ctail; step 2 stops at its status step on agentsync's governance folder, which is missing (the folder where agentsync keeps any hold list, its audit trail, the purge queue and any suppression list), $GONE_WHAT (not damage, not a mode): fixing that is the person's ($GONE_FIX), and ~/.local/bin/agentsync status prints it on its $GONE_CHECK $GONE_LINE"
			clog="$clog$GONE_LOG"
			;;
		*,lost-hold,*)
			# the one status stop that names a lost list names the hold too, as the config-step form does (B13 round
			# 34 C837: "step 2 stops at its status step" said twice for one stop); alone, its own lead
			local hlead="step 2 stops at its status step on"
			[ -z "$LIST_TAIL" ] || hlead="the same stop names"
			ctail="$ctail; $hlead agentsync's hold list, which no longer lists a hold its records keep as set and not released (not damage, not a mode): fixing that is the person's (they put the hold list back from the copy kept, or the records owner sets the hold again or releases it), and ~/.local/bin/agentsync status prints it on its governance.hold line"
			clog="$clog,state-hold-lost"
			;;
		esac
		[ -z "$clog" ] || clog=" config_err=${clog#,}"
	fi
	# A reader stopped at its own limit saw nothing, so step 1 cannot say step 2 needs nothing: one clause in
	# place of "(none is needed)", status named for the stop it may have missed, and its own word in the log
	# (B13 round 40 C1867, C1876)
	if [ -n "$ccut" ]; then
		ctail="$ctail; step 1's check of agentsync's config and state did not finish within its time limit (this Mac was busy), so step 2 may still stop on it: ~/.local/bin/agentsync status names any such stop"
		clog="${clog:- config_err=}${clog:+,}timeout"
	fi
	term="$(terminal_app)"
	term="this terminal app${term:+ ($term)}"
	# A config whose folders could not be read is still there: the NEXTs that ask for a folder or a sign-in
	# say so as information, never a count, since none was read (B13 round 8 J17)
	kept=""
	case "$unread" in
	"") ;;
	*" marks=failed"*)
		# A config the installed agentsync failed on: step 2 reinstalls agentsync, which may read it (an older one
		# that rejects a newer key) or may stop at its config step, where neither "keeps" nor "only adds" holds
		# (B13 round 10 L11). status prints the error itself. The clause opens as the others do, the words the
		# prompt's step 1 exception reads. When the installed build is already this checkout's, step 2 does
		# not reinstall it, so the config itself is at fault (B13 round 11 M37).
		lacks="${unread##* marks=failed}"
		lacks="${lacks#:}"
		kept="; this Mac has a config ($CONFIG) whose folders could not be read: the installed agentsync failed while reading it${lacks:+ (it raised $lacks)}, and ~/.local/bin/agentsync status prints why."
		git_ro_resolve
		if built="$(checkout_is_installed)"; then
			stuck=1
			kept="$kept The installed agentsync is already this checkout's build (commit $built), so step 2 (run from this checkout) does not reinstall it: step 2 stops at its config step, and nothing is kept or added until the person fixes the config"
		else
			kept="$kept Step 2 reinstalls agentsync first, and if that version cannot load it either, step 2 stops at its config step and nothing is kept or added until the config is fixed"
		fi
		;;
	*)
		kept="; this Mac has a config ($CONFIG) whose folders could not be read: if it was set up before, $SELF with no --source-local keeps whatever that config syncs, and each --source-local only adds"
		case "$unread" in *" marks=timeout") kept="$kept; or re-run $SELF --list-folders to mark them" ;; esac
		;;
	esac
	# AGENTSYNC_CONFIG still not absolute after the ~ expansion: step 2 refuses it at once (config_env_next), so
	# every NEXT below says so in C2728's words, the path as shown_arg shows it (B13 round 45 ruling 193, C2816)
	rtail=""
	case "$CONFIG_GIVEN" in
	/*) ;;
	\~*) rtail="; step 2 stops at once on AGENTSYNC_CONFIG in the environment this agent was started from, which names another account's home: setting it to an absolute path, or unsetting it, where the person starts their shell, is the person's to do before step 2" ;;
	*)
		cfg_abs="$CONFIG_GIVEN"
		while [ "${cfg_abs#./}" != "$cfg_abs" ]; do cfg_abs="${cfg_abs#./}"; done
		rtail="; step 2 stops at once on AGENTSYNC_CONFIG in the environment this agent was started from, which is a relative path: setting it to $(shown_arg "$PWD/$cfg_abs"), or unsetting it, where the person starts their shell, is the person's to do before step 2"
		;;
	esac
	rc=0
	if [ -n "$denied" ]; then
		rc=4
		NEXT_MSG="$term was denied access to files managed by $denied: allow it in System Settings > Privacy & Security > Files and Folders (turn on $denied under $term; a click, not a command), then re-run: $RERUN$heldtail"
		step_end failed "$rc" "denied${synced:+ synced=$synced}$unread"
	elif [ -n "$asking" ]; then
		rc=4
		NEXT_MSG="macOS is asking whether $term may access files managed by $asking: click Allow (or turn it on in System Settings > Privacy & Security > Files and Folders), then re-run: $RERUN$heldtail"
		step_end failed "$rc" "tcc-pending${synced:+ synced=$synced}$unread"
	elif [ "$missing" -gt 0 ]; then
		# Not "a re-run keeps them": step 2 would stop on each missing folder's [FAIL] lines. A Mac whose synced
		# folders are all there (one syncing only ~/Documents/notes too) keeps exit 0 below (B13 round 11 M4).
		# The app is the one each missing folder's provider folder names, not always OneDrive (B13 round 12 N41).
		rc=3
		# several apps joined as the report joins them, "A, B and C" (B13 round 15 S40); the plural is read off
		# the comma list first, since "A and B" holds no comma
		case "$apps" in *", "*) more="are not signed in on this Mac, so this Mac is" apps="${apps%, *} and ${apps##*, }" ;; *) more="is not signed in on this Mac, so it is" ;; esac
		NEXT_MSG="$apps $more missing $missing of the folders this Mac already syncs: sign in to $apps (or let it finish setting up), then re-run: $RERUN; the folders marked $SYNCED_MARK are kept$heldtail"
		# which apps, and how many folders are missing, beside how many this Mac syncs: the readers named
		# OneDrive and counted every synced folder as missing (B13 round 13 O5)
		step_end failed "$rc" "not-signed-in apps=$tokens missing=$missing synced=$synced"
	elif [ "${synced:-0}" -gt 0 ]; then # nothing to choose: a run with no folder keeps them (step 4)
		# Before the two exits 3: with nothing listed this Mac is still set up, and the same run keeps it.
		if [ "$providers" -eq 0 ]; then
			NEXT_MSG="this Mac already syncs $sn, and a re-run keeps $them: run $SELF (no folder to add is listed: OneDrive is not signed in on this Mac)"
			[ -z "$unread_next" ] || NEXT_MSG="this Mac already syncs $sn, and a re-run keeps $them: run $SELF (no folder to add is listed: $unread_next)"
		elif [ "$total" -eq 0 ] && [ -n "$unread_next" ]; then
			NEXT_MSG="this Mac already syncs $sn, and a re-run keeps $them: run $SELF (no folder to add is listed: $unread_next)"
		elif [ "$total" -eq 0 ]; then
			NEXT_MSG="this Mac already syncs $sn, and a re-run keeps $them: run $SELF (no folder to add is listed: no folders are synced yet in $cs)"
		elif [ "${addable:-1}" -eq 0 ] && [ "$total" -le "$max" ]; then
			# an uncut list whose every row is marked: nothing to add, in the bracket's own words (B13 round 49 C3694)
			NEXT_MSG="this Mac already syncs $sn, and a re-run keeps $them: run $SELF (no folder to add is listed: every folder in the list above is marked)"
		else
			NEXT_MSG="this Mac already syncs $sn, and a re-run keeps $them: run $SELF, with one --source-local '<folder>' for each unmarked folder to add from the list above"
			# none is needed, unless a source still mirrored has no block (T6, T30) or step 2 will stop on the
			# config (U12)
			[ -n "$vtail$ctail$rtail" ] || NEXT_MSG="$NEXT_MSG (none is needed)"
		fi
		# A folder gone while its app is signed in: no sign-in (a re-run of this list would stop the same way),
		# and step 2 still runs, so its doctor names the folder and its fix and the report is written. The clause
		# says so, so the keep is not read as a sync (B13 round 12 N41, N61). Only step 2's first sync waits: a sync
		# still mirrors every other source, and deletes nothing of the gone one (B13 round 13 O6).
		# With one synced folder the one gone is the folder itself: "it", and no other folder for a sync to
		# mirror (B13 round 15 S36); the words the prompt keys on, "is (no longer|not) on disk", stay
		one="1 of them" mirror="; a sync still mirrors the folders that are there" pages=", and that folder's pages"
		[ "$synced" != 1 ] || { one=it mirror="" pages="; its pages"; }
		if [ "$gone" -eq 1 ]; then
			NEXT_MSG="$NEXT_MSG; $one is no longer on disk although its app is signed in (renamed, moved or deleted there, or not synced on this Mac): $gonepaths. Step 2's status fails on it and names the fix, so step 2 runs no first sync until the folder is back under that name, synced to this Mac again in its app, or its [[source]] path in $CONFIG is fixed$mirror$pages are kept"
		elif [ "$gone" -gt 1 ]; then
			NEXT_MSG="$NEXT_MSG; $gone of them are no longer on disk although their app is signed in (renamed, moved or deleted there, or not synced on this Mac): $gonepaths. Step 2's status fails on each and names the fix, so step 2 runs no first sync until each folder is back under its name, synced to this Mac again in its app, or its [[source]] path in $CONFIG is fixed; a sync still mirrors the folders that are there, and those folders' pages are kept"
		fi
		# its provider folder gone while another folder of the app is there: not "signed in", as doctor's fix
		# names the sign-in with the account it belongs to, or the path
		if [ "$others" -eq 1 ]; then
			NEXT_MSG="$NEXT_MSG; $one is not on disk because its provider folder is missing while another folder of that app is there: $other. Step 2's status fails on it and names the fix (sign in to that app with the account it belongs to, or fix its [[source]] path in $CONFIG), so step 2 runs no first sync until then$mirror"
		elif [ "$others" -gt 1 ]; then
			NEXT_MSG="$NEXT_MSG; $others of them are not on disk because their provider folders are missing while another folder of each app is there: $other. Step 2's status fails on each and names the fix (sign in to that app with the account each belongs to, or fix its [[source]] path in $CONFIG), so step 2 runs no first sync until then; a sync still mirrors the folders that are there"
		fi
		# a SharePoint library not synced beside its organization's OneDrive folder: doctor names the library's
		# Sync, never a sign-in (B13 round 13 O41, O48, O57; O52 for an empty library folder)
		if [ "$libs" -eq 1 ]; then
			NEXT_MSG="$NEXT_MSG; $one is not on disk because its SharePoint library is not synced on this Mac (its organization's OneDrive folder is there): $libpaths. Step 2's status fails on it and names the fix (sync the SharePoint library to this Mac with Sync on its SharePoint page, or fix its [[source]] path in $CONFIG), so step 2 runs no first sync until then$mirror"
		elif [ "$libs" -gt 1 ]; then
			NEXT_MSG="$NEXT_MSG; $libs of them are not on disk because their SharePoint libraries are not synced on this Mac (each organization's OneDrive folder is there): $libpaths. Step 2's status fails on each and names the fix (sync each SharePoint library to this Mac with Sync on its SharePoint page, or fix its [[source]] path in $CONFIG), so step 2 runs no first sync until then; a sync still mirrors the folders that are there"
		fi
		NEXT_MSG="$NEXT_MSG$heldtail$vtail$ctail"
		[ -z "$unreadable" ] || [ "$total" -eq 0 ] || NEXT_MSG="$NEXT_MSG; $unreadable could not be read by this account (Permission denied), so its folders are not listed" # C3684
		gone=$((gone + others + libs))
		[ "$gone" -eq 0 ] || more=" gone=$gone"
		step_end "done" 0 "listed-$total synced=$synced$more$vlog$clog"
	elif [ "$total" -eq 0 ] && [ -n "$unread_next" ]; then
		rc=3
		NEXT_MSG="$unread_next, then re-run: $RERUN$heldtail$kept"
		step_end failed "$rc" "unreadable${synced:+ synced=$synced}$unread"
	elif [ "$providers" -eq 0 ]; then
		rc=3
		# the held clause in every branch that prints a held row, before $kept, the exit-0 order unchanged (B13 round
		# 48 ruling 221, C3441: a held row printed with no clause under a sign-in or a denial)
		NEXT_MSG="OneDrive is not signed in on this Mac: sign in to OneDrive, then re-run: $RERUN$heldtail$kept"
		step_end failed "$rc" "not-signed-in apps=onedrive${synced:+ synced=$synced}$unread"
	elif [ "$total" -eq 0 ]; then
		rc=3
		NEXT_MSG="no folders are synced yet in $cs: sign in to OneDrive (or let it finish setting up), then re-run: $RERUN$heldtail$kept"
		step_end failed "$rc" "no-folders${synced:+ synced=$synced}$unread"
	elif [ "$stuck" -eq 1 ]; then
		# The installed build is this checkout's and failed on the config: step 2 does not reinstall it, so
		# every --source-local fails at add-source, and the list asks for none (B13 round 12 N29). $kept keeps
		# the words the prompt's step 1 exception reads.
		NEXT_MSG="no folder can be added until the config is fixed: run $SELF with no --source-local, which shows the error$kept"
		step_end "done" 0 "listed-$total$unread"
	else
		NEXT_MSG="choose the folders to sync from the list above (project folders rather than a whole library), then run: $SELF --source-local '<folder>' (one --source-local per folder)$heldtail$vtail$ctail$kept"
		[ -z "$unreadable" ] || [ "$total" -eq 0 ] || NEXT_MSG="$NEXT_MSG; $unreadable could not be read by this account (Permission denied), so its folders are not listed" # C3684
		step_end "done" 0 "listed-$total${synced:+ synced=$synced}$unread$vlog$clog"
	fi
	NEXT_MSG="$NEXT_MSG$rtail" # every branch: step 2 refuses the setting whatever the list found (C2816)
	# the folders past the cap, on the NEXT line, never a line of their own (the list's line count holds)
	if [ "$rc" -eq 0 ] && [ "$total" -gt "$max" ]; then
		line="$((total - max)) folders past the first $max are"
		[ $((total - max)) -ne 1 ] || line="1 folder past the first $max is"
		NEXT_MSG="$NEXT_MSG; $line not listed: $SELF --list-folders --all"
	fi
	# json_end's next steps on exit 0: the run that keeps the synced folders, and the one that adds a folder
	if [ "$JSON_RUN" -eq 1 ]; then
		LIST_COUNT="$total"
		[ "$total" -le "$max" ] || LIST_CUT=1
		[ "${synced:-0}" -eq 0 ] && [ "$stuck" -eq 0 ] || LIST_NEXT="keep"
		[ "$stuck" -eq 1 ] || [ "$total" -eq 0 ] || LIST_NEXT="$LIST_NEXT add"
	fi
	return "$rc"
}

# What the loop below records for a re-run, in one pass, always in the space form: the scrub registry, its awk and
# setup_report's _without_folders tokenize on the word --source-local, so an = folder would escape all three.
# --report-only, --no-report, --list-folders, --version and help record nothing: NEXT is for the real run.
# The words wait in RECORDED until record_flush, after --cwd is entered: a re-run is not run from DIR, so under
# --cwd it names a relative path or folder as the absolute one this run read.
RECORDED=() # each "a:WORD" (a word), "p:PATH" (a path) or "f:FOLDER" (a --source-local folder)
record_arg() { RECORDED+=("a:$1"); }    # WORD: a word a re-run repeats, in the re-run once the folders are in the config too
record_path() { RECORDED+=("p:$1"); }   # PATH: the same, a checkout, wheel or launcher
record_folder() { RECORDED+=("f:$1"); } # FOLDER: a --source-local, which that later re-run leaves out
record_flush() { # ORIG_ARGS, ORIG_SHOWN and BASE_ARGS from RECORDED, in the order given
	local r w
	for r in ${RECORDED[@]+"${RECORDED[@]}"}; do
		w="${r#?:}"
		if [ -n "$RUN_DIR" ] && [ "${r%%:*}" != a ] && [ "${r%%:*}" != n ]; then
			case "$w" in /* | \~ | \~/*) ;; *) w="$PWD/${w#./}" ;; esac # a ~ folder is the home, not DIR
		fi
		case "$r" in
		f:*)
			ORIG_ARGS="$ORIG_ARGS --source-local $(q_word "$w")"
			ORIG_SHOWN="$ORIG_SHOWN --source-local $(shown_arg "$w")"
			;;
		n:*) # --no-folder: a re-run of this run repeats it, a --source-local re-run (BASE_ARGS) never
			ORIG_ARGS="$ORIG_ARGS $w"
			ORIG_SHOWN="$ORIG_SHOWN $w"
			;;
		*)
			ORIG_ARGS="$ORIG_ARGS $(q_word "$w")"
			ORIG_SHOWN="$ORIG_SHOWN $(q_word "$w")"
			BASE_ARGS="$BASE_ARGS $(q_word "$w")"
			;;
		esac
	done
}
dash_safe() { # WORD: SAFE_WORD is it, written ./-x when it starts with a dash, so a recorded re-run still parses
	SAFE_WORD="$1"
	case "$1" in -*) SAFE_WORD="./$1" ;; esac
}
take_launcher() { # PATH: repeated, the last one wins
	LAUNCHER_SRC="$1"
	record_arg --launcher
	record_path "$1"
}
take_source() { # WORD: repeated, an error (a relative one after -- may start with a dash; cd reads that as an option)
	[ -z "$SOURCE" ] || usage_error "only one SOURCE is accepted"
	dash_safe "$1"
	SOURCE="$SAFE_WORD"
	record_path "$SAFE_WORD"
}
# --timeout DURATION (30s, 5m or whole seconds) as whole seconds, set over the three limits its variables set: it
# beats them. Never recorded, nor are the other three below, so a re-run and the scrub registry read as before.
take_timeout() { # DURATION
	local n="$1" unit=1
	STD_OPT="${STD_OPT:---timeout}"
	case "$n" in
	*s) n="${n%s}" ;;
	*m) n="${n%m}" unit=60 ;;
	esac
	while [ "${n#0}" != "$n" ]; do n="${n#0}"; done
	case "$n" in
	'' | *[!0-9]*) usage_error '--timeout takes a DURATION of 1 or more (30s, 5m or whole seconds), got:' "$1" ;;
	esac
	[ "${#n}" -le 9 ] || usage_error '--timeout takes a DURATION of at most 9 digits, got:' "$1"
	n=$((n * unit))
	FIRST_SYNC_LIMIT="$n" WAIT_SECONDS="$n" REINSTALL_WAIT="$n"
}
take_cwd() { # DIR: entered after the option loop, before any relative path is read; the last one wins
	[ -n "$1" ] || usage_error '--cwd needs a folder'
	STD_OPT="${STD_OPT:---cwd}"
	RUN_DIR="$1"
}
# The option names a space-separated --launcher or --source-local value may not be: "--source-local --help" lost
# its folder. A name like -foo stays a legal folder; --source-local=--help and ./--help name a folder called --help.
option_name() { # WORD
	case "$1" in
	--confirm-install-agent | --report-only | --list-folders | --all | --limit | --json | --no-report | --log-start | \
		--log | --log-end | --launcher | --source-local | --timeout | --cwd | --debug | --non-interactive | --version | \
		--no-folder | -h | --help | --) return 0 ;;
	*) return 1 ;;
	esac
}
source_project_name() { # PYPROJECT: the [project] table's name, as written
	LC_ALL=C awk '
		/^[[:space:]]*\[/ { in_project = ($0 ~ /^[[:space:]]*\[project\][[:space:]]*(#.*)?$/); next }
		in_project && /^[[:space:]]*name[[:space:]]*=/ {
			sub(/^[^=]*=[[:space:]]*/, "")
			if (match($0, /^"[^"]*"/) || match($0, /^\047[^\047]*\047/)) { print substr($0, 2, RLENGTH - 2); exit }
		}' "$1" 2>/dev/null || true
}
resolve_source() { # $SOURCE, the wheel or checkout to install: absolute, with its kind, or a usage error
	case "$SOURCE" in
	*.whl)
		[ -f "$SOURCE" ] || usage_error "wheel not found: $SOURCE"
		case "$(basename "$SOURCE")" in
		agentsync-*) ;;
		*) usage_error "not an agentsync wheel: $SOURCE" ;;
		esac
		SOURCE="$(cd "$(dirname "$SOURCE")" && pwd)/$(basename "$SOURCE")"
		SOURCE_KIND="wheel"
		;;
	*)
		[ -f "$SOURCE/pyproject.toml" ] || usage_error "not an agentsync checkout (no pyproject.toml): $SOURCE"
		[ "$(source_project_name "$SOURCE/pyproject.toml")" = "agentsync" ] ||
			usage_error "not an agentsync checkout (the name in pyproject.toml is not agentsync): $SOURCE"
		SOURCE="$(cd "$SOURCE" && pwd)"
		SOURCE_KIND="checkout"
		;;
	esac
}

while [ $# -gt 0 ]; do
	case "$1" in
	--confirm-install-agent)
		INSTALL_AGENT=1
		record_arg "$1"
		;;
	--report-only) REPORT_ONLY=1 ;;
	--list-folders) LIST_FOLDERS=1 ;;
	--no-folder) # the person chose no folder: a bare step 2, ended on their choice (B13 round 44 ruling 178)
		NO_FOLDER=1
		RECORDED+=("n:$1")
		;;
	--timeout)
		[ $# -ge 2 ] || usage_error '--timeout needs a DURATION'
		take_timeout "$2"
		shift
		;;
	--timeout=*) take_timeout "${1#--timeout=}" ;;
	--cwd)
		[ $# -ge 2 ] || usage_error '--cwd needs a folder'
		! option_name "$2" || usage_error '--cwd needs a folder, got the option' "$2"
		take_cwd "$2"
		shift
		;;
	--cwd=*) take_cwd "${1#--cwd=}" ;;
	--debug) DEBUG_RUN=1 STD_OPT="${STD_OPT:-$1}" ;;
	--non-interactive) STD_OPT="${STD_OPT:-$1}" ;; # accepted, nothing to change: no run asks a question
	-a | --all) LIST_OPT="$1" LIST_MAX=all ;;
	-n | --limit)
		[ $# -ge 2 ] || usage_error "$1 needs a NUMBER"
		LIST_OPT="$1" LIST_MAX="$2"
		shift
		;;
	--limit=*) LIST_OPT=--limit LIST_MAX="${1#--limit=}" ;;
	--json) ;; # JSON_RUN, read before this loop; never recorded, as the --list-folders guard reads what is
	--no-report) NO_REPORT_SEEN=1 ;; # hidden, ignored: the old baseline prompt ran "install.sh --no-report && ... install-skill"
	--log-start | --log | --log-end) usage_error "$1 must be the first argument and takes no other option" ;;
	--launcher)
		[ $# -ge 2 ] || usage_error "--launcher needs a path"
		! option_name "$2" || usage_error "--launcher needs a path, got the option $2"
		take_launcher "$2"
		shift
		;;
	--launcher=*)
		dash_safe "${1#--launcher=}"
		take_launcher "$SAFE_WORD"
		;;
	--source-local)
		if [ $# -lt 2 ] || [ -z "$2" ]; then
			usage_error "--source-local needs a folder"
		fi
		! option_name "$2" || usage_error "--source-local needs a folder, got the option $2"
		SOURCE_LOCALS+=("$2")
		record_folder "$2"
		shift
		;;
	--source-local=*)
		[ -n "${1#--source-local=}" ] || usage_error "--source-local needs a folder"
		SOURCE_LOCALS+=("${1#--source-local=}")
		dash_safe "${1#--source-local=}"
		record_folder "$SAFE_WORD"
		;;
	--version)
		shift
		for a in "$@"; do # --help wins in either order: --help --version never reaches this arm
			case "$a" in
			--) break ;;
			-h | --help)
				json_goes_with --help
				show_help || [ "$?" -eq 141 ]
				exit 0
				;;
			esac
		done
		json_goes_with --version
		# In a subshell, so a reader that closed early (--version | head) ends it by SIGPIPE (141), not this shell
		set +e
		(
			set -e
			if [ "$JSON_RUN" -eq 1 ]; then show_version_json; else show_version; fi
		)
		a=$?
		set -e
		[ "$a" -ne 141 ] || a=0
		exit "$a"
		;;
	-h | --help)
		json_goes_with --help
		show_help || [ "$?" -eq 141 ] # 141: a reader that closed early (--help | head) took all it wanted
		exit 0
		;;
	help) # the word for --help; a checkout folder named help stays reachable as ./help
		json_goes_with --help
		show_help || [ "$?" -eq 141 ]
		exit 0
		;;
	--) # never recorded: the --list-folders guard and the args=--list-folders anchors read what is
		shift
		[ $# -le 1 ] || usage_error "only one SOURCE is accepted"
		[ $# -eq 0 ] || take_source "$1"
		break
		;;
	-*) usage_error "unknown option $1" ;;
	*) # SOURCE, a test seam left out of --help: the checkout or wheel to install instead of this checkout
		take_source "$1"
		;;
	esac
	shift
done
# --no-folder is a bare step 2 that the person chose: a folder beside it, or background sync for no folder, is
# a contradiction, refused before anything is written (B13 round 44 ruling 178, C2658)
if [ "$NO_FOLDER" -eq 1 ] && [ "$LIST_FOLDERS" -eq 0 ] && [ "$REPORT_ONLY" -eq 0 ]; then
	[ "${#SOURCE_LOCALS[@]}" -eq 0 ] || usage_error "--no-folder goes with no --source-local: the person chose no folder"
	[ "$INSTALL_AGENT" -eq 0 ] || usage_error "--no-folder goes with no --confirm-install-agent: background sync needs a folder"
fi
[ "$NO_REPORT_SEEN" -eq 0 ] || warn "--no-report is deprecated and ignored: this run still writes the setup report; drop the option"
# --all and --limit size the folder list only; past 9 digits a limit is every folder (no shell overflow)
if [ -n "$LIST_OPT" ]; then
	[ "$LIST_FOLDERS" -eq 1 ] || usage_error "$LIST_OPT goes with --list-folders only"
	case "$LIST_MAX" in
	all) LIST_ARG=" --all" ;;
	'' | *[!0-9]*) usage_error "$LIST_OPT takes a whole NUMBER of 1 or more, got: $LIST_MAX" ;;
	*)
		while [ "${LIST_MAX#0}" != "$LIST_MAX" ]; do LIST_MAX="${LIST_MAX#0}"; done
		[ -n "$LIST_MAX" ] || usage_error "$LIST_OPT takes a whole NUMBER of 1 or more, got: 0"
		[ "${#LIST_MAX}" -le 9 ] || LIST_MAX=all
		LIST_ARG=" --limit $LIST_MAX"
		;;
	esac
fi
# --json goes with the folder list and --version (D15, D17): an install run and --report-only are a usage error
# (B13 round 38 C1483). A JSON list is
# every folder unless --limit is given, so its pagination is null; LIST_ARG, which the re-run names, stays.
if [ "$LIST_FOLDERS" -eq 1 ]; then json_goes_with --list-folders; else json_goes_with install; fi
[ "$JSON_RUN" -eq 0 ] || [ -n "$LIST_MAX" ] || LIST_MAX=all
# --cwd: entered before SOURCE, a --source-local folder and the config are made absolute below. A leading ./ keeps
# cd from reading a name that starts with a dash as an option, and keeps CDPATH out.
if [ -n "$RUN_DIR" ]; then
	case "$RUN_DIR" in /*) ;; *) RUN_DIR="./$RUN_DIR" ;; esac
	cd "$RUN_DIR" 2>/dev/null || usage_error '--cwd is not a folder this run can enter:' "${RUN_DIR#./}"
fi
# A relative AGENTSYNC_CONFIG: step 2 would write a config under this folder that a later bare `agentsync sync`
# from another folder never reads, so an install run refuses it, naming the absolute path to export; a ~user
# home is refused too. --report-only and --list-folders read it from this folder (B13 round 43 C2534).
# The refusal comes before PARSED=1, so on_exit never prints its NEXT: it prints its own NEXT: line on stdout
# first (none in a JSON run), saying that the setting lives where the person starts their shell, so changing it
# is the person's: an export or an env prefix in the agent's own shell would write the config at the absolute
# path while the person's shell kept the relative value (B13 round 44 ruling 177, C2728 with C2610).
config_env_next() { # WHAT FIX: one NEXT: line for a refused AGENTSYNC_CONFIG
	[ "$JSON_RUN" -eq 1 ] || say "NEXT: AGENTSYNC_CONFIG in the environment this agent was started from $1: $2, or unsetting it, where the person starts their shell is the person's, not a step for the agent, so show them the error and go on to the report; once they have, they paste the setup prompt again in a new session"
}
if [ "$LIST_FOLDERS" -eq 0 ] && [ "$REPORT_ONLY" -eq 0 ]; then
	case "$CONFIG" in
	/*) ;;
	\~*)
		config_env_next "names another account's home" "setting it to an absolute path"
		usage_error "AGENTSYNC_CONFIG names another account's home; export it as an absolute path and run the command again"
		;;
	*)
		cfg_abs="$CONFIG"
		while [ "${cfg_abs#./}" != "$cfg_abs" ]; do cfg_abs="${cfg_abs#./}"; done
		config_env_next "is a relative path" "setting it to $(shown_arg "$PWD/$cfg_abs")"
		usage_error "AGENTSYNC_CONFIG is a relative path, which a later agentsync run from another folder reads as another file; export AGENTSYNC_CONFIG=$(shown_arg "$PWD/$cfg_abs") and run the command again"
		;;
	esac
fi
record_flush
# The arguments a NEXT's re-run names: every one until the config step has added the folders, then none of
# them, as step 2 says to name only folders to add (B13 round 16 T22)
RERUN_ARGS="$ORIG_SHOWN"
# A SOURCE that is no agentsync checkout or wheel is a parse error: it stops here, before any file is written.
# --list-folders refuses a SOURCE below, and --report-only reads none.
if [ -n "$SOURCE" ] && [ "$LIST_FOLDERS" -eq 0 ] && [ "$REPORT_ONLY" -eq 0 ]; then
	resolve_source
fi

# From here on every exit logs its end, writes the report (not in a dry run or --list-folders) and prints NEXT.
PARSED=1
trap 'on_exit' EXIT
trap 'on_signal 129' HUP
trap 'on_signal 130' INT
trap 'on_signal 143' TERM
start_capture # a copy of this run's output in install.out (not in a dry run or for --report-only)
CONFIG_GIVEN="$CONFIG" # as given, after the ~ expansion: --list-folders names step 2's stop on it (C2816)
case "$CONFIG" in
/*) ;;
*) CONFIG="$PWD/$CONFIG" ;;
esac
if [ "$LIST_FOLDERS" -eq 1 ]; then # names only: no install, no report; its writes are in the header (--list-folders)
	REPORT=0
	if [ -n "$ORIG_ARGS" ] || [ "$REPORT_ONLY" -eq 1 ] || [ -n "$STD_OPT" ]; then
		usage_error "--list-folders takes no other option or SOURCE"
	fi
	case "$LIST_TIMEOUT" in
	'' | 0 | *[!0-9]*) usage_error "AGENTSYNC_LIST_TIMEOUT must be a whole number of seconds: $LIST_TIMEOUT" ;;
	esac
	case "$LIST_TOTAL" in
	'' | 0 | *[!0-9]*) usage_error "AGENTSYNC_LIST_TOTAL_SECONDS must be a whole number of seconds: $LIST_TOTAL" ;;
	esac
	RERUN="$SELF --list-folders$LIST_ARG"
	ORIG_ARGS=" --list-folders" # for the log's start line
	log_start
	rc=0
	list_folders || rc=$?
	exit "$rc"
fi
if [ "$REPORT_ONLY" -eq 1 ]; then # the attempt's end line, then step 9 alone (the EXIT trap writes it)
	NEXT_MSG="review ${REPORT_PATH%/*}/bring-back.md and copy that one file back privately (nothing is sent for you)"
	if [ "$DRY_RUN" -eq 1 ]; then
		NEXT_MSG="re-run without AGENTSYNC_INSTALL_DRY_RUN=1 to write the report"
	else
		friction_close_attempt
	fi
	exit 0
fi
case "$WAIT_SECONDS" in
'' | *[!0-9]*) usage_error "AGENTSYNC_WAIT_SECONDS must be a whole number of seconds: $WAIT_SECONDS" ;;
esac
case "$REINSTALL_WAIT" in
'' | *[!0-9]*) usage_error "AGENTSYNC_REINSTALL_WAIT_SECONDS must be a whole number of seconds: $REINSTALL_WAIT" ;;
esac
case "$PROGRESS_SECONDS" in
'' | 0 | *[!0-9]*) usage_error "AGENTSYNC_PROGRESS_SECONDS must be a whole number of seconds: $PROGRESS_SECONDS" ;;
esac
# $SECONDS counts whole seconds and a check comes once per tick (0.2 s) or poll: printing a little early keeps
# every gap under $PROGRESS_SECONDS.
PROGRESS_EVERY=$((PROGRESS_SECONDS - 1))
wp="${WAIT_POLL%%.*}"
case "$wp" in '' | *[!0-9]*) wp=0 ;; esac
WAIT_EVERY=$((PROGRESS_EVERY - wp))
[ "$PROGRESS_EVERY" -ge 1 ] || PROGRESS_EVERY=1
[ "$WAIT_EVERY" -ge 1 ] || WAIT_EVERY=1

if [ -z "$SOURCE" ]; then
	SOURCE="$repo"
	resolve_source
fi
if [ "$DEBUG_RUN" -eq 1 ]; then
	debug_line cwd "$(debug_path "$PWD")"
	debug_line source "$SOURCE_KIND $(debug_path "$SOURCE")"
	debug_line config "$(debug_path "$CONFIG")"
	printf -v dbg 'first-sync=%ss first-run-wait=%ss lock-wait=%ss' "$FIRST_SYNC_LIMIT" "$WAIT_SECONDS" "$REINSTALL_WAIT"
	debug_line limits "$dbg"
fi
if [ -n "$LAUNCHER_SRC" ]; then
	[ "$INSTALL_AGENT" -eq 1 ] || usage_error "--launcher only applies with --confirm-install-agent (the launcher is for background sync)"
	# every print of the launcher's path goes through q_word, as its re-run words do (B13 round 48 ruling 218,
	# C3509: a bundle path holding U+0085 printed that byte raw, no UTF-8 a copy keeps)
	[ -d "$LAUNCHER_SRC" ] || usage_error "--launcher is not an app bundle directory: $(q_word "$LAUNCHER_SRC")"
	LAUNCHER_SRC="$(cd "$LAUNCHER_SRC" && pwd)"
fi
# Each --source-local folder: absolute (a quoted "~/..." expanded), and an existing directory, checked before
# anything is installed. agentsync resolves symlinks and derives the source id. A row step 1 marked
# $ESCAPED_MARK is refused as pasted (it is not absolute, so before the expansion), and so is a folder step 1
# cannot show apart from another, either way round, and a missing path that is such a folder's shown text: each
# is named for a rename, never taken in an escaped spelling (B13 round 36 C1001, C1072, C1002).
# Each refusal's words reach the report with the name as <path> (B13 round 37 ruling 120, C1278): stderr names the
# folder, but LAST_ERROR holds list_name's escaped spelling, which no redaction pair matches.
# Each refusal is worded for its own row and says to run --list-folders again, never step 1's whole command, which
# opens a new attempt (B13 round 37 ruling 121, C1239, C1213, C1229, C1275); its NEXT leaves the rename to the
# person and names no folder (C1214); a refusal of two folders leaves the person the choice of which (TWIN_NEXT, B13
# round 38 C1415). A row step 1 marked $TWIN_MARK or $ESCAPED_KEPT_MARK is refused pasted too,
# and so is a row an earlier run marked in the words before B13 round 38 C1447, naming its own mark.
again="then run $SELF --list-folders again"
twin_tail="and it cannot be told apart from another folder there; rename it in its sync app, $again"
KEPT_NEXT="leave that --source-local out: the folder it names already syncs, and a re-run keeps it; then run the corrected command"
# A folder given as a full path that is not on disk is the person's to put back or name again when it could have
# been a --list-folders row; one given relative, or a full path no row could be (outside every provider folder,
# deeper than 2, a hidden part or under a missing parent), is a spelling the agent chose and keeps the
# corrected-command NEXT, and so does the whole refusal when any one is (B13 round 38 C1407, makes worse True; round
# 39 C1652). The person's NEXT names no re-run: the prompt's step 2 forbids the re-run after its "not a step" words.
MISSING_NEXT="no folder is at the path given: putting it back, syncing it to this Mac in its app, or naming another folder is the person's, not a step for the agent, so show them the error and go on to the report; once they say it is back, run $SELF --list-folders again and go by what it prints (leaving it out is their choice, not the agent's)"
BAD_AGENT=0
# 0 when the full path $1 could be a --list-folders row: 1 or 2 levels inside a ~/Library/CloudStorage/<provider>,
# no part hidden, its parent a folder on disk (list_folders' find: -mindepth 1 -maxdepth 2, hidden ones pruned)
could_be_row() {
	local p="${1%/}" rel
	case "$p" in "$HOME/Library/CloudStorage/"*) ;; *) return 1 ;; esac
	rel="${p#"$HOME/Library/CloudStorage/"}"
	case "/$rel/" in *//* | */.*) return 1 ;; esac
	case "$rel" in */*/*/*) return 1 ;; */*) ;; *) return 1 ;; esac
	[ -d "${p%/*}" ]
}
# a refusal of two folders, a plain look-alike or a pasted twin row, leaves the choice of which to rename to the
# person, as its own error says "rename one of them" (B13 round 38 C1415)
TWIN_NEXT="renaming one of the two folders is the person's, not a step for the agent, so show them the error and go on to the report; once they say one is renamed in its sync app, run $SELF --list-folders again and go by what it prints (leaving it out is their choice, not the agent's)"
RENAME_NEXT="renaming that folder is the person's, not a step for the agent, so show them the error and go on to the report; once they say it is renamed in its sync app, run $SELF --list-folders again and go by what it prints (leaving it out is their choice, not the agent's)"
# A refused or missing folder as the reports show it: under CloudStorage, a provider folder on disk kept and the
# rest <path> (`~/Library/CloudStorage/<provider>/<path>`, its provider then cut as the pairs cut it), as the
# agentsync report cuts it; anywhere else <path> (B13 round 39 C1601 with C1656). SHOWN-NAME
refused_shown() {
	local rel="" prov
	case "$1" in
	"$HOME/Library/CloudStorage/"*/*) rel="${1#"$HOME/Library/CloudStorage/"}" ;;
	\~/Library/CloudStorage/*/*) rel="${1#\~/Library/CloudStorage/}" ;;
	esac
	prov="${rel%%/*}"
	if [ -n "$prov" ] && [ -d "$HOME/Library/CloudStorage/$prov" ]; then
		printf '%s/Library/CloudStorage/%s/<path>' "~" "$prov"
	else
		printf '%s' "<path>"
	fi
}
source_local_refused() { # SHOWN-NAME WORDS [NEXT]
	USAGE_ERROR_REPORTED="--source-local $(refused_shown "$1"): $2"
	USAGE_NEXT="${3:-$RENAME_NEXT}"
	usage_error "--source-local $1: $2"
}
# A held row's refusal, pasted with its mark plain or after the kept escaped mark (B13 round 47 ruling 214,
# C3332; round 48 ruling 220, C3426 and C3506): what the folder is, and the NEXT
held_said() { # MARK
	case "$1" in
	"$INSIDE_PAUSED_MARK") printf '%s' "that folder is inside one sources.toml holds paused, so it is not synced either; paste nothing for it" ;;
	"$INSIDE_RETIRED_MARK") printf '%s' "that folder is inside one sources.toml holds retired, so it is not synced either; paste nothing for it" ;;
	*) printf '%s' "that folder is in sources.toml but not synced, so paste nothing for it" ;;
	esac
}
HELD_NEXT="leave that --source-local out: setting that folder to live is the person's own edit of sources.toml, never the agent's; then run the corrected command"
pasted_row() { # ROW MARK: the row's path, with its marks gone, as list_plain shows it
	local g="${1#*"$2"}"
	g="${g# }"
	g="${g#"$SYNCED_MARK "}"
	g="${g#"$INSIDE_MARK "}"
	g="${g#"$CONTAINS_MARK "}"
	g="${g#"$PAUSED_MARK "}"
	g="${g#"$RETIRED_MARK "}"
	g="${g#"$INSIDE_PAUSED_MARK "}"
	g="${g#"$INSIDE_RETIRED_MARK "}"
	list_name "$g"
}
for f in ${SOURCE_LOCALS[@]+"${SOURCE_LOCALS[@]}"}; do
	case "$f" in
	*"$ESCAPED_MARK"* | *"$ESCAPED_MARK_OLD"*)
		pm="$ESCAPED_MARK"
		case "$f" in *"$ESCAPED_MARK_OLD"*) pm="$ESCAPED_MARK_OLD" ;; esac
		source_local_refused "$(pasted_row "$f" "$pm")" "this is a row step 1 marked $pm: its shown name is not the folder's own; rename it in its sync app, $again"
		;;
	*"$TWIN_MARK"*)
		source_local_refused "$(pasted_row "$f" "$TWIN_MARK")" "this is a row step 1 marked $TWIN_MARK: it is step 1's escaped form of another folder there; rename one of them in its sync app, $again" "$TWIN_NEXT"
		;;
	*"$ESCAPED_KEPT_MARK $PAUSED_MARK "* | *"$ESCAPED_KEPT_MARK $RETIRED_MARK "* | *"$ESCAPED_KEPT_MARK $INSIDE_PAUSED_MARK "* | *"$ESCAPED_KEPT_MARK $INSIDE_RETIRED_MARK "*)
		# an escaped held row: the held refusal, never "already syncs" (B13 round 48 ruling 220, C3426)
		pm="$PAUSED_MARK"
		case "$f" in
		*"$ESCAPED_KEPT_MARK $RETIRED_MARK "*) pm="$RETIRED_MARK" ;;
		*"$ESCAPED_KEPT_MARK $INSIDE_PAUSED_MARK "*) pm="$INSIDE_PAUSED_MARK" ;;
		*"$ESCAPED_KEPT_MARK $INSIDE_RETIRED_MARK "*) pm="$INSIDE_RETIRED_MARK" ;;
		esac
		source_local_refused "$(pasted_row "$f" "$ESCAPED_KEPT_MARK")" "this is a row step 1 marked $ESCAPED_KEPT_MARK $pm: $(held_said "$pm")" "$HELD_NEXT"
		;;
	*"$ESCAPED_KEPT_MARK"* | *"$ESCAPED_KEPT_MARK_OLD"*)
		pm="$ESCAPED_KEPT_MARK"
		case "$f" in *"$ESCAPED_KEPT_MARK_OLD"*) pm="$ESCAPED_KEPT_MARK_OLD" ;; esac
		source_local_refused "$(pasted_row "$f" "$pm")" "this is a row step 1 marked $pm: that folder already syncs, so paste nothing for it" "$KEPT_NEXT"
		;;
	"$SYNCED_MARK "* | "$INSIDE_MARK "*)
		# a kept row pasted with its mark (B13 round 38 C1407): the agent's to correct, never a missing folder
		pm="$SYNCED_MARK"
		case "$f" in "$INSIDE_MARK "*) pm="$INSIDE_MARK" ;; esac
		source_local_refused "$(pasted_row "$f" "$pm")" "this is a row step 1 marked $pm: that folder already syncs, so paste nothing for it" "$KEPT_NEXT"
		;;
	"$CONTAINS_MARK "*)
		source_local_refused "$(pasted_row "$f" "$CONTAINS_MARK")" "this is a row step 1 marked $CONTAINS_MARK: a sync would read the synced folder inside it twice, so paste nothing for it" \
			"leave that --source-local out: the folder it names holds one that already syncs; then run the corrected command"
		;;
	"$PAUSED_MARK "* | "$RETIRED_MARK "* | "$INSIDE_PAUSED_MARK "* | "$INSIDE_RETIRED_MARK "*)
		# a held row pasted with its mark: --source-local would leave that folder held, and setting it live is the
		# person's edit of sources.toml (B13 round 47 ruling 214, C3332); a row inside a held folder alike (C3506)
		pm="$PAUSED_MARK"
		case "$f" in
		"$RETIRED_MARK "*) pm="$RETIRED_MARK" ;;
		"$INSIDE_PAUSED_MARK "*) pm="$INSIDE_PAUSED_MARK" ;;
		"$INSIDE_RETIRED_MARK "*) pm="$INSIDE_RETIRED_MARK" ;;
		esac
		source_local_refused "$(pasted_row "$f" "$pm")" "this is a row step 1 marked $pm: $(held_said "$pm")" "$HELD_NEXT"
		;;
	esac
	case "$f" in
	\~) f="$HOME" ;;
	\~/*) f="$HOME/${f#\~/}" ;;
	/*) ;;
	*)
		f="$PWD/$f"
		[ -d "$f" ] || BAD_AGENT=1
		;;
	esac
	if [ -d "$f" ]; then
		if escaped_twin "$f" dir && name_escaped "$f"; then
			source_local_refused "$(list_name "$f")" "step 1 shows this folder's name with a hidden or control character, $twin_tail"
		elif escaped_twin "$f" dir; then
			source_local_refused "$(list_name "$f")" "its name is step 1's escaped form of another folder there, whose name holds a hidden or control character; rename one of them in its sync app, $again" "$TWIN_NEXT"
		fi
		FOLDERS+=("$f")
	elif escaped_twin "$f"; then
		source_local_refused "$(list_name "$f")" "this is how step 1 shows a folder whose name holds a hidden or control character, not a folder's own name; rename that folder in its sync app, $again"
	else
		BAD_FOLDERS+=("$f")
		could_be_row "$f" || BAD_AGENT=1
	fi
done
# One line for each bad folder, at most 5 and then a count; usage_error writes the last of them, and exits once.
bad_total=${#BAD_FOLDERS[@]}
bad_shown=0
while [ "$bad_shown" -lt 5 ] && [ "$((bad_shown + 1))" -lt "$bad_total" ]; do
	printf 'usage error: --source-local is not an existing folder: %s (see --help)\n' "$(list_name "${BAD_FOLDERS[$bad_shown]}")" >&2
	bad_shown=$((bad_shown + 1))
done
[ "$bad_total" -lt 2 ] ||
	MISSING_NEXT="no folder is at $bad_total of the paths given: putting them back, syncing them to this Mac in their app, or naming other folders is the person's, not a step for the agent, so show them the error and go on to the report; once they say they are back, run $SELF --list-folders again and go by what it prints (leaving them out is their choice, not the agent's)"
[ "$bad_total" -eq 0 ] || [ "$BAD_AGENT" -eq 1 ] || USAGE_NEXT="$MISSING_NEXT"
if [ "$bad_total" -gt 5 ]; then
	usage_error "--source-local: $((bad_total - 5)) more folders are not existing folders"
elif [ "$bad_total" -gt 0 ]; then
	# The person reads the name on stderr; the shell report words it without, since this folder is in no config
	# for a pair to name it. The agentsync report cuts the name its install.out tail copies from stderr after
	# `is not an existing folder: ` by _cut_path (B13 round 37 C1299 with C1250, lane RA), and report_recut cuts it
	# again only in a render by another build, unless _cut_path could have printed it, so this checkout's own render
	# names one folder one way (ruling 120; round 38 C1453, ruling 126).
	USAGE_ERROR_REPORTED="--source-local is not an existing folder: $(refused_shown "${BAD_FOLDERS[$bad_shown]}")"
	usage_error "--source-local is not an existing folder: $(list_name "${BAD_FOLDERS[$bad_shown]}")"
fi
# B13 round 49 ruling 235 (C3664 over C3683, with C3626; data integrity): a folder given by its plain path takes
# the refusal its row's mark would get, so a folder inside a paused or retired source stays out of sources.toml by
# any path step 2 is given, and $HELD_INSIDE_TAIL and the held clause stay true as written. One synced_folders
# run over every folder that passed `[ -d ]` (a newline in a name as RS, as list_folders writes its list), before
# log_start, so nothing is written: $INSIDE_PAUSED_MARK or $INSIDE_RETIRED_MARK the held refusal with
# $HELD_NEXT, $INSIDE_MARK `already syncs` with $KEPT_NEXT and $CONTAINS_MARK the read-twice refusal, each exit 2
# with sources.toml byte for byte unchanged. A provider link and `~/` resolve as the list resolves them
# (canonical_source_root). The held or synced folder itself keeps add-source's `already configured` route (C3433).
# It fails open: no tool, no config, a name the installed build lacks, a timeout or a config it cannot load, or
# rows that do not line up with the folders given, and every folder goes on as before.
source_local_marks() {
	local py tmp rows row f pm n i=0
	local -a got=()
	[ "${#FOLDERS[@]}" -gt 0 ] && [ -f "$CONFIG" ] || return 0
	py="$(tool_python)"
	[ -n "$py" ] || return 0
	tmp="$(tmp_make)" || return 0
	for f in "${FOLDERS[@]}"; do printf '%s\n' "${f//$'\n'/$LIST_RS}"; done >"$tmp" 2>/dev/null || {
		rm -f "$tmp"
		return 0
	}
	rows="$(synced_folders "$py" "$tmp" 2>/dev/null)" || rows=""
	rm -f "$tmp"
	[ -n "$rows" ] || return 0
	while IFS= read -r row; do got+=("$row"); done <<<"$rows"
	n=$((${#got[@]} - ${#FOLDERS[@]}))
	[ "$n" -ge 2 ] || return 0
	for f in "${FOLDERS[@]}"; do
		row="${got[$((n + i))]}"
		i=$((i + 1))
		case "$row" in *"${f//$'\n'/$LIST_RS}") ;; *) return 0 ;; esac
		case "$row" in
		"$INSIDE_PAUSED_MARK "* | "$INSIDE_RETIRED_MARK "*)
			pm="$INSIDE_PAUSED_MARK"
			case "$row" in "$INSIDE_RETIRED_MARK "*) pm="$INSIDE_RETIRED_MARK" ;; esac
			source_local_refused "$(list_name "$f")" "this is a row step 1 marked $pm: $(held_said "$pm")" "$HELD_NEXT"
			;;
		"$INSIDE_MARK "*)
			source_local_refused "$(list_name "$f")" "this is a row step 1 marked $INSIDE_MARK: that folder already syncs, so paste nothing for it" "$KEPT_NEXT"
			;;
		"$CONTAINS_MARK "*)
			source_local_refused "$(list_name "$f")" "this is a row step 1 marked $CONTAINS_MARK: a sync would read the synced folder inside it twice, so paste nothing for it" \
				"leave that --source-local out: the folder it names holds one that already syncs; then run the corrected command"
			;;
		esac
	done
	return 0
}
source_local_marks

if [ "$SOURCE_KIND" = "checkout" ] && [ "$DRY_RUN" -eq 0 ] && [ -e "$SOURCE/.git" ]; then
	read_commit "$SOURCE"
fi
log_start

[ "$DRY_RUN" -eq 1 ] && say "dry run: nothing below is changed"
say "source: $(q_word "$SOURCE") ($SOURCE_KIND)" # q_word, as install.log's source= (C3509)
say "config: $CONFIG"
# each folder in list_name's spelling, as step 1's list and the refusals show it: no control byte reaches the
# terminal or install.out, and both reports alias that spelling (B13 round 38 C1414, ruling 126; privacy)
for f in ${FOLDERS[@]+"${FOLDERS[@]}"}; do
	say "source-local: $(list_name "$f")"
done
[ "$SIMULATE" -eq 0 ] || say "SIMULATED: AGENTSYNC_SIMULATE_LAUNCHD=1 (test only): install-agent, the kickstart and the wait are simulated"

# Corporate TLS inspection: let uv trust the macOS keychain (a no-op where the network is not inspected).
if [ -z "${UV_SYSTEM_CERTS:-}" ] && [ -z "${UV_NATIVE_TLS:-}" ]; then
	export UV_SYSTEM_CERTS=1
fi

# ------------------------------------------------------------------------------------------------ 1. uv
step_start uv
UV="$(find_uv)"
if [ -n "$UV" ]; then
	say "uv: $UV (present)"
	step_end skipped 0 present
else
	say "uv: not found; installing into $HOME/.local/bin with the official installer"
	if [ "$DRY_RUN" -eq 1 ]; then
		run "${UV_CURL[@]}" "$UV_INSTALLER_URL" -o "<tmp>/uv-install.sh"
		run env UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 /bin/sh "<tmp>/uv-install.sh"
	else
		UV_TMP="$(tmp_make -d)"
		"${UV_CURL[@]}" "$UV_INSTALLER_URL" -o "$UV_TMP/uv-install.sh" ||
			fail "could not download $UV_INSTALLER_URL (its error is above); install uv by hand"
		[ "$(sha256 "$UV_TMP/uv-install.sh" | LC_ALL=C cut -c 1-64)" = "$UV_INSTALLER_SHA256" ] ||
			fail "the uv installer from $UV_INSTALLER_URL is not the pinned one (changed or intercepted); not run"
		# with_timeout stops only this sh: a downloader the installer started may outlive it. A kill is 143,
		# which reads as a signal, so a timeout is logged as a plain failure (1) and said as one.
		urc=0
		t0=$SECONDS
		with_timeout "$UV_INSTALL_LIMIT" env UV_INSTALL_DIR="$HOME/.local/bin" UV_NO_MODIFY_PATH=1 \
			/bin/sh "$UV_TMP/uv-install.sh" </dev/null || urc=$?
		if [ "$urc" -eq 143 ] && [ $((SECONDS - t0)) -ge "$UV_INSTALL_LIMIT" ]; then
			false || fail "the uv installer timed out after ${UV_INSTALL_LIMIT}s; install uv by hand"
		fi
		(exit "$urc") || fail "the uv installer failed (its error is above)"
		rm -rf "$UV_TMP"
		UV_TMP=""
		[ -x "$HOME/.local/bin/uv" ] || fail "the uv installer did not create $HOME/.local/bin/uv"
	fi
	UV="$HOME/.local/bin/uv"
	step_end "done" 0 installed
fi

# ------------------------------------------------------------------------------------------------ 2. agentsync
# uv tool install, without uv's "`~/.local/bin` is not on your PATH ... uv tool update-shell" hint: this setup
# calls agentsync by its full path and must not send anyone to edit a shell profile (the final note says so).
uv_filter() { sed -e '/is not on your PATH/d' -e '/update-shell/d'; }
uv_run() { { "$@" </dev/null 2>&1 1>&3 3>&- | uv_filter >&2; } 3>&1; } # COMMAND...: its status (pipefail)
# The single-writer lock the background sync takes (<state_dir>/agentsync.lock), read by the tool about to be
# replaced from this run's config. Empty without that tool or config, or when it cannot say: a background job
# starts that interpreter on that config, so none can be running agentsync then.
sync_lock() { # CONFIG: its <state_dir>/agentsync.lock, read by the tool being replaced
	local py="$TOOL_DIR/agentsync/bin/python"
	[ -x "$py" ] && [ -f "$1" ] || return 0
	with_timeout 20 "$py" -I -c '
import sys
from pathlib import Path
from agentsync.config import load_config

print(load_config(Path(sys.argv[1])).state_paths.lock)
' "$1" 2>/dev/null || true
}
# The configs the LaunchAgents run with: the value after --config in each plist's ProgramArguments, fixed when
# the plist was written, so it can differ from this run's AGENTSYNC_CONFIG (B13 round 3 R114).
job_configs() {
	local l
	for l in "$POLL_LABEL" "$RECONCILE_LABEL"; do
		/usr/libexec/PlistBuddy -c 'Print :ProgramArguments' "$HOME/Library/LaunchAgents/$l.plist" 2>/dev/null |
			LC_ALL=C awk '{ sub(/^[ \t]+/, "") } want { print; exit } $0 == "--config" { want = 1 }' || true
	done
}
# The lock files the reinstall holds, one a line: those of this run's config and of each job's, once each, and
# only a regular file that exists (lockf -n creates none).
sync_locks() {
	local c l seen=$'\n'
	while IFS= read -r c; do
		[ -n "$c" ] || continue
		l="$(sync_lock "$c")"
		[ -n "$l" ] && [ -f "$l" ] && [ ! -L "$l" ] || continue
		case "$seen" in *$'\n'"$l"$'\n'*) continue ;; esac
		seen="$seen$l"$'\n'
		printf '%s\n' "$l"
	done <<EOF
$CONFIG
$(job_configs)
EOF
}
# The reinstall under the background sync's lock (see step 2 in the header). lockf takes the flock(2) lock the
# sync takes, keeps the file (-k), never creates one (-n: no lock file, no sync ever ran there), and writes
# nothing in it, so the next sync finds no body to break. Its own exit codes (64, 69, 71, 73, 75) mean it did
# not start uv, which never exits with those: then uv runs as before, not waited for. The probe's own error
# line is dropped (lockf prints it whatever -s says), so a lock it cannot open is reported once, by the call
# that runs uv.
# The checkout is installed as it is, not as a wheel built first, though --force deletes the environment
# before it builds (missing about 6 s on a loaded Mac, against 0.9 s for a built wheel): uv records a wheel as
# the install source (direct_url.json), and the report's install source, its git proxy reading and
# it-request's checkout guard all read the checkout from there (B13 round 3 R114, measured).
# AGENTSYNC_NOTE is the step's install.log note: what the script saw of the lock (B13 round 3 R34).
# The wait has one deadline, however many locks (B13 round 4 Q39, Q63): nested lockf -t timers each start when
# the lock before is taken, so their caps added up. Each lockf is started by a small sh that gives it the
# seconds left when it is reached and execs it: no lock is let go between the probe and the hold (a probe of
# all, then a hold at -t 0, let a sync started in between end the wait at once), and lockf's exit codes pass
# through. A deadline already past gives -t 0, so a wait of 0 still never waits.
# shellcheck disable=SC2016 # expanded by the sh that runs it
HOLD_SH='n=$(($1 - $(date +%s))); [ "$n" -gt 0 ] || n=0; k=$2; f=$3; shift 3; exec "$k" -k -n -s -t "$n" "$f" "$@"'
hold_locks() { # LOCKS: sets the caller's held to the nested holds, with one deadline REINSTALL_WAIT from now
	local l deadline=$(($(date +%s) + REINSTALL_WAIT))
	held=()
	while IFS= read -r l; do
		held+=(/bin/sh -c "$HOLD_SH" sh "$deadline" "$LOCKF" "$l")
	done <<<"$1"
}
# Who started the sync that holds the lock $1, in the words of agentsync's own lines (ops/lock.py _STARTED_BY,
# with its pass worded as _wait_words gives it, the cycle's wait line: B13 round 19 W29, round 20 X32). The lock body ("<pid> <boot_time> <iso> <label>") names no
# starter; the holder sidecar <lock>.json does since B13 round 10 L73, for the body's own pid only. A holder
# from an older build (the usual one during a reinstall: the installed build is the older one), a sidecar of
# another pid or anything unreadable gets the either-or words; an empty body (lockf, a probe, a cycle starting)
# gets none of them, the caller says it (B13 round 19 W31). The environment cannot tell a terminal from cron or an agent's shell, so no line says "terminal".
# The sidecar's host (the Mac's name) is never read. Nothing is imported: sed over the sidecar's fixed layout
# (sorted keys, 2-space indent), LC_ALL=C (B13 round 11 M43, M60).
holder_words() { # LOCK
	local pid="" pass="" spid="" by="" who="the background job, or a sync started another way"
	{ read -r pid _ _ pass; } <"$1" 2>/dev/null || true
	case "$pid" in "" | *[!0-9]*) pid="" ;; esac
	if [ -n "$pid" ] && [ -f "$1.json" ]; then
		spid="$(LC_ALL=C sed -n 's/^  "pid": \([0-9][0-9]*\),\{0,1\}$/\1/p' "$1.json" 2>/dev/null || true)"
		by="$(LC_ALL=C sed -n 's/^  "started_by": "\([a-z]*\)",\{0,1\}$/\1/p' "$1.json" 2>/dev/null || true)"
	fi
	[ "$spid" = "$pid" ] || by=""
	case "$by" in
	launchd) who="the background job" ;;
	other) who="a sync not started by the background job" ;;
	*) pass="" ;;
	esac
	case "$pass" in poll | reconcile | dry_run) who="$who, pass $pass" ;; esac
	printf '%s' "$who"
}
# uv.lock's versions of agentsync's dependencies as a constraints file for `uv tool install` (its path, none
# when the source has no uv.lock or this uv cannot export it, which installs as before). Without them
# `uv tool install --force` resolves every dependency afresh, to the newest version pyproject.toml allows:
# converter libraries no test ran, a pypandoc_binary whose pandoc convert.pandoc does not know, and a re-read of
# the files a converter failed on (B13 round 16 T60, T65; measured with uv 0.12.17). uv keeps them in the
# tool's receipt.
locked_pins() {
	local f
	[ -f "$SOURCE/uv.lock" ] || return 0
	f="$(tmp_make)" || return 0
	if "$UV" export --project "$SOURCE" --locked --no-hashes --no-emit-project --no-default-groups --quiet \
		-o "$f" </dev/null >/dev/null 2>&1 && [ -s "$f" ]; then
		printf '%s' "$f"
	else
		rm -f "$f"
	fi
}
AGENTSYNC_PINS=""
uv_tool_install() {
	local rc=0
	[ "$DRY_RUN" -eq 1 ] || AGENTSYNC_PINS="$(locked_pins)"
	uv_tool_install_pinned || rc=$?
	[ -z "$AGENTSYNC_PINS" ] || rm -f "$AGENTSYNC_PINS"
	AGENTSYNC_PINS=""
	return "$rc"
}
uv_tool_install_pinned() {
	local args=(tool install --force --reinstall-package agentsync --python 3.11) locks l
	local held=() busy=0 rc=0 busy_lock="" bare=0 grc
	[ -z "$AGENTSYNC_PINS" ] || args+=(-c "$AGENTSYNC_PINS")
	args+=("$SOURCE")
	AGENTSYNC_NOTE=""
	if [ "$DRY_RUN" -eq 1 ]; then
		run "$UV" "${args[@]}"
		return 0
	fi
	locks="$(sync_locks)"
	if [ -n "$locks" ] && [ -x "$LOCKF" ]; then
		while IFS= read -r l; do
			[ "$busy" -eq 75 ] || { "$LOCKF" -k -n -s -t 0 "$l" /usr/bin/true 2>/dev/null || { busy=$? && busy_lock="$l"; }; }
		done <<<"$locks"
		[ "$busy" -eq 75 ] || busy=0
		# A busy lock with an empty body (only blanks, as ops/lock.py's body.strip() reads it) is held by no
		# sync: install.sh's lockf, a status or doctor check, or a cycle starting, as agentsync's
		# EMPTY_BODY_HOLDER says. Its lines do not say "the other sync", and keep the opening step 2 of the
		# prompt quotes, as cycle.UNRECORDED_LOCK_WAIT_QUIET does (B13 round 18 V40; round 19 W31).
		if [ "$busy" -eq 75 ] && [ -f "$busy_lock" ]; then
			grc=0
			LC_ALL=C grep -q '[^[:space:]]' "$busy_lock" 2>/dev/null || grc=$?
			[ "$grc" -ne 1 ] || bare=1
		fi
		if [ "$busy" -eq 75 ] && [ "$bare" -eq 1 ]; then
			say "agentsync: another sync is running (or install.sh, a status or doctor check, or a cycle starting holds the lock); the reinstall waits for it to be free (at most ${REINSTALL_WAIT}s)"
			ticker "agentsync: reinstalling once the lock is free" &
		elif [ "$busy" -eq 75 ]; then
			# Who started the holder, of the lock that is busy, when its sidecar says (holder_words; B13 round 7
			# H33, round 11 M43, M60). AGENTSYNC_NOTE keeps its machine word below.
			say "agentsync: another sync is running ($(holder_words "$busy_lock")); the reinstall waits for it to end (at most ${REINSTALL_WAIT}s)"
			ticker "agentsync: reinstalling after the other sync ends" &
		else # a sync that starts after this probe is waited for too, so a line still comes
			ticker "agentsync: reinstalling" &
		fi
		TICKER=$!
		# In the foreground: a SIGTERM to this pid alone is acted on once uv_run returns, after the reinstall
		# ran (step 2 in the header). A wait run in the background would let that signal kill uv mid-rebuild,
		# or leave lockf to run it alone, and a Ctrl-C would no longer stop it (B13 round 35 C926)
		hold_locks "$locks"
		AGENTSYNC_UV_RUNNING=1 # a SIGTERM read once uv_run ended 0 is a reinstall that finished (B13 round 36 C1119)
		uv_run "${held[@]}" "$UV" "${args[@]}" || rc=$?
		AGENTSYNC_UV_RUNNING=0
		# A tick that starts the tool's Python while uv deletes the environment fails uv ("Directory not
		# empty") and leaves no interpreter: once more, still under the locks.
		if [ "$rc" -ne 0 ] && [ "$rc" -ne 75 ] && [ ! -x "$TOOL_DIR/agentsync/bin/python" ] &&
			[ -d "$TOOL_DIR/agentsync" ]; then
			say "agentsync: uv left the tool environment half removed (a background run started in it?); installing once more"
			rc=0
			hold_locks "$locks" # a deadline of its own: the first one may be past
			AGENTSYNC_UV_RUNNING=1
			uv_run "${held[@]}" "$UV" "${args[@]}" || rc=$?
			AGENTSYNC_UV_RUNNING=0
		fi
		kill "$TICKER" 2>/dev/null || true
		TICKER=""
		case "$rc" in
		0)
			if [ "$busy" -ne 75 ]; then :
			elif [ "$bare" -eq 1 ]; then AGENTSYNC_NOTE="waited-for-an-unrecorded-holder"
			else AGENTSYNC_NOTE="waited-for-another-sync"; fi # whoever started it (C2829)
			;;
		64 | 69 | 71 | 73) AGENTSYNC_NOTE="lock-not-taken-rc$rc" ;;
		75)
			if [ "$bare" -eq 1 ]; then AGENTSYNC_NOTE="lock-wait-ran-out-after-${REINSTALL_WAIT}s"
			else AGENTSYNC_NOTE="wait-ran-out-after-${REINSTALL_WAIT}s"; fi
			;;
		esac
		case "$rc" in
		64 | 69 | 71 | 73 | 75) ;;
		*) return "$rc" ;;
		esac
		if [ "$rc" -eq 75 ] && [ "$bare" -eq 1 ]; then
			say "agentsync: the lock is still held after ${REINSTALL_WAIT}s; reinstalling without waiting longer"
		elif [ "$rc" -eq 75 ]; then
			say "agentsync: the other sync is still running after ${REINSTALL_WAIT}s; reinstalling without waiting longer"
		fi
	fi
	rc=0
	AGENTSYNC_UV_RUNNING=1
	uv_run "$UV" "${args[@]}" || rc=$?
	AGENTSYNC_UV_RUNNING=0
	return "$rc"
}
step_start agentsync
BIN_DIR="$HOME/.local/bin"
TOOL_DIR="$HOME/.local/share/uv/tools"
if [ -x "$UV" ]; then
	BIN_DIR="$("$UV" tool dir --bin 2>/dev/null || printf '%s' "$HOME/.local/bin")"
	TOOL_DIR="$("$UV" tool dir 2>/dev/null || printf '%s' "$TOOL_DIR")"
fi
AGENTSYNC="$BIN_DIR/agentsync"
# The last install's source, kept inside the tool environment (a reinstall replaces it): a clean checkout at
# the same commit is the same code, so it is not installed again.
STAMP="$TOOL_DIR/agentsync/.agentsync-install-source"
STAMP_WANT="commit=$COMMIT source=$SOURCE"
if [ "$DRY_RUN" -eq 0 ] && [ "$SOURCE_KIND" = "checkout" ] && install_is_current "$STAMP" "$AGENTSYNC" "$SOURCE" "$COMMIT"; then
	say "agentsync: $AGENTSYNC (current: installed from commit $COMMIT)"
	step_end skipped 0 current
else
	if [ "$DRY_RUN" -eq 0 ] && [ "$SOURCE_KIND" = "checkout" ] && stamp_is_current "$STAMP" "$AGENTSYNC" "$SOURCE" "$COMMIT"; then
		say "agentsync: the bundled pandoc in $TOOL_DIR/agentsync is missing or not the file pypandoc_binary installed; reinstalling"
	fi
	uv_tool_install || {
		UV_RC=$? # fail reads the failed command's status from $?: each call below restores it
		if [ ! -x "$TOOL_DIR/agentsync/bin/python" ] && [ -d "$TOOL_DIR/agentsync" ]; then
			(exit "$UV_RC") || fail "uv tool install failed and left the tool environment without its interpreter (a background run started in it while uv removed it, or the network failed after the removal): run this command again"
		fi
		(exit "$UV_RC") || fail "uv tool install failed (its error is above); if this Mac reaches the network through a proxy or TLS inspection, set HTTPS_PROXY / UV_SYSTEM_CERTS=1 and re-run"
	}
	if [ "$DRY_RUN" -eq 0 ] && [ ! -x "$AGENTSYNC" ]; then
		fail "uv tool install finished but $AGENTSYNC is missing"
	fi
	if [ "$DRY_RUN" -eq 0 ] && [ -d "$TOOL_DIR/agentsync" ]; then
		if [ "$SOURCE_KIND" = "checkout" ] && [ "$COMMIT" != "-" ] && [ "${COMMIT%-dirty}" = "$COMMIT" ]; then
			# written beside it and renamed over it, so a stop never leaves half a stamp; best-effort, never fatal
			st="$(mktemp "$STAMP.XXXXXX" 2>/dev/null)" || st=""
			if [ -n "$st" ]; then
				{ printf '%s\n' "$STAMP_WANT" >"$st" && mv -f "$st" "$STAMP"; } 2>/dev/null || rm -f "$st" || true
			fi
		else
			rm -f "$STAMP" 2>/dev/null || true
		fi
	fi
	say "agentsync: $AGENTSYNC"
	step_end "done" 0 "$AGENTSYNC_NOTE"
fi
# The one interpreter the launcher may start (baked into its sealed Info.plist; see launcher/build.sh).
TOOL_PY="$TOOL_DIR/agentsync/bin/python"

# ------------------------------------------------------------------------------------------------ 3. launcher
step_start launcher
LAUNCHER_RESULT="done"
LAUNCHER_NOTE=""
installed_launcher_sha() {
	/usr/libexec/PlistBuddy -c "Print :AgentSyncSourceSHA256" "$APP_DEST/Contents/Info.plist" 2>/dev/null || true
}
launcher_valid() { /usr/bin/codesign --verify --strict "$1" >/dev/null 2>&1; }
cdhash_of() { /usr/bin/codesign -dv "$1" 2>&1 | sed -n 's/^CDHash=//p'; }
install_app() {
	# Replace APP_DEST with the bundle $1 (ditto keeps the signature intact). A real run copies it into a hidden
	# folder beside APP_DEST (one filesystem, and no name ending in .app), then swaps it in by two renames, so a
	# failed copy leaves the old launcher as it was and a stop in between gets it back (on_exit). A plain mv onto
	# an existing bundle would nest the new one inside it.
	local rc
	if [ "$DRY_RUN" -eq 1 ]; then
		run mkdir -p "$HOME/Applications"
		if [ -e "$APP_DEST" ]; then
			say "launcher: replacing $APP_DEST (a new ad-hoc signature is a new TCC identity: macOS asks again)"
			run rm -rf "$APP_DEST"
		fi
		run "$DITTO" "$1" "$APP_DEST"
		return 0
	fi
	mkdir -p "$HOME/Applications" || fail "could not create $HOME/Applications"
	[ ! -e "$APP_DEST" ] ||
		say "launcher: replacing $APP_DEST (a new ad-hoc signature is a new TCC identity: macOS asks again)"
	APP_STAGE="$(mktemp -d "$HOME/Applications/.AgentSyncLauncher.XXXXXX")" ||
		fail "could not create a folder in $HOME/Applications for the new launcher"
	"$DITTO" "$1" "$APP_STAGE/new.app" || fail "could not copy the launcher into $HOME/Applications; $APP_DEST was not changed"
	if [ -e "$APP_DEST" ]; then
		mv "$APP_DEST" "$APP_STAGE/old.app" || fail "could not move the old launcher aside; $APP_DEST was not changed"
	fi
	mv "$APP_STAGE/new.app" "$APP_DEST" || {
		rc=$?
		[ ! -e "$APP_STAGE/old.app" ] || [ -e "$APP_DEST" ] || mv "$APP_STAGE/old.app" "$APP_DEST" || true
		(exit "$rc") || fail "could not move the new launcher into $APP_DEST; the old one, if any, was put back"
	}
	rm -rf "$APP_STAGE"
	APP_STAGE=""
}

# Only for background sync (KISS K11b): a run without --confirm-install-agent builds, copies and checks nothing.
LAUNCHER_STATE="missing"
if [ "$INSTALL_AGENT" -eq 0 ]; then
	LAUNCHER_RESULT="skipped" LAUNCHER_NOTE="not-requested" LAUNCHER_STATE="not-requested"
elif [ -n "$LAUNCHER_SRC" ]; then
	launcher_valid "$LAUNCHER_SRC" || fail "--launcher $(q_word "$LAUNCHER_SRC") does not pass codesign --verify --strict"
	if [ -d "$APP_DEST" ] && launcher_valid "$APP_DEST" && [ "$(cdhash_of "$APP_DEST")" = "$(cdhash_of "$LAUNCHER_SRC")" ]; then
		say "launcher: $APP_DEST is up to date (same cdhash as $(q_word "$LAUNCHER_SRC"))"
		LAUNCHER_RESULT="skipped" LAUNCHER_NOTE="up-to-date"
	else
		install_app "$LAUNCHER_SRC"
	fi
	LAUNCHER_STATE="installed"
elif [ "$SOURCE_KIND" = "checkout" ] && [ -x "$SOURCE/launcher/build.sh" ] && have_devtools; then
	# /bin/bash runs build.sh, not its #! line: a #! exec keeps kernel memory on macOS 15.8.1 (B13 round 23 A97);
	# the source hash covers build.sh's text, not how it is called, so the launcher is not rebuilt (round 24 B103).
	want="$(ALLOWED_PROGRAM="$TOOL_PY" /bin/bash "$SOURCE/launcher/build.sh" --print-source-sha256)"
	if [ "$REBUILD" -eq 0 ] && [ -d "$APP_DEST" ] && launcher_valid "$APP_DEST" && [ "$(installed_launcher_sha)" = "$want" ]; then
		say "launcher: $APP_DEST is up to date (sources $want)"
		LAUNCHER_RESULT="skipped" LAUNCHER_NOTE="up-to-date"
	elif [ "$DRY_RUN" -eq 1 ]; then
		run env OUT_DIR="<tmp>" ALLOWED_PROGRAM="$TOOL_PY" /bin/bash "$SOURCE/launcher/build.sh"
		install_app "<tmp>/$APP_NAME"
	else
		LAUNCHER_OUT="$(tmp_make -d)"
		OUT_DIR="$LAUNCHER_OUT" ALLOWED_PROGRAM="$TOOL_PY" /bin/bash "$SOURCE/launcher/build.sh" || fail "launcher/build.sh failed"
		install_app "$LAUNCHER_OUT/$APP_NAME"
		rm -rf "$LAUNCHER_OUT"
		LAUNCHER_OUT=""
	fi
	LAUNCHER_STATE="installed"
elif [ -d "$APP_DEST" ] && launcher_valid "$APP_DEST"; then
	say "launcher: keeping $APP_DEST (no developer tools to rebuild it, and no --launcher PATH)"
	LAUNCHER_RESULT="skipped" LAUNCHER_NOTE="kept"
	LAUNCHER_STATE="installed"
else
	warn "no launcher: no developer tools (xcode-select -p) and no --launcher PATH; sources under" \
		"$HOME/Library/CloudStorage cannot run from launchd until one is installed"
	LAUNCHER_RESULT="skipped" LAUNCHER_NOTE="no-launcher"
fi
step_end "$LAUNCHER_RESULT" 0 "$LAUNCHER_NOTE"
if [ "$LAUNCHER_STATE" = "installed" ] && [ "$DRY_RUN" -eq 0 ]; then
	say "launcher: $(/usr/bin/codesign -d -r- "$APP_DEST" 2>&1 | sed -n 's/^#* *designated => /designated requirement: /p')"
fi

# ------------------------------------------------------------------------------------------------- 3. helpers
step_start helpers
# The on-device OCR helper (agentsync.convert.ocr), with or without background sync: this is the one place it
# is compiled, so status, a sync and the LaunchAgent never start a compiler. The module reads [convert] ocr
# itself (off builds nothing) and prints one line. OCR is optional: a helper that does not build is that
# line, never a failed step. Without developer tools nothing is tried, and the line says so: status sends the
# reader here for the helper, and a run that said nothing would send them round again. The media helper
# (agentsync.convert.media, which reads recordings) is built the same way right after it, with its own line;
# [convert] recordings = false builds nothing. The speech helper (agentsync.convert.speech, a SwiftPM package
# over FluidAudio, which hears recordings) follows the media helper the same way: one "speech: ..." line, off
# whenever the media helper is, and never a download of a model.
# -I: with -m alone Python puts the folder this script is run from first on its import path, so a random.py
# or types.py lying there would be imported in place of the standard library's.
if have_devtools; then
	if [ "$DRY_RUN" -eq 1 ]; then
		run "$TOOL_PY" -I -m agentsync.convert.ocr
		run "$TOOL_PY" -I -m agentsync.convert.media
		run "$TOOL_PY" -I -m agentsync.convert.speech
		step_end "done"
	elif [ -x "$TOOL_PY" ]; then
		# One build with a ticker naming its helper, killed before the helper's line, so the ticks between
		# the media line and the speech line say they were the speech helper's build.
		# Exit 78 (EX_CONFIG) is a config the module cannot read: the three read the same one, so the other
		# two are not run, their lines say why, and the step is skipped, not done (B13 round 11 M25). An
		# installed build older than that exits 1 there, which is done, as before.
		build_helper() { # MODULE WHAT FALLBACK
			local line rc
			ticker "helpers: building the $2" &
			TICKER=$!
			line="$(AGENTSYNC_CONFIG="$CONFIG" "$TOOL_PY" -I -m "agentsync.convert.$1" </dev/null 2>/dev/null | head -n 1)" && rc=0 || rc=$?
			kill "$TICKER" 2>/dev/null || true
			TICKER=""
			say "${line:-$3}"
			return "$rc"
		}
		# A helper whose build exits non-zero is not built, or built and failing its probe: the step is still
		# done (an optional helper is never a failed step), noted not-built-<names> joined by "+", so
		# install.log and the report's Installer row name it ("not ready: ...") beside the helper's own line,
		# which says why (B13 round 18 V6; round 19 W38).
		nb=""
		if build_helper ocr "OCR helper" "OCR helper: not built (the build did not run)"; then rc=0; else rc=$?; nb="ocr"; fi
		if [ "$rc" -ne 78 ]; then
			build_helper media "media helper" "media helper: not built (the build did not run)" || nb="$nb${nb:++}media"
			build_helper speech "speech helper" "speech: not built (the build did not run)" || nb="$nb${nb:++}speech"
			step_end "done" 0 "${nb:+not-built-$nb}"
			[ -z "$nb" ] || warn "optional helpers not ready: $nb; the run goes on, each line above says why, and re-running install.sh tries the build again"
		else
			say "media helper: not checked (the config cannot be read)"
			say "speech: not checked (the config cannot be read)"
			step_end skipped 0 config-unreadable
		fi
	else
		step_end skipped 0 no-interpreter
	fi
else
	say "OCR helper: not built (no Xcode or Command Line Tools)"
	say "media helper: not built (no Xcode or Command Line Tools)"
	say "speech: not built (no Xcode or Command Line Tools)"
	step_end skipped 0 no-devtools
fi

# ------------------------------------------------------------------------------------------------ 4. config
step_start config
# init, each add-source and the two folder counts run in the foreground, a progress line beside them, so a
# config step that is slow on a busy Mac is not silent past a coding tool's limit (B13 round 36 C1013); ended
# before the step's own lines (on_exit ends it on every stop)
ticker "config: reading and updating $CONFIG" &
TICKER=$!
# add-source and the flagless init each create whatever is missing (sources.toml, the docs repo and its
# scaffold, the inbox, the state dir) and are idempotent (KISS K14). Opening the manifest migrates it, so an
# upgrade (step 2) needs no separate migrate call.
# B13 round 49 ruling 237 (turn C3701, with lane B's cli._config_absent): a config in a folder this account cannot
# search read as absent here, CONFIG_STATE created, and init's traceback left the generic NEXT; stat -L names the
# refusal, and such a config is never created, config_failed naming the person's fix first for any exit
CONFIG_UNREACHABLE=0
case "$(LC_ALL=C /usr/bin/stat -L "$CONFIG" 2>&1 >/dev/null || :)" in *": Permission denied") CONFIG_UNREACHABLE=1 ;; esac
if [ -f "$CONFIG" ] || [ "$CONFIG_UNREACHABLE" -eq 1 ]; then
	CONFIG_STATE="present"
else
	CONFIG_STATE="created"
fi
# How many folders the config syncs (see "Folders already synced" in the header), by the agentsync step 2
# installed: the count --list-folders gives. Empty when it cannot say (a dry run, or a config it does not load).
synced_count() {
	local n=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		n="$(synced_folders "$TOOL_PY" /dev/null 2>/dev/null | head -n 1 || true)"
	fi
	case "$n" in
	*[!0-9]*) n="" ;;
	esac
	printf '%s' "$n"
}
# The docs repo and the inbox folder of $CONFIG, as the agentsync step 2 installed loads it: `docs repo: <path>`
# (expand(docs_repo)) and `inbox: <path>` (its parent's inbox, the folder config.ensure_inbox keeps), each in
# list_name's spelling as the config step's folders are, so the setup prompt reads the folders this run used,
# never ~/agent-context's (B13 round 42 ruling 156, C2317). Both reports cut each as they cut a moved docs repo:
# inside the home by the parent's own part, outside it the docs path and the inbox each whole, the inbox after
# the four own folders, never under a / parent nor at its default (B13 round 43 ruling 157, C2430).
# Then, only when no live inbox source sits on that folder, `inbox state: <words>`, config.inbox_state's words
# (`paused <folder>`, `not added (no source on <folder>)`, ...), the `inbox:` line kept byte for byte (B13 round
# 43 ruling 162, C2410). An installed build older than inbox_state gets the same words from the snippet itself:
# the folder matched by paths.same_folder where that build has it, as inbox_state matches it (B13 round 43
# C2410: samefile alone matched a firmlink spelling the helper does not), else by os.path.samefile, else by
# its spelling. The two lines are written and flushed before the state is read, and a read that did not finish
# says so in a line of its own, never read as a live inbox: `inbox state: not checked (<why>)`, the exception's
# type name, `it did not finish within 10 s` when the limit stopped it (even after a third record, which the stop
# may have cut), or `no state was printed`; the line is absent only for a read live state (B13 round 45 ruling
# 194, C2948 with C2868 and C2935).
# Nothing in a dry run, or when that agentsync cannot load the config within 10 s. -I: nothing from the folder
# this runs in is imported.
config_folder_lines() {
	local out="" rc=0 repo inbox rest state="" nl=$'\n'
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		# a newline in a path travels as RS, 0x1e, as list_name shows it (B13 round 35 C932)
		out="$(with_timeout 10 "$TOOL_PY" -I -c '
import os, sys
from pathlib import Path
from agentsync.config import load_config
from agentsync.paths import expand


def rec(text):
    return os.fsencode(str(text)).replace(b"\n", b"\x1e") + b"\n"


config = load_config(Path(sys.argv[1]))
repo = expand(config.docs_repo)
sys.stdout.buffer.write(rec(repo) + rec(repo.parent / "inbox"))
sys.stdout.buffer.flush()
try:
    from agentsync.config import inbox_state
except ImportError:  # an installed build older than B13 round 43: the same words, read here

    def inbox_state(config):
        from agentsync.config import canonical_source_root

        import errno, stat

        folder = expand(config.docs_repo).parent / "inbox"
        # config.inbox_entry, inline (stdlib only, as that build has none): one lstat and, for a link, a stat;
        # a denied entry is not read, never absent or not a folder (B13 round 46 ruling 204, C3088)
        try:
            st = os.lstat(folder)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR):
                return folder, f"not read ({exc.strerror or type(exc).__name__})"
            st = None
        if st is not None and not stat.S_ISDIR(st.st_mode):
            if not stat.S_ISLNK(st.st_mode):
                return folder, f"not added ({folder} is not a folder)"
            try:
                if not stat.S_ISDIR(os.stat(folder).st_mode):
                    return folder, f"not added ({folder} is not a folder)"
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    return folder, f"not added ({folder} is not a folder)"
                return folder, f"not read ({exc.strerror or type(exc).__name__})"
        kept = canonical_source_root(folder)
        try:  # the collision key first, as config.inbox_state matches: a firmlink spelling is no match
            from agentsync.paths import same_folder
        except ImportError:  # older still: by identity, else by spelling
            same_folder = None

        def same(path):
            if same_folder is not None:
                return same_folder(path, kept)
            try:
                return os.path.samefile(path, kept)
            except OSError:
                return os.path.normpath(path) in (os.path.normpath(kept), os.path.normpath(folder))

        def word(v):
            return str(getattr(v, "value", v))

        def state(s):  # an older build may have no state field: every source was live then
            return word(getattr(s, "state", "live"))

        on = [s for s in config.sources if s.path is not None and same(expand(s.path))]
        mail = [s for s in on if word(s.kind) == "inbox"]
        mail.sort(key=lambda s: state(s) != "live")
        if mail:
            return folder, f"{state(mail[0])} {folder}"
        if on:
            o, q = on[0], chr(39)
            how = f"{word(o.kind)}, {state(o)}"
            return folder, f"not added ({folder} is source {q}{o.id}{q} ({how}), not an inbox source)"
        return folder, f"not added (no source on {folder})"


try:
    sys.stdout.buffer.write(rec(inbox_state(config)[1]))
except Exception as exc:
    sys.stdout.buffer.write(rec(f"not checked ({type(exc).__name__})"))
' "$CONFIG" 2>/dev/null)" || rc=$?
	fi
	# only a run that ended well, or one stopped at its limit after the two lines: any other exit is a config
	# that does not load, or an interpreter that is no agentsync, whose output is no path
	case "$rc" in 0 | 143) ;; *) out="" ;; esac
	repo="${out%%"$nl"*}"
	rest="${out#*"$nl"}"
	inbox="${rest%%"$nl"*}"
	if [ "$rc" -eq 143 ]; then
		state="not checked (it did not finish within 10 s)"
	elif [ "$rest" != "$inbox" ]; then
		state="${rest#*"$nl"}"
	fi
	case "$inbox" in "" | "$out") return 0 ;; esac
	case "$state" in "" | *"$nl"*) state="not checked (no state was printed)" ;; esac
	[ -n "$repo" ] || return 0
	say "docs repo: $(list_name "$repo")"
	say "inbox: $(list_name "$inbox")"
	# B13 round 49 ruling 237 (C3689; makes worse True for escaping nothing): only the folder inside the state's
	# words is escaped, as the inbox: line spells it, the words themselves (fixed: a state, a kind, an id, a
	# strerror, an exception name) raw, so `paused <folder>` never reads `paused\040<folder>`; by prefix and
	# suffix removal, never ${state/../..}, whose & bash 5.2 reads as the match
	case "$state" in
	"live "*) ;;
	*"$inbox"*) say "inbox state: ${state%%"$inbox"*}$(list_name "$inbox")${state#*"$inbox"}" ;;
	*) say "inbox state: $(list_name "$state")" ;;
	esac
}
# 0 when init's or add-source's stderr, the file $1, says the inbox was not added: `inbox: not added ...`, or
# `inbox: <path> is source '<id>' (<kind>, <state>), not an inbox source` (cli._ensure_inbox), another kind's
# source on the folder, which ensure_inbox counts as there and setup_report reads as not added (B13 round 43
# ruling 162, C2440). The second form is matched on its tail alone, never from `inbox: `: the path is printed
# raw, so a newline in the docs repo's parent splits the line. The tail holds config.SOURCE_ID_RE's id (repr
# quotes it in single quotes), a SourceKind value and a SourceState value.
# `inbox: not read: <folder>: <strerror> (inbox state says what to do)` too, cli.INBOX_NOT_READ's line for a
# kept inbox entry this account cannot read, which inbox_not_read tells apart (B13 round 45 ruling 194, C2808).
inbox_not_added() {
	LC_ALL=C grep -q -e '^inbox: not added' -e '^inbox: not read' \
		-e " is source '[a-z0-9][a-z0-9-]*' ([a-z_]*, [a-z]*), not an inbox source\$" "$1" 2>/dev/null
}
inbox_not_read() { LC_ALL=C grep -q '^inbox: not read' "$1" 2>/dev/null; }
# How many remotes of the docs repo [governance] refuses, as init and add-source read them (cli._refuse_remotes):
# a number only when the agentsync step 2 installed loads the config and its [governance] table and reads the
# repo, within 10 s; empty when it cannot say. -I: nothing from the folder this runs in is imported.
docs_remotes_refused() {
	local n=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		n="$(with_timeout 10 "$TOOL_PY" -I -c '
import sys
from pathlib import Path
from agentsync import governance
from agentsync.config import load_config
from agentsync.paths import expand

config = load_config(Path(sys.argv[1]))
repo = expand(config.docs_repo)
gov = governance.load_governance(config.config_path)
print(len(governance.remote_policy_findings(repo, gov)) if (repo / ".git").exists() else 0)
' "$CONFIG" 2>/dev/null | head -n 1 || true)"
	fi
	case "$n" in
	*[!0-9]*) n="" ;;
	esac
	printf '%s' "$n"
}
# Whether another account owns agentsync's state folder, manifest, -wal or -shm, as the agentsync step 2
# installed reads the config's state path (doctor's state_dir lines judge the same owners): init and
# add-source then exit 1 ("cannot be opened: Permission denied"), and the fix, a sudo chown, is the person's
# (B13 round 20 X9). A file of this account's own that it cannot open is not: its chmod is the agent's (X26).
# False when it cannot say. -I: nothing from the folder this runs in is imported.
state_owned_elsewhere() {
	local n=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		n="$(with_timeout 10 "$TOOL_PY" -I -c '
import os, sys
from pathlib import Path
from agentsync.config import load_config
from agentsync.paths import expand

db = expand(load_config(Path(sys.argv[1])).state_paths.db)
try:  # where sqlite keeps the -wal and -shm: beside a linked manifest target (doctor.manifest_sides, ruling 18)
    from agentsync.ops.doctor import manifest_sides
except ImportError:  # an older build: beside the manifest, as it judges them
    manifest_sides = None
sides = tuple(manifest_sides(db)) if manifest_sides else (db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"))
owned = 0
for p in (db.parent, db, *sides):
    try:
        owned = owned or int(p.stat().st_uid != os.getuid())
    except OSError:
        pass
print(owned)
' "$CONFIG" 2>/dev/null | head -n 1 || true)"
	fi
	[ "$n" = 1 ]
}
# The fix of a state folder or manifest of this account's own that it cannot open, as the agentsync step 2
# installed gives it (doctor.state_path_fix, the fix status prints on its state_dir lines): that "chmod 600
# <file>" or "chmod 700 <folder>", the agent's to run once, or "refused" when no chmod fixes it (its mode already
# allows it, so an ACL or a sandbox refuses it, a folder above it this account cannot search, or a volume mounted
# read-only, whatever its mode: round 22 Z79), the person's (B13 round 21 Y24, Y10, Y4). The folder and the
# manifest stop init and add-source, which open past a -wal or -shm this account can read (Y57); a manifest's
# chmod 600 also names the -wal and -shm whose mode refuses this account, as status's state_dir.files does, so
# the one chmod the agent runs is the whole fix. A folder's chmod 700 cannot name its files: while it refuses a search their modes
# cannot be read, so config_failed's NEXT sends the agent, in the same pass, to status, which names the chmod of
# each one still shut once the folder is open (round 22 Z81: a 0000 folder holding a 0000 manifest stopped
# twice, a chmod each). A -wal or -shm this account cannot read stops init too, empty or not, so when the folder
# and the manifest open, each such side file's chmod 600 is printed, in one command (round 23 A78: the NEXT was
# fail's generic one, while status named the chmod). A chmod is printed only for the kind it fixes, chmod 700 for
# a folder and chmod 600 for a regular file, and nothing at all when the state folder's path, or a folder's above
# it, is not a folder: that is the person's (state_not_a_folder; round 23 ruling 4, A2, A6, A21, A32, A80: a file
# there got the agent's chmod 600, then 700, then "refused"). Empty when nothing is refused or it cannot say, an
# installed build without state_path_fix included. -I: nothing from the folder this runs in is imported.
state_open_fix() {
	local fix=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		fix="$(with_timeout 10 "$TOOL_PY" -I -c '
import errno, os, stat, sys
from pathlib import Path
from agentsync.config import load_config
from agentsync.ops.doctor import state_path_fix
from agentsync.paths import expand

db = expand(load_config(Path(sys.argv[1])).state_paths.db)
root = Path(os.path.realpath(db.parent))
try:  # a manifest, -wal or -shm judged at its resolved path, against its resolved folder, as the
    from agentsync.ops.doctor import own_path_fix  # state_dir.files FAIL of doctor does (round 28 I52)
except ImportError:  # an older build: the same judge, inlined

    def own_path_fix(p):
        r = Path(os.path.realpath(p))
        return state_path_fix(r.parent, r)

try:  # where sqlite keeps the -wal and -shm: beside a linked manifest target (doctor.manifest_sides, ruling 18)
    from agentsync.ops.doctor import manifest_sides
except ImportError:  # an older build: beside the manifest, as it judges them
    manifest_sides = None
sides = tuple(manifest_sides(db)) if manifest_sides else (db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"))
try:
    if not stat.S_ISDIR(db.parent.stat().st_mode):  # no folder: no chmod is its fix (state_not_a_folder)
        sys.exit(0)
except NotADirectoryError:
    sys.exit(0)
except OSError as exc:
    if exc.errno == errno.ELOOP:  # a symlink loop where the folder belongs
        sys.exit(0)


def mode_refuses(p, want):
    """This account owns p, cannot open it, and its own mode is why (not an ACL, a sandbox or a volume mounted
    read-only, where a chmod fails: round 22 Z79), and p is the kind that chmod fixes: a folder for 0o700, a
    regular file for 0o600 (round 23 ruling 4), judged through a symlink, as a chmod follows one (the review:
    a symlinked state folder at 0000 got the NEXT of the person)."""
    try:
        st = p.stat()
        ro = bool(os.statvfs(p).f_flag & os.ST_RDONLY)
    except (OSError, AttributeError):
        return False
    kind = stat.S_ISDIR if want == 0o700 else stat.S_ISREG
    rw = os.R_OK | os.W_OK | (os.X_OK if want == 0o700 else 0)
    mine = st.st_uid == os.getuid() and kind(st.st_mode)
    return mine and not os.access(p, rw) and st.st_mode & want != want and not ro


for p, want in ((db.parent, 0o700), (db, 0o600)):
    try:
        p.lstat()
    except FileNotFoundError:
        continue
    except OSError:  # a folder above it refuses a search
        pass
    else:
        if os.access(p, os.R_OK | os.W_OK | (os.X_OK if want == 0o700 else 0)):
            continue
    # a linked manifest and its sides at their target, outside the state folder: there, the fix of the state
    # folder was the ACL words of the person, while status gives the chmod 600 of the agent (B13 round 28 I52)
    judge = (lambda q: state_path_fix(root, Path(os.path.realpath(q)))) if want == 0o700 else own_path_fix
    fix = judge(p) if mode_refuses(p, want) else ""
    if fix.startswith("chmod 600 "):  # with the -wal and -shm its mode refuses, as state_dir.files names them
        for side in sides:
            more = own_path_fix(side) if mode_refuses(side, 0o600) else ""
            if more.startswith("chmod 600 "):
                fix += " " + more[len("chmod 600 ") :]
    print(fix if fix.startswith(("chmod 600 ", "chmod 700 ")) else "refused")
    break
else:  # the folder and the manifest open: a -wal or -shm this account cannot open stops init the same way (A78)
    shut, fix = [], ""
    for side in sides:
        try:
            side.lstat()
            if side.is_dir():  # a folder there is no chmod: state_side_not_a_file (round 24 B52)
                continue
        except FileNotFoundError:
            continue
        except OSError:
            pass
        else:
            if os.access(side, os.R_OK):  # one it can read is opened past (Y57), as step 1 judges it
                continue
        more = own_path_fix(side) if mode_refuses(side, 0o600) else ""
        if not more.startswith("chmod 600 "):
            fix = "refused"
            break
        shut.append(more[len("chmod 600 ") :])
    if fix or shut:
        print(fix or "chmod 600 " + " ".join(shut))
' "$CONFIG" 2>/dev/null | head -n 1 || true)"
	fi
	printf '%s' "$fix"
}
# Whether the manifest's path is there and is no file (a folder, a socket, a fifo), as the agentsync step 2
# installed sees it (B13 round 22 Z11); a symlink counts by what it points to, so a link to a folder or a link
# loop is no file, and a dangling link is no manifest yet (round 23 A46: a link to a folder failed init on "Is a
# directory" while the NEXT said "fix the error above"): init and add-source exit 1 on it ("<db> is a
# folder, not the state file", since round 22 Z51; "cannot be opened: Is a directory" before it), and fail's
# "fix the error above" sent the agent to a fix that is the person's (doctor's MANIFEST_FIX on status's
# state_dir.manifest line: moving it aside loses history). Keyed on the path's lstat (and a link's stat), never on
# the error's words or class, which have changed once (round 23 A61). 0 when its folder is not one (state_not_a_folder says that).
# -I: nothing from the folder this runs in is imported.
state_not_a_file() {
	local n=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		n="$(with_timeout 10 "$TOOL_PY" -I -c '
import errno, stat, sys
from pathlib import Path
from agentsync.config import load_config
from agentsync.paths import expand

db = expand(load_config(Path(sys.argv[1])).state_paths.db)
try:
    mode = db.lstat().st_mode
    if stat.S_ISLNK(mode):
        mode = db.stat().st_mode
except NotADirectoryError:  # its folder is not one: state_not_a_folder
    print(0)
except FileNotFoundError:  # absent, or a dangling link: no manifest yet
    print(0)
except OSError as exc:  # a link loop at the manifest, not one at its folder (state_not_a_folder)
    try:
        print(int(exc.errno == errno.ELOOP and stat.S_ISDIR(db.parent.stat().st_mode)))
    except OSError:
        print(0)
else:
    print(int(not stat.S_ISREG(mode)))
' "$CONFIG" 2>/dev/null | head -n 1 || true)"
	fi
	[ "$n" = 1 ]
}
# Whether something that is not a folder (a file, a symlink to one, a fifo) is where the state folder or a folder
# above it belongs, as the agentsync step 2 installed reads the config's state path: init and add-source exit 1
# on it ("is not a directory"), and state_open_fix gave the agent a chmod 600, then a chmod 700 of that file, then
# "refused", a cause that was false (B13 round 23 A2, A6, A21, A32, A80). Moving it aside is the person's
# (ruling 4), whoever owns it: a chown does not fix it either. Keyed on stat, which follows a symlink, so a state
# folder that is a symlink to a real folder is one; never on the error's words. False when it cannot say.
# -I: nothing from the folder this runs in is imported.
state_not_a_folder() {
	local n=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		n="$(with_timeout 10 "$TOOL_PY" -I -c '
import errno, stat, sys
from pathlib import Path
from agentsync.config import load_config
from agentsync.paths import expand

try:
    print(int(not stat.S_ISDIR(expand(load_config(Path(sys.argv[1])).state_paths.db).parent.stat().st_mode)))
except NotADirectoryError:
    print(1)
except OSError as exc:  # a symlink loop where the folder belongs is no folder either
    print(int(exc.errno == errno.ELOOP))
' "$CONFIG" 2>/dev/null | head -n 1 || true)"
	fi
	[ "$n" = 1 ]
}
# Whether something that is not a folder is where the config's docs repo or a folder above it belongs, judged as
# gitops.ensure_repo judges it, which init runs before it makes the state folder: outside ~/Library/CloudStorage
# (the path and its resolved form; there ensure_repo stops on the cloud first), there and not a folder, following
# links, so a link to a real docs folder is one; or a stat that finds a file above it, or a link loop. Its fix,
# moving it aside, is the person's (B13 round 47 ruling 211, C3236; an lstat test called a working linked docs
# repo not a folder). Sets DOCS_SHOWN, the path as ~/... under the home. False when it cannot say. -I: nothing
# from the folder this runs in is imported.
DOCS_SHOWN=""
docs_not_a_folder() {
	local n=""
	DOCS_SHOWN=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		n="$(with_timeout 10 "$TOOL_PY" -I -c '
import errno, stat, sys
from pathlib import Path
from agentsync.config import load_config
from agentsync.paths import expand, is_cloud_path

p = expand(load_config(Path(sys.argv[1])).docs_repo)
shown = str(p).replace("\n", "\\n")
try:
    p.stat()
except NotADirectoryError:
    print("1\t" + shown)
    sys.exit(0)
except OSError as exc:  # a link loop where the folder belongs is no folder either; anything else says nothing
    # B13 round 48 ruling 226 (C3466): nothing there, but a link at the path or above it that leads nowhere,
    # which ensure_repo cannot make a folder through (its mkdir finds the link): no folder either, the inline
    # probe kept for an older build; not under CloudStorage, where ensure_repo stops on the cloud first
    if exc.errno == errno.ENOENT and not is_cloud_path(p):
        for q in (p, *p.parents):
            try:
                if not stat.S_ISLNK(q.lstat().st_mode):
                    continue
                q.stat()
            except FileNotFoundError:
                if q.is_symlink():
                    print("1\t" + shown)
                    sys.exit(0)
            except OSError:
                pass
    print(("1\t" if exc.errno == errno.ELOOP else "0\t") + shown)
    sys.exit(0)
cloud = is_cloud_path(p) or is_cloud_path(p.resolve())
print(("1\t" if not cloud and p.exists() and not p.is_dir() else "0\t") + shown)
' "$CONFIG" 2>/dev/null | head -n 1 || true)"
	fi
	[ "${n%%$'\t'*}" = 1 ] || return 1
	DOCS_SHOWN="${n#*$'\t'}"
	# shellcheck disable=SC2088 # the ~ is printed
	case "$DOCS_SHOWN" in "$HOME"/*) DOCS_SHOWN='~/'"${DOCS_SHOWN#"$HOME"/}" ;; esac
}
# Whether the -wal or the -shm of the manifest is there and is no file (a folder, a socket, a fifo, or any link
# beside a manifest that is no link), as doctor.side_not_a_file_at judges it: init exits 1 on it, and its fix,
# moving it aside, is the person's, as doctor's state_dir.files line gives it; state_open_fix gave the agent's
# or the ACL's words (round 24 B52). Each such side and what is there, in fixed words, go to STATE_SIDE_BAD
# ("wal-folder shm-fifo"), so the NEXT names them, every one, as the error line names the first (B13 round 27
# P21, P119). Beside a manifest that is a link, SQLite keeps its sides beside the target, so a side link here
# is skipped before any stat follows it, whatever it points to (round 27 P35: a link to a folder or a loop
# there gave the person's NEXT over a stop that never came). Keyed on lstat, never on the error's words. False
# when it cannot say. -I: nothing from the folder this runs in is imported.
STATE_SIDE_BAD=""
state_side_not_a_file() {
	local n=""
	STATE_SIDE_BAD=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		n="$(with_timeout 10 "$TOOL_PY" -I -c '
import os, stat, sys
from pathlib import Path
from agentsync.config import load_config
from agentsync.paths import expand

db = expand(load_config(Path(sys.argv[1])).state_paths.db)
try:  # where sqlite keeps the -wal and -shm: beside a linked manifest target (doctor.manifest_sides, ruling 18)
    from agentsync.ops.doctor import manifest_sides
except ImportError:  # an older build: beside the manifest, as it judges them
    manifest_sides = None
sides = tuple(manifest_sides(db)) if manifest_sides else (db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"))
try:
    dblink = stat.S_ISLNK(db.lstat().st_mode) and manifest_sides is None  # judged at the target with the helper
except OSError:
    dblink = False
odd = []
for side in sides:
    name = "wal" if side.name.endswith("-wal") else "shm"
    try:
        mode = side.lstat().st_mode
    except OSError:  # a shut folder above it says nothing (state_open_fix)
        continue
    if stat.S_ISLNK(mode):  # any link: SQLite opens a side with O_NOFOLLOW (round 26 E62)
        if not dblink:
            odd.append(name + "-symlink")
        continue
    # a fifo at the -wal this account can open stops nothing: SQLite removes it on close (round 26 E15)
    if name == "wal" and stat.S_ISFIFO(mode) and os.access(side, os.R_OK | os.W_OK):
        continue
    kind = next((w for t, w in ((stat.S_ISDIR, "folder"), (stat.S_ISFIFO, "fifo"), (stat.S_ISSOCK, "socket")) if t(mode)), None)
    if kind is None and not stat.S_ISREG(mode):
        kind = "other"
    if kind is not None:
        odd.append(name + "-" + kind)
print(" ".join([str(int(bool(odd)))] + odd))
' "$CONFIG" 2>/dev/null | head -n 1 || true)"
	fi
	case "$n" in "1 "*) STATE_SIDE_BAD="${n#1 }" ;; esac
	[ "${n%% *}" = 1 ]
}
# Whether init stopped on a lock, heartbeat or governance file that is not a regular file where one belongs (a
# folder, a fifo, a socket, a link...), as the installed build's own doctor.state_not_a_file finds it first,
# the manifest and its sides included (so one init stops on before it keeps its own NEXT): its role goes to
# STATE_MISPLACED (lock, heartbeat, holds, queue, suppressed or audit). init exits 1 on it before it opens
# anything, and fail's "fix the error above, then re-run" read as the agent's step, or a re-run that stops the
# same way, while status says the fix is the person's (B13 round 27 ruling 16: P22, P124, P57, P110). Never
# re-implements the kinds; false when the installed build lacks the function, it raises or finds none (the
# generic NEXT stays). -I: nothing from the folder this runs in is imported.
STATE_MISPLACED=""
STATE_MISPLACED_KIND="" # what is there, in a fixed token (folder, fifo, symlink-loop...), or empty
state_misplaced() {
	local n=""
	STATE_MISPLACED=""
	STATE_MISPLACED_KIND=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		n="$(misplaced_reader "$TOOL_PY")" || true
	fi
	STATE_MISPLACED_KIND="${n#* }"
	misplaced_words "${n%% *}" "$STATE_MISPLACED_KIND" || return 1
	STATE_MISPLACED="${n%% *}"
}
STATE_LOST_LINK="" # 1 once state_lost finds the lost manifest a symlink into a folder gone or refusing a write
STATE_LOST_DANGLING="" # 1 once state_lost finds it a symlink to nothing in a folder a sync can write (round 26 E19)
STATE_LOST_UNREAD="" # 1 once state_lost finds heartbeat.json beside it there but unreadable (round 27 P111)
STATE_LOST_SHORT="" # 1 once state_lost finds it there but under a manifest's header (lane B round 28 I92)
STATE_LOST_HBFIX="" # its chmod 600, once state_lost finds this account's own at a mode that refuses it (ruling 21)
# Whether the manifest is lost from a Mac that has synced (manifest.manifest_lost, round 23 A29): none at the
# config's state path (or a symlink there to a missing file, round 24 B64, round 25 D33), in a folder this account can use, while heartbeat.json beside it records a pass. init
# and add-source exit 1 on it ("<db> is missing, but heartbeat.json records earlier passes"), and fail's "fix the
# error above" read as the agent's step, while restoring it or starting a new manifest, which forgets the
# deletions, is the person's choice (round 24 ruling 7: B3, B24, B31, B41, B48, B69, B83, B85). The rule is
# inlined, as step 1's probe has it, so a build without the function still answers. Keyed on the filesystem,
# never on the error's words (round 23 A61). False when it cannot say. -I: nothing from the folder this runs
# in is imported.
state_lost() {
	local n=""
	if [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ]; then
		n="$(with_timeout 10 "$TOOL_PY" -I -c '
import json, os, stat, sys
from pathlib import Path
from agentsync.config import load_config
from agentsync.paths import expand

db = expand(load_config(Path(sys.argv[1])).state_paths.db)
link = short = False
try:
    # a symlink to a missing file is a missing manifest, as manifest_lost reads it (round 25 D33); a regular file
    # under the 100-byte header is lost too, as lane B round 28 I92 reads it, and a link to one is judged as that
    # file (lane B round 29 C202): 5 below
    st = db.lstat()
    if stat.S_ISLNK(st.st_mode):
        link = True
        st = db.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size >= 100:
        print(0)
        sys.exit(0)
    short = True
except (FileNotFoundError, NotADirectoryError):
    pass
except OSError:
    print(0)
    sys.exit(0)
if not os.access(db.parent, os.R_OK | os.W_OK | os.X_OK):
    print(0)
    sys.exit(0)
# never a blocking open (round 26 E31, E56): a fifo at heartbeat.json waited out with_timeout, as a record
# that is no regular file is none to manifest_lost (round 25 D46)
# one there that cannot be read is lost all the same, as manifest.lost_words reads it (round 27 P111): 4
hb = db.parent / "heartbeat.json"
unread = False
hbfix = ""
try:
    hb.lstat()
except OSError:  # none there: a first start
    print(0)
    sys.exit(0)
try:
    fd = os.open(hb, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
except FileNotFoundError:  # a link to nothing: no read, never a first start (lane B round 29 C118)
    fd = None
except PermissionError:  # refused by its own mode alone: its chmod 600 leads (B13 round 28 ruling 21, I42)
    fd = None
    try:
        from agentsync.ops.doctor import state_path_fix

        r = Path(os.path.realpath(hb))
        hbfix = state_path_fix(r.parent, r)
    except Exception:
        hbfix = ""
except OSError:
    fd = None
try:
    if fd is None:
        raise ValueError("refused")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        raw = b"".join(iter(lambda: os.read(fd, 65536), b""))
    finally:
        os.close(fd)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not an object")
except (OSError, ValueError):
    unread = True
    data = {}
lost = unread or any(
    isinstance(e, dict) and (bool(e.get("last_success_at")) or (type(e.get("run_id")) is int and e["run_id"] >= 1))
    for e in data.values()
)
# 2: a symlink whose target folder does not exist or refuses a write, which the person removes first (D79);
# 3: one to nothing in a folder a sync can write, named as a link (round 26 E19); then 1 when heartbeat.json
# cannot be read, a fact apart from the link kind (B13 round 28 I56: a link beside one was said to record
# earlier passes, while the error above says they cannot be ruled out)
folder = Path(os.path.realpath(db)).parent
# and last, the chmod 600 of heartbeat.json when that is all that refuses it, by doctor.state_path_fix
hbfix = hbfix if unread and hbfix.startswith("chmod 600 ") else ""
code = 5 if lost and short else (3 if folder.is_dir() and os.access(folder, os.W_OK | os.X_OK) else 2) if lost and link else int(lost)
print(code, int(unread), hbfix)
' "$CONFIG" 2>/dev/null | head -n 1 || true)"
	fi
	STATE_LOST_LINK=""
	STATE_LOST_DANGLING=""
	STATE_LOST_UNREAD=""
	STATE_LOST_HBFIX=""
	STATE_LOST_SHORT=""
	case "$n" in
	[1235]" 1 chmod 600 "*) STATE_LOST_UNREAD=1 STATE_LOST_HBFIX="${n#* 1 }" ;;
	[1235]" 1"*) STATE_LOST_UNREAD=1 ;;
	esac
	n="${n%% *}"
	[ "$n" != 2 ] || STATE_LOST_LINK=1
	[ "$n" != 3 ] || STATE_LOST_DANGLING=1
	[ "$n" != 5 ] || STATE_LOST_SHORT=1
	[ "$n" = 1 ] || [ "$n" = 2 ] || [ "$n" = 3 ] || [ "$n" = 5 ]
}
# A config agentsync refuses (exit 78, EX_CONFIG: "configuration error: ...") is the person's to fix: a re-run
# fails the same way, and the agent's own mistakes here (a folder that is not there, one inside the docs repo)
# exit 2, which keeps fail's "fix the error above". So the NEXT names the owner and leads with what the agent
# does now (B13 round 11 M23, M39). Whether the config loads is asked of the agentsync step 2 installed, after
# the call (synced_count: a number only when load_config reads it), never read off the exit code or the error:
# init and add-source also exit 78 for a config that loads, a bad [governance] value or policy.toml beside it,
# after they wrote the inbox or the folder's block. That one "loads, but" is refused, as the report's
# Configuration section says, and never "does not load", the words the prompt's step 2 skips the inbox on
# (B13 round 16 T1, T10, T29, T45, T67, T81). Only a config that was there before, and does not load, does not
# load; one this run created that does not load is the generic failure. Exit 65 (EX_DATAERR) is agentsync's
# state file, manifest.sqlite, that is no database or a damaged one: the person's too, since its fix loses
# history the agent must not choose to lose (B13 round 16 T12). The "loads, but" NEXT names policy.toml beside
# the config too, since the error may be that file's and the NEXT never reads it to say which (B13 round 17
# U20). A docs repo with a remote [governance] does not allow is the person's as well: init and add-source exit
# 1 for it (EXIT_FAILED) after the "governance: remote ..." line, whose removal or allowing is theirs, and fail's
# "fix the error above" sent the agent to remove the remote. Exit 1 alone is any failure, so the NEXT is keyed on
# the installed agentsync finding such a remote (docs_remotes_refused), never on the code or the error's words
# (B13 round 17 U2, U16). So is a state folder or file another account owns, which init and add-source exit 1
# on too (state_owned_elsewhere; round 20 X9). This account's own, which they also exit 1 on, gets the chmod
# doctor.state_path_fix gives it, the agent's to run once (state_open_fix; round 21 Y24, Y10, Y4: "fix the
# error above" named no command, and the prompt let the agent follow only an install.sh or agentsync one), or
# the person's NEXT when that fix is no chmod (an ACL, a folder above it this account cannot search, a volume
# mounted read-only: round 22 Z79); with no answer (an installed build without state_path_fix) fail's "fix the
# error above". Never the exit-65 NEXT: moving the file aside loses history (X26). A folder where the manifest
# belongs (state_not_a_file) is the person's, ahead of the chmod (round 22 Z11), and so, ahead of the owner's
# chown too, is something that is not a folder where the state folder or a folder above it belongs
# (state_not_a_folder; round 23 ruling 4, A2, A6, A21, A32, A80). A chmod NEXT says to log a re-run that names
# the same chmod as a step 2 error, as the prompt does, since the prompt's "a failed run whose NEXT: you follow
# is not logged" read as covering it (A26). The person's for a refusal no chmod of the path fixes says so, not
# "though its mode allows it": a read-only volume refuses whatever its mode (A75). A manifest lost from a Mac
# that has synced (state_lost) is the person's, ahead of the owner's chown, which would not end its stop
# (round 24 ruling 7), and a folder where the manifest belongs goes aside with heartbeat.json, or the next
# run stops on that lost manifest (ruling 8: B7, B21, B86).
# Every re-run here is $RERUN_ARGS, a folder in double quotes as shown_arg gives it (round 16 T35; round
# 17 U57, U67, U87, U96: the exit-65 line kept %q's $ORIG_ARGS); it still names every folder, since this runs
# before the switch to $BASE_ARGS below.
# Whether one of the state stops config_failed judges holds, any of which init and add-source meet before they
# read the docs repo's remotes (cli._ensure_setup): then the error above is the state's, and no "governance:"
# line was printed for a remote the policy refuses (B13 round 25 D76).
state_stop_holds() {
	state_not_a_folder || state_misplaced || state_lost || state_owned_elsewhere || state_not_a_file ||
		state_side_not_a_file || [ -n "$(state_open_fix)" ]
}
# A purge queue or suppression list that also lost a purge is a stop that follows any config-step stop, named as step
# 1's tail names it, or the person meets it unwarned; the error above names only the first (B13 round 32 C607; round
# 33 ruling 86: C737, every NEXT that ends "once it is fixed", where only the misplaced branch asked). Sets SECOND,
# which goes inside the NEXT's status bracket, so it holds no bracket of its own (ruling 85: C736, the colon before
# GONE_FIX), and ONCE, "once both are fixed" when it names one. EXCLUDE: the list this stop itself is, by its
# misplaced_words role. An older build prints no word, and the words stay "once it is fixed". The two chmod NEXTs
# never ask: the agent's re-run reaches the status step, whose own NEXT names the list.
second_stop_words() { # EXCLUDE
	local lost=""
	SECOND="" ONCE="once it is fixed"
	lost="$(lost_hold_reader "$TOOL_PY" "$repo/src")" || true
	[ -n "$lost" ] || lost="$(lost_hold_reader "$TOOL_PY")" || true
	case ",$lost,:$1" in
	*:suppressed) ;;
	*,lost-suppressed,*:precord) SECOND=" and, on that same governance.suppressed line, a second FAIL that follows: the suppression list lost a purge the audit trail records, also the person's to fix" ;;
	*,lost-suppressed-mixed,*) SECOND=" and, on its governance.suppressed line, a second stop that follows: the suppression list lost what a purge suppressed, kept by the audit trail or purge-record.json, also the person's to fix" ;;
	*,lost-suppressed-trail,*) SECOND=" and, on its governance.suppressed line, a second stop that follows: the suppression list lost what a purge suppressed, kept by purge-record.json, also the person's to fix" ;;
	*,lost-suppressed,*) SECOND=" and, on its governance.suppressed line, a second stop that follows: the suppression list lost a purge the audit trail records, also the person's to fix" ;;
	esac
	local lead=" and, on its governance.purge_queue line, a second stop that follows:"
	[ -z "$SECOND" ] || lead="$SECOND, and, on its governance.purge_queue line in that same stop,"
	case ",$lost,:$1" in
	*:queue) ;;
	*,lost-queue-mixed,*) SECOND="$lead the purge queue lost a purge the audit trail or purge-record.json records, also the person's to fix" ;;
	*,lost-queue-trail,*) SECOND="$lead the purge queue lost a purge that purge-record.json keeps, also the person's to fix" ;;
	*,lost-queue,*) SECOND="$lead the purge queue lost a purge the audit trail records, also the person's to fix" ;;
	esac
	# a hold the hold list lost fails the same status step, and is that file's own stop when it stops first
	lead=" and, on its governance.hold line, a second stop that follows:"
	[ -z "$SECOND" ] || lead="$SECOND, and, on its governance.hold line in that same stop,"
	case ",$lost,:$1" in
	*:holds | *:record | *:governance) ;;
	*,lost-hold,*) SECOND="$lead the hold list lost a hold its records keep as set and not released, also the person's to fix" ;;
	esac
	# ruling 63: with governance/ gone, in step 1's folder words
	if [ "$1" != governance ] && folder_gone_words "$lost"; then
		SECOND=" and, on its $GONE_CHECK $GONE_LINE, a second stop that follows: agentsync's governance folder is missing $GONE_WHAT, also the person's to fix: $GONE_FIX"
	fi
	[ -z "$SECOND" ] || ONCE="once both are fixed"
}
config_failed() { # MESSAGE (the failed agentsync call's status is $?)
	local rc=$? once=""
	# a config this account cannot reach, first, for init and each add-source, whatever the exit (C3701), in
	# C2728's form: the person's fix, never a re-run of the same command
	if [ "${CONFIG_UNREACHABLE:-0}" -eq 1 ] && [ -z "$FAIL_NEXT" ]; then
		FAIL_NEXT="the config $CONFIG is in a folder this account cannot search (not checked: this account cannot reach it: Permission denied): opening that folder to this account, or setting AGENTSYNC_CONFIG to a config it can reach where the person starts their shell, is the person's, not a step for the agent, so show them the error and go on to the report; once it is fixed, the next run is: $SELF$RERUN_ARGS"
	fi
	if [ "$rc" -eq 78 ] && [ -z "$FAIL_NEXT" ]; then
		if [ -n "$(synced_count)" ]; then
			second_stop_words ""
			FAIL_NEXT="the config $CONFIG loads, but agentsync refuses a value in it or in policy.toml beside it (the configuration error above names the file; ~/.local/bin/agentsync status prints it again$SECOND): fixing it is the person's, not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
		elif [ "$CONFIG_STATE" != "created" ]; then
			FAIL_NEXT="the config $CONFIG does not load with this agentsync (the configuration error above; ~/.local/bin/agentsync status prints it again): fixing it is the person's, not a step for the agent, so show them the error and go on to the report; once it loads, the next run is: $SELF$RERUN_ARGS"
		fi
	fi
	# the docs repo first: init's ensure_repo runs before it makes the state folder or opens the manifest, and
	# after its not-a-file guard, which state_misplaced reads (B13 round 47 ruling 211, C3236)
	if [ "$rc" -eq 1 ] && [ -z "$FAIL_NEXT" ] && docs_not_a_folder && ! state_misplaced; then
		second_stop_words ""
		FAIL_NEXT="agentsync's docs repo, $DOCS_SHOWN, is not a folder (a file or something else is where it or a folder above it belongs; the error above names it, and ~/.local/bin/agentsync status prints it and its fix on its docs_repo.git line$SECOND): fixing it is the person's (keeping a copy, they move it aside), not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
	elif [ "$rc" -eq 1 ] && [ -z "$FAIL_NEXT" ] && state_not_a_folder; then
		second_stop_words ""
		FAIL_NEXT="agentsync's state folder is not a folder (a file or something else is where it or a folder above it belongs; the error above names it, and ~/.local/bin/agentsync status prints it on its state_dir line$SECOND): fixing it is the person's (they move it aside, keeping a copy), not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
	elif [ "$rc" -eq 1 ] && [ -z "$FAIL_NEXT" ] && state_misplaced && misplaced_words "$STATE_MISPLACED" "$STATE_MISPLACED_KIND"; then
		# init's not-a-file guard runs before it opens anything, so ahead of the lost manifest and the owner's
		# (B13 round 27 ruling 16)
		second_stop_words "$STATE_MISPLACED"
		FAIL_NEXT="$MISPLACED_NOUN $MISPLACED_IS (the error above names it; ~/.local/bin/agentsync status prints it and its fix on its $MISPLACED_CHECK line$SECOND): fixing it is the person's ($MISPLACED_FIX), not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
	elif [ "$rc" -eq 1 ] && [ -z "$FAIL_NEXT" ] && state_lost; then
		# a symlink to nothing in a folder a sync can write: named as one, the same fix (round 26 E19); a symlink
		# into a folder that is gone or refuses a write: the link goes first (round 25 D79: D-L1c); heartbeat.json
		# beside it there but unreadable: still lost, in lane B words (round 27 P111, ruling 17), beside the link
		# kind too (B13 round 28 ruling 21: I56: a link beside one was said to record earlier passes)
		local lwhat="" lfact="missing, though heartbeat.json beside it records earlier passes"
		local lfix="they restore the file from a copy they trust, or move heartbeat.json aside, keeping a copy, so the next sync starts a new manifest"
		# the link's fact first, then the manifest's in doctor's shape and words (B13 round 29 C154)
		[ -z "$STATE_LOST_DANGLING" ] || lwhat="a symlink to a file that does not exist; the manifest is "
		[ -z "$STATE_LOST_LINK" ] || {
			lwhat="a symlink into a folder that does not exist or refuses a write; the manifest is "
			lfix="they remove the link first; then $lfix"
		}
		[ -z "$lwhat" ] || lfact="missing, but heartbeat.json records earlier passes"
		[ -z "$STATE_LOST_UNREAD" ] || lfact="missing, and heartbeat.json beside it cannot be read, so earlier passes cannot be ruled out"
		if [ -n "$STATE_LOST_SHORT" ]; then # there, but too short: the damaged manifest's fix (lane B round 28 I92)
			lfix="keeping a copy, they restore it from a copy they trust, or move it aside and heartbeat.json with it, so the next sync starts a new manifest"
			lfact="empty or too short to be a manifest, though heartbeat.json beside it records earlier passes"
			[ -z "$STATE_LOST_UNREAD" ] || lfact="empty or too short to be a manifest, and heartbeat.json beside it cannot be read, so earlier passes cannot be ruled out"
		fi
		! round28_pending || lfix="$ROUND28_FIRST${lfix/they remove the link first; /they remove the link; }" # a round 28 hold record goes with heartbeat.json (C351); its lead says "first" once (B13 round 31 ruling 60: C543, lane B's words)
		second_stop_words ""
		FAIL_NEXT="agentsync's state file, manifest.sqlite, is $lwhat$lfact (the error above names it; ~/.local/bin/agentsync status prints it and its fix on its state_dir.manifest line$SECOND): fixing it is the person's ($lfix), not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
		# heartbeat.json this account's own at a mode that refuses it: its chmod leads, the agent's, as status's
		# NEXT leads with it (B13 round 28 ruling 21, lane B's I42); only a stop after it is the person's
		[ -z "$STATE_LOST_HBFIX" ] ||
			FAIL_NEXT="agentsync's state file, manifest.sqlite, is $lwhat$lfact (the error above names it; ~/.local/bin/agentsync status prints it and its fix on its state_dir.manifest line$SECOND): heartbeat.json's mode refuses this account (a mode, not damage), so the fix is the agent's first: run $STATE_LOST_HBFIX once, then re-run: $SELF$RERUN_ARGS; if the re-run stops on the lost manifest, fixing that is the person's ($lfix), not a step for the agent, so show them the error and go on to the report"
	elif [ "$rc" -eq 1 ] && state_owned_elsewhere; then
		second_stop_words ""
		FAIL_NEXT="agentsync's state file or its folder is owned by another account, so this one cannot open it (the error above names the file; ~/.local/bin/agentsync status prints the sudo chown that fixes it$SECOND): fixing its owner (a sudo chown, which the agent does not run) is the person's, not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
	elif [ "$rc" -eq 1 ] && [ -z "$FAIL_NEXT" ] && state_not_a_file; then
		second_stop_words ""
		FAIL_NEXT="agentsync's state file, manifest.sqlite, is a folder or something else that is not a file (the error above names it; ~/.local/bin/agentsync status prints it and its fix on its state_dir.manifest line$SECOND): fixing it is the person's (keeping a copy, they put the file back, or move the folder aside and heartbeat.json with it, so the next sync starts a new manifest$SHUT_OPEN), not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
	elif [ "$rc" -eq 1 ] && [ -z "$FAIL_NEXT" ] && state_side_not_a_file; then
		# which side and what is there, every one: init's error names the first (B13 round 27 P21, P119)
		side_words "$STATE_SIDE_BAD"
		second_stop_words ""
		if [ "$SIDE_N" -gt 1 ]; then
			once="once they are fixed"
			[ -z "$SECOND" ] || once="once all are fixed"
			FAIL_NEXT="$SIDE_NOUN $SIDE_IS (the error above names the first; ~/.local/bin/agentsync status prints each and its fix on its state_dir.files lines$SECOND): fixing them is the person's (keeping a copy, they move each aside$SHUT_OPEN), not a step for the agent, so show them the error and go on to the report; $once, the next run is: $SELF$RERUN_ARGS"
		else
			FAIL_NEXT="$SIDE_NOUN $SIDE_IS (the error above names it; ~/.local/bin/agentsync status prints it and its fix on its state_dir.files line$SECOND): fixing it is the person's (keeping a copy, they move it aside$SHUT_OPEN), not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
		fi
	elif [ "$rc" -eq 1 ] && [ -z "$FAIL_NEXT" ]; then
		local fix
		fix="$(state_open_fix)"
		case "$fix" in
		"chmod 700 "*) # the folder's mode hides its files' modes: status names their chmods once it is opened (Z81)
			FAIL_NEXT="agentsync's state folder or a file in it has a mode this account cannot open (a mode, not damage; the error above names it): the fix is the agent's: run $fix once, then, in the same pass, since that folder's mode hid its files' modes, run ~/.local/bin/agentsync status and each chmod 600 or chmod 700 that is the whole fix of one of its [FAIL] lines for a path in that folder (a fix that starts 'the person', even one that names a chmod 700 first, stays theirs), then re-run: $SELF$RERUN_ARGS; if the re-run names the same chmod again, show the person the error, log it as a step 2 error and go on to the report"
			;;
		"chmod 600 "*)
			FAIL_NEXT="agentsync's state folder or a file in it has a mode this account cannot open (a mode, not damage; the error above names it): the fix is the agent's: run $fix once, then re-run: $SELF$RERUN_ARGS; if the re-run names the same chmod again, show the person the error, log it as a step 2 error and go on to the report"
			;;
		refused)
			second_stop_words ""
			FAIL_NEXT="this account is refused agentsync's state folder or a file in it, and no change of that folder's or file's mode fixes that (an ACL, a folder above it this account cannot search, or a volume mounted read-only, whatever its mode; not damage; the error above names it, and ~/.local/bin/agentsync status prints the fix on its state_dir lines; a fix it names for a folder above it, even a chmod, is the person's$SECOND): fixing that is the person's, not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
			;;
		esac
	fi
	# a remote the policy refuses only after the state checks: init opens the state folder and the manifest before
	# it reads the remotes (cli._ensure_setup), so with both, the error above is the state's and no governance:
	# line was printed (B13 round 25 D76)
	if [ "$rc" -eq 1 ] && [ -z "$FAIL_NEXT" ] && [ "$(docs_remotes_refused)" -gt 0 ] 2>/dev/null; then
		second_stop_words ""
		once="once it is settled"
		[ -z "$SECOND" ] || once="once both are settled"
		FAIL_NEXT="the docs repo has a git remote the [governance] policy does not allow (the governance: line above; ~/.local/bin/agentsync status prints it again$SECOND): removing it or allowing it in [governance] is the person's, not a step for the agent, so show them the error and go on to the report; $once, the next run is: $SELF$RERUN_ARGS"
	fi
	if [ "$rc" -eq 65 ]; then
		second_stop_words ""
		FAIL_NEXT="agentsync's state file cannot be read (the error above, with its fix; ~/.local/bin/agentsync status prints it again$SECOND): fixing it is the person's, not a step for the agent, so show them the error and go on to the report; $ONCE, the next run is: $SELF$RERUN_ARGS"
	fi
	# a refused step 2 names its docs repo and inbox as a step 2 that ends well does: init and add-source make the
	# inbox before they refuse (cli._ensure_setup), and the setup prompt reads the folder the inbox: line names;
	# nothing when the config does not load, nor in a dry run (B13 round 43 ruling 170, C2463)
	config_folder_lines
	(exit "$rc") || fail "$@"
}
KEPT=0 # the folders synced before this step, and below the ones it added: both in its log line
# the config line's inbox field: inbox=not-read for an inbox this account could not read (C2808)
inbox_flag() {
	case "${INBOX_NOT_ADDED:-0}" in 0) ;; read) printf ' inbox=not-read' ;; *) printf ' inbox=not-added' ;; esac
}
[ "$CONFIG_STATE" = "created" ] || KEPT="$(synced_count)"
# add-source ends every call on two summary lines, "docs repo ..." and "sources: ..." (cli._ensure_setup).
# With several folders that block came once per folder (field reports 2026-10-06 and 2026-10-07: 16 source
# ids, twice). Call I of N keeps the "docs repo" line only as the first call, the one that can say "created"
# and count the first files written, and the "sources:" line only as the last, the one that lists every
# folder. The first call's "docs repo" line, and its "time machine:" lines, which come between the two, are
# held in the file HELD and printed directly above the last call's "sources:" line: printed where they came,
# they sat between the first and the second folder's lines and read as the first folder's result (B13 round 8
# J13). So is the "added inbox source" line, which the call that creates the inbox prints after its folder's
# block, from any call (B13 round 9 K7). Each line is appended (>>): the file starts empty, each call is an awk
# process of its own, and ">" would empty what an earlier call held. A failed call prints what is held before
# its error, as it was printed before, and the file is emptied
# once printed, so nothing comes twice. With one folder nothing is held or dropped. Every other line passes,
# stderr is not read, and the call's exit status is the pipeline's (pipefail). LC_ALL=C: a byte that is no
# character must not fail the filter. A call that prints "added source " wrote the folder's block, which the
# file MARK records, so a refusal after it is told apart from a call that wrote nothing (B13 round 17 U40).
add_source_filter() { # I N HELD MARK
	LC_ALL=C awk -v i="$1" -v n="$2" -v held="$3" -v mark="$4" '
		/^added source / { print "added" >> mark; close(mark) }
		n > 1 && /^added inbox source / { print >> held; next }
		n > 1 && (/^docs repo / || (/^time machine: / && i == 1)) { if (i == 1) print >> held; next }
		/^sources: / && i < n { next }
		/^sources: / && n > 1 {
			close(held)
			while ((getline l < held) > 0) print l
			close(held)
			printf "" > held
			close(held)
		}
		{ print }'
}
# init and add-source exit 78 for a config that loads (a bad [governance] value, a policy.toml beside it) only
# after add-source appended the folder's block (cli._ensure_setup runs after the write), which stays: the
# person's fix keeps it, and the re-run says "already configured". So a refusal after the block was written
# (the call printed "added source ", never read off the exit code alone: a config that never loads exits 78
# with nothing written) says the folder was added, not that add-source failed, and the step's log line counts
# the add (note=added-then-refused, with kept= and added= when the installed agentsync can count them), which
# the report reads as an add (B13 round 17 U40). Every later folder is not added: the loop stops at the first
# refusal, each would be refused the same way, and the re-run names them. The same holds for exit 1 after the
# block (a docs-repo remote [governance] does not allow: cli._ensure_setup's _refuse_remotes), and for any
# other failure after it: the mark, not the code, says the folder was added; the code and docs_remotes_refused
# only word the cause, and the log line carries the real code (B13 round 18 V47). The call's stderr is held in
# ERRF and printed once the pipeline ends, before the held lines and the error: printed as it came, its
# "configuration error:" line overtook the "added source" block, which awk's piped stdout holds in a buffer
# until it exits, so the error read as if the folder had not been added (B13 round 18 V26). add-source writes
# only short lines to stderr (an error, a governance: line), and no ticker, so holding them delays nothing.
if [ "${#FOLDERS[@]}" -gt 0 ]; then
	nth=0
	HELD=""
	[ "${#FOLDERS[@]}" -eq 1 ] || HELD="$(tmp_make)"
	MARK="$(tmp_make)"
	ERRF="$(tmp_make)"
	for f in "${FOLDERS[@]}"; do
		nth=$((nth + 1))
		: >"$MARK"
		: >"$ERRF"
		HELD_RC=0
		run "$AGENTSYNC" add-source "$f" --config "$CONFIG" </dev/null 2>"$ERRF" | add_source_filter "$nth" "${#FOLDERS[@]}" "$HELD" "$MARK" || HELD_RC=$?
		cat "$ERRF" >&2
		! inbox_not_added "$ERRF" || INBOX_NOT_ADDED=1
		! inbox_not_read "$ERRF" || INBOX_NOT_ADDED="read"
		: >"$ERRF" # printed: on_exit prints only what a signal kept from this line
		[ "$HELD_RC" -ne 0 ] || continue
		[ -z "$HELD" ] || { cat "$HELD" && rm -f "$HELD"; }
		WHY="agentsync add-source $f failed (see the error above)"
		if [ -s "$MARK" ]; then
			if [ "$HELD_RC" -eq 78 ]; then
				WHY="the folder $f was added to $CONFIG, but agentsync refuses the config (the configuration error just above)"
			elif [ "$HELD_RC" -eq 1 ] && ! state_stop_holds && [ "$(docs_remotes_refused)" -gt 0 ] 2>/dev/null; then
				WHY="the folder $f was added to $CONFIG, but the docs repo has a git remote [governance] does not allow (the governance: line above)"
			else
				WHY="the folder $f was added to $CONFIG, but agentsync add-source failed after adding it (see the error above)"
			fi
			left=$((${#FOLDERS[@]} - nth))
			[ "$left" -ne 1 ] || WHY="$WHY; the 1 folder after it was not added"
			[ "$left" -le 1 ] || WHY="$WHY; the $left folders after it were not added"
			NOW="$(synced_count)"
			kill "$TICKER" 2>/dev/null || true
			TICKER=""
			if [ -n "$KEPT" ] && [ -n "$NOW" ] && [ "$NOW" -gt "$KEPT" ]; then
				step_end failed "$HELD_RC" "added-then-refused kept=$KEPT added=$((NOW - KEPT))$(inbox_flag)"
			else
				step_end failed "$HELD_RC" "added-then-refused$(inbox_flag)"
			fi
		fi
		rm -f "$MARK" "$ERRF"
		# a call that refused before adding the folder closes the step itself when it saw the inbox warning, so
		# the failed config line keeps inbox=not-added; fail's own step_end is then a no-op (B13 round 44 C2701)
		[ "$HELD_RC" -eq 0 ] || [ -z "$(inbox_flag)" ] || step_end failed "$HELD_RC" "failed$(inbox_flag)"
		(exit "$HELD_RC") || config_failed "$WHY"
	done
	[ -z "$HELD" ] || rm -f "$HELD"
	rm -f "$MARK" "$ERRF"
	RERUN_ARGS="$BASE_ARGS" # every add-source that failed stopped the run: each folder is in the config now
else
	ERRF="$(tmp_make)"
	INIT_RC=0
	run "$AGENTSYNC" init --config "$CONFIG" </dev/null 2>"$ERRF" || INIT_RC=$?
	cat "$ERRF" >&2
	! inbox_not_added "$ERRF" || INBOX_NOT_ADDED=1
	! inbox_not_read "$ERRF" || INBOX_NOT_ADDED="read"
	rm -f "$ERRF"
	ERRF=""
	[ "$INIT_RC" -eq 0 ] || [ -z "$(inbox_flag)" ] || step_end failed "$INIT_RC" "failed$(inbox_flag)" # C2701, as above
	(exit "$INIT_RC") || config_failed "agentsync init failed (see the error above)"
	# what became of the inbox is init's own line to say (`added inbox source ...`, `inbox: not added: ...`,
	# `inbox: <path> is source ...`): this line claimed `(inbox ensured)` after `inbox: not added` (B13 round 42
	# ruling 151, C2207)
	[ "$CONFIG_STATE" = "created" ] || say "config: $CONFIG exists"
fi
# What became of the folder choice, as counts: a re-run with no --source-local keeps what the person chose
# before, and one with it adds only the folders not yet there. One line for the reader, and two fields on
# the step's log line for the setup report; and inbox=not-added when init or add-source printed `inbox: not
# added` or `inbox: <path> is source ..., not an inbox source` (inbox_not_added), so install.log carries it
# (B13 round 42 ruling 151, C2207; round 43 C2440); a refused or failed init or add-source that saw the warning
# ends its failed config line with it as well, closing its own step before config_failed (B13 round 44 C2701).
FOLDER_COUNTS=""
NOW="$(synced_count)"
kill "$TICKER" 2>/dev/null || true
TICKER=""
if [ -n "$KEPT" ] && [ -n "$NOW" ] && [ "$NOW" -ge "$KEPT" ]; then
	ADDED=$((NOW - KEPT))
	FOLDER_COUNTS=" kept=$KEPT added=$ADDED"
	if [ "$KEPT" -gt 0 ] && [ "$ADDED" -eq 0 ]; then
		say "folders: kept the $KEPT already synced (none added)"
	elif [ "$KEPT" -gt 0 ]; then
		say "folders: $ADDED added to the $KEPT already synced"
	elif [ "$ADDED" -gt 0 ]; then
		say "folders: $ADDED added (none was synced before)"
	fi
fi
config_folder_lines
case "${INBOX_NOT_ADDED:-0}" in # the config line's inbox field, as inbox_flag gives it (C2808)
0) ;;
read) FOLDER_COUNTS="$FOLDER_COUNTS inbox=not-read" ;;
*) FOLDER_COUNTS="$FOLDER_COUNTS inbox=not-added" ;;
esac
if [ "$CONFIG_STATE" = "created" ]; then
	step_end "done" 0 "created$FOLDER_COUNTS"
elif [ "${#FOLDERS[@]}" -gt 0 ]; then
	step_end "done" 0 "add-source$FOLDER_COUNTS"
else
	step_end "done" 0 "exists$FOLDER_COUNTS"
fi
# Sources other than the inbox: init and add-source always add the inbox (KISS K05), so a config holding only
# the inbox still has no folder to sync and gets "choose a folder to sync". Counted with tomllib through the
# installed agentsync's interpreter (stdlib alone, so an older build answers too), as the report's
# config.sources counts them: every spelling of the header and the kind key, paused and retired sources counted
# (state-blind, as C2601 has it); the line reader only when that fails (B13 round 45 ruling 188, C2934). The
# kind stripped as config._str strips it before SourceKind reads it, so `kind = " inbox "` is the inbox in both
# readers (B13 round 46 ruling 199, C3087 with C3105): str.strip itself in the interpreter; py_strip in the line
# reader, SOURCE_TABLES_AWK, which held_sources_clause reads through too and which reads every spelling of the
# header and of the kind key tomllib reads (B13 round 47 C3305 with C3323 and C3249).
non_inbox_sources() { # $1: sources.toml; prints the number of [[source]] tables whose kind is not "inbox"
	local n
	if [ -x "$TOOL_PY" ]; then
		n="$(with_timeout 10 "$TOOL_PY" -I -c 'import sys, tomllib
with open(sys.argv[1], "rb") as f:
    d = tomllib.load(f)
s = d.get("source", [])
print(sum(1 for t in s if isinstance(t, dict) and not (isinstance(t.get("kind"), str) and t["kind"].strip() == "inbox")) if isinstance(s, list) else 0)' "$1" 2>/dev/null)" || n=""
		case "$n" in '' | *[!0-9]*) ;; *)
			printf '%s\n' "$n"
			return 0
			;;
		esac
	fi
	PY_SPACE_ERE="$PY_SPACE_ERE" LC_ALL=C awk "$SOURCE_TABLES_AWK"'
		function src_table(kind, id, state, path) { if (kind != "inbox") n++ }
		END { print n + 0 }
	' "$1" 2>/dev/null || echo 0
}
# The sources other than the inbox whose state is paused or retired, as "; not live: <id> (<state>) at <path>, ...:
# setting a folder to live is the person's own edit of sources.toml, never the agent's" (setup_report.NOT_LIVE_CLAUSE;
# never "not a step for the agent", the prompt's key for a stop whose fix is the person's), in config order, kind
# and state stripped as config._str strips them; nothing when there is none. A bare run's no-folder NEXT says it,
# so the person learns why a configured folder is not synced and the agent never sets one live itself (B13 round 46
# C3003). Read as non_inbox_sources reads: the installed interpreter's tomllib, else the line reader. A local
# folder's item names its path as load_config holds it, canonical_source_root of the expanded path (the path
# expanded alone on a build without it, and in the line reader), escaped as list_plain escapes a row, so no raw
# newline reaches a NEXT and the agent can match it to step 1's marked row; setup_report._install_sh_said_no_folder
# builds the same items (B13 round 47 C3332). Each reader prints one "<id> (<state>)[US<path>]" record a line, a
# newline in the path as RS, and one awk joins them.
held_sources_clause() { # $1: sources.toml
	local l=""
	[ -f "$1" ] || return 0
	if [ -x "$TOOL_PY" ]; then
		l="$(with_timeout 10 "$TOOL_PY" -I -c 'import sys, tomllib
from pathlib import Path
try:
    from agentsync.config import canonical_source_root
except ImportError:  # an older build: the path expanded alone
    def canonical_source_root(path):
        return path
with open(sys.argv[1], "rb") as f:
    d = tomllib.load(f)
s = d.get("source", [])
def w(v):
    return v.strip() if isinstance(v, str) else ""
o = []
for t in s if isinstance(s, list) else []:
    if isinstance(t, dict) and w(t.get("kind")) != "inbox" and w(t.get("state")) in ("paused", "retired") and w(t.get("id")):
        item = w(t.get("id")) + " (" + w(t.get("state")) + ")"
        pv = t.get("path")  # its end as written, a leading blank dropped, as config._path_str reads it (C3333)
        pv = pv.lstrip() if isinstance(pv, str) and pv.strip() else ""
        if w(t.get("kind")) == "local" and pv:
            p = Path(pv).expanduser()
            p = p if p.is_absolute() else Path.cwd() / p
            item += "\x1f" + str(canonical_source_root(p)).replace("\n", "\x1e")
        o.append(item)
sys.stdout.buffer.write("\n".join(o).encode("utf-8", "surrogateescape"))' "$1" 2>/dev/null)" || l="-"
	else
		l="-"
	fi
	if [ "$l" = "-" ]; then
		l="$(HOME="$HOME" PY_SPACE_ERE="$PY_SPACE_ERE" LC_ALL=C awk "$SOURCE_TABLES_AWK"'
			function home(s) {
				if (s == "~") return ENVIRON["HOME"]
				if (substr(s, 1, 2) == "~/") s = ENVIRON["HOME"] substr(s, 2)
				else if (substr(s, 1, 1) != "/") s = ENVIRON["PWD"] "/" s
				while (length(s) > 1 && substr(s, length(s)) == "/") s = substr(s, 1, length(s) - 1)
				return s
			}
			function src_table(kind, id, state, path) {
				if (kind != "inbox" && id != "" && (state == "paused" || state == "retired"))
					o = o (o == "" ? "" : "\n") id " (" state ")" ((kind == "local" && path != "") ? "\037" home(path) : "")
				# a value written across lines, which only the interpreter reads (C3460): said, never skipped
				else if (src_unread && kind != "inbox")
					o = o (o == "" ? "" : "\n") (id != "" ? id : "a [[source]] table") " (its state not read without the installed interpreter)"
			}
			END { printf "%s", o }' "$1" 2>/dev/null)" || l=""
	fi
	[ -n "$l" ] || return 0
	# the items joined, each path escaped as list_plain escapes it (LIST_ESC_AWK, no mark)
	l="$(printf '%s\n' "$l" | LC_ALL=C awk -v mark="" "$LIST_ESC_AWK"'{
		k = index($0, "\037")
		o = o (NR > 1 ? ", " : "") (k ? substr($0, 1, k - 1) " at " shown(substr($0, k + 1)) : $0)
	} END { printf "%s", o }')"
	[ -z "$l" ] || printf '; not live: %s: setting a folder to live is the person%ss own edit of sources.toml, never the agent%ss' "$l" "'" "'"
}
HAVE_SOURCES=0
if [ "${#FOLDERS[@]}" -gt 0 ] || [ "$(non_inbox_sources "$CONFIG")" -gt 0 ]; then
	HAVE_SOURCES=1
fi

# The sync app named in macOS's prompt ("... files managed by OneDrive"), from the folders being synced.
provider_of_paths() { # stdin: paths; the first CloudStorage provider folder's name up to its "-"
	local cs="$HOME/Library/CloudStorage" f
	while IFS= read -r f; do
		case "$f" in
		\~/*) f="$HOME/${f#\~/}" ;;
		esac
		case "$f" in
		"$cs"/*)
			f="${f#"$cs"/}"
			f="${f%%/*}"
			printf '%s' "${f%%-*}"
			return 0
			;;
		esac
	done
}
provider_name() {
	local p f
	p="$({
		for f in ${FOLDERS[@]+"${FOLDERS[@]}"}; do printf '%s\n' "$f"; done
		sed -n 's/^[[:space:]]*path[[:space:]]*=[[:space:]]*"\(.*\)".*/\1/p' "$CONFIG" 2>/dev/null || true
	} | provider_of_paths)"
	case "$p" in
	'' | OneDrive | SharedLibraries) printf 'OneDrive' ;;
	GoogleDrive) printf 'Google Drive' ;;
	*) printf '%s' "$p" ;;
	esac
}
action_once() {
	[ "$ACTION_SHOWN" -eq 0 ] || return 0
	ACTION_SHOWN=1
	say "ACTION: macOS is asking whether agentsync-launcher may access files managed by $(provider_name). Click Allow."
}

# ------------------------------------------------------------------------------------------------ 5. status
# The [FAIL] lines of status output $1 that stop the run: all but the launcher's own TCC_PENDING (a
# "tcc.<source>" check, which the wait asks the Allow for). A listing macOS holds for an Allow click in this
# terminal is a source.<id>.listable [FAIL], so it stops the run (field N8b).
blocking_fails() {
	grep '^\[FAIL' "$1" 2>/dev/null | grep -Ev '^\[FAIL\] tcc\.[^ ]+ +— TCC_PENDING: ' || true
}
# Whether status output $1 has [FAIL] lines that stop the run and every one is the person's to fix: a [[source]]
# path or sentinel, a folder renamed back or synced in its app, or a sign-in (ops/doctor.py's source checks and
# _missing_source_fix, read by the first words of their fix). A provider folder's fix starts with its path: one
# missing, or a SharePoint library there but empty beside its organization's OneDrive folder (B13 round 13 O52;
# round 14 Q45, Q54, Q63); Rosetta to install, or the native pandoc copy the operator installed (the pandoc
# check's fixes, B13 round 15 S47, S53); a deleted [[source]] block to put back (config.vanished_sources,
# round 15 S7), or a fix that starts "the person ": a [policy] or [governance] value or a state file that
# cannot be read (round 16 T2, T9, T12); a fix that starts with a [convert] pandoc_path edit, the configured or
# not-absolute pandoc's (round 17 U79, U80; the bundled pandoc's starts with the agent's install.sh re-run and
# stays the agent's). A re-run fails the same way and an edit would
# choose a folder for them, so the NEXT names the owner, as the config error's does (B13 round 13 O11, O30). Any
# other [FAIL] keeps "fix the [FAIL] lines": a check that ran out of time is fixed by the re-run its fix names,
# and a listing held for an Allow click by that click.
PERSON_FIX_RE=' \(fix: (fix path in \[\[source\]\]|point \[\[source\]\] |set path in the \[\[source\]\] |restore |sign in to |/.* is (missing|empty) while (OneDrive-|another )|put the \[\[source\]\] block back |the person |Rosetta is yours to install|the native pandoc copy at |set \[convert\] pandoc_path |check or replace the pandoc at \[convert\] pandoc_path )'
persons_fails() {
	local b
	b="$(blocking_fails "$1")"
	[ -n "$b" ] && ! printf '%s\n' "$b" | LC_ALL=C grep -Ev "$PERSON_FIX_RE" >/dev/null
}
# Whether the one [FAIL] line of status output $1 that stops the run is the check of the lock, heartbeat or
# governance file that is not a file state_misplaced finds (its words set, as config_failed sets them): on the
# --source-local path add-source opens past it, so status, not init, stops on it, and the NEXT was the generic
# list of the person's while the config step's names the file and its fix (B13 round 28 I36). Never with any
# other blocking [FAIL] beside it, whose own mention the generic list keeps.
misplaced_only() {
	local b
	b="$(blocking_fails "$1")"
	[ -n "$b" ] && [ "$(printf '%s\n' "$b" | LC_ALL=C grep -c '^')" -eq 1 ] || return 1
	state_misplaced && misplaced_words "$STATE_MISPLACED" "$STATE_MISPLACED_KIND" || return 1
	case "$b" in "[FAIL] $MISPLACED_CHECK "*) return 0 ;; esac
	return 1
}
misplaced_status_next() { # TAIL: the status step's NEXT for it, ending on TAIL
	next="$MISPLACED_NOUN $MISPLACED_IS (the [FAIL] $MISPLACED_CHECK line above names it and its fix; ~/.local/bin/agentsync status prints it again): fixing it is the person's ($MISPLACED_FIX), not a step for the agent, so show them those lines and go on to the report; once it is fixed, $1"
}
# The chmods the [FAIL] lines of status output $1 that stop the run name, when every one of those lines is a
# check of agentsync's state (state_dir and its parts, lock, heartbeat, governance.*) whose fix is one chmod 600
# or chmod 700 of paths in its state folder, as doctor.state_path_fix gives this account's own: one command, the
# folders' chmod 700 first, then one chmod 600 of every file. Empty when any other [FAIL] stops the run, a fix
# is more than that one chmod or names a path outside the state folder (a source folder's chmod u+rx, the docs
# repo's chmod -R go-rwx then a git config), or the installed build cannot say. The lock, the heartbeat, a
# governance file and a -wal or -shm stop step 2 here, past the config step, and their chmod got "fix the [FAIL]
# lines above", while the prompt granted it only on a NEXT or a state_dir line (B13 round 22 Z8, Z36, Z59). A
# mode too open (state_dir's 0755, a file others can read) is doctor's chmod too, and the words say so; a path on
# a volume mounted read-only is no chmod's (the lane's review), nor a chmod 700 of a file or a chmod 600 of a
# folder (round 23 A32). Read
# by the agentsync step 2 installed (-I), each path resolved against its config's state folder; the lines are
# its argument, since with_timeout's background job reads no stdin.
state_chmods() { # STATUS_OUTPUT
	state_chmods_of "$(blocking_fails "$1")"
}
state_chmods_of() { # LINES: the blocking [FAIL] lines to read
	local b="$1"
	[ -n "$b" ] && [ "$DRY_RUN" -eq 0 ] && [ -x "$TOOL_PY" ] && [ -f "$CONFIG" ] || return 0
	with_timeout 10 "$TOOL_PY" -I -c '
import os, re, shlex, sys
from pathlib import Path
from agentsync.config import load_config
from agentsync.ops.doctor import _shell_path
from agentsync.paths import expand

db = expand(load_config(Path(sys.argv[1])).state_paths.db)
root = os.path.realpath(db.parent)
line = re.compile(
    "^\\[FAIL\\] (state_dir(\\.[a-z_]+)?|lock|heartbeat|governance\\.[a-z_]+) +— .* \\(fix: (chmod [^;&|()<>\\x24\\x60]+)\\)$"
)
want = {"700": [], "600": []}
for text in sys.argv[2].splitlines():
    m = line.match(text)
    if not m:
        sys.exit(0)
    words = shlex.split(m.group(3))
    if len(words) < 3 or words[1] not in want:
        sys.exit(0)
    for word in words[2:]:
        path = os.path.expanduser(word)
        real = os.path.realpath(path)
        if not os.path.isabs(path) or not (real == root or real.startswith(root + os.sep)):
            sys.exit(0)
        try:
            if os.statvfs(real if os.path.lexists(real) else root).f_flag & os.ST_RDONLY:  # a read-only volume: for the person (Z79)
                sys.exit(0)
        except (OSError, AttributeError):
            pass
        # a chmod of the wrong kind of path (700 of a file, 600 of a folder) is no fix (round 23 A32)
        if os.path.lexists(real) and os.path.isdir(real) != (words[1] == "700"):
            sys.exit(0)
        if path not in want[words[1]]:
            want[words[1]].append(path)
runs = ["chmod %s %s" % (mode, " ".join(_shell_path(p) for p in want[mode])) for mode in ("700", "600") if want[mode]]
print(" && ".join(runs))
' "$CONFIG" "$b" 2>/dev/null | head -n 1 || true
}
# The chmods of a mix (B13 round 34 C808): every blocking [FAIL] line of status output $1 is either the person's
# (persons_fails' own pattern, PERSON_FIX_RE) or one state_chmods takes, each group holding one at least, so the
# NEXT names the chmod first and the person's lines after it; empty when any line is in neither group (a check that
# ran out of time, a listing held for an Allow click, the bundled pandoc's re-run, an unknown fix), which keeps
# "fix the [FAIL] lines above". Only the chmod group goes to state_chmods' reader, which still prints nothing on a
# line it does not take.
mixed_chmods() { # STATUS_OUTPUT
	local b rest
	b="$(blocking_fails "$1")"
	[ -n "$b" ] && printf '%s\n' "$b" | LC_ALL=C grep -Eq "$PERSON_FIX_RE" || return 0
	rest=$(printf '%s\n' "$b" | LC_ALL=C grep -Ev "$PERSON_FIX_RE" || true) # an assignment: no outer quotes needed
	[ -n "$rest" ] || return 0
	state_chmods_of "$rest"
}
STATE_CHMODS="agentsync's state folder or a file in it (the manifest, its -wal or -shm, the lock, the heartbeat, a governance file or another file there) has a mode that is wrong for it, one this account cannot open or one others can read (a mode, not damage; the [FAIL] lines above name it): the fix is the agent's: run"
PERSONS_FAILS="the [FAIL] lines above are the person's to fix (each names its fix: a folder or file to put back or sync, a [[source]] path, a [[source]] block to put back, a [policy] or [governance] value, a docs-repo remote to remove or allow, a docs-repo path that is not a folder or cannot be created, a state file that is damaged, missing after earlier syncs, another account's or not a file, a hold the hold list lost, a purge queue or suppression list that lost a purge the audit trail or purge-record.json records, a state folder that is not a folder, or a state file or folder that an ACL, a privacy setting, a folder above it or a read-only volume refuses, a sign-in, a [convert] pandoc_path, Rosetta to install or a native pandoc copy), not a step for the agent, so show them those lines and go on to the report; once fixed"
# The pandoc status is about to check: [convert] pandoc_path, else the one the converters run, the native
# arm64 copy when the operator installed one and the one bundled with the tool otherwise (the rule of
# ops/doctor.py's pandoc check, B13 round 14 Q60), read by the tool step 2 installed. A tool older than
# that rule has no resolved_pandoc, and its status checks the bundled one, which is then the one named.
# The resolver reads the wheel's RECORD and runs nothing. Empty when it cannot say (no interpreter, a
# config that does not load, a bundled pandoc that is missing): status then reports that. -I: see the OCR
# helper above.
status_pandoc() {
	[ -x "$TOOL_PY" ] && [ -f "$CONFIG" ] || return 0
	with_timeout 20 "$TOOL_PY" -I -c '
import sys
from pathlib import Path
from agentsync.config import load_config

pandoc = load_config(Path(sys.argv[1])).convert.pandoc_path
if pandoc is None:
    try:
        from agentsync.convert.pandoc import resolved_pandoc
        from agentsync.errors import ConversionError
    except ImportError:
        import pypandoc

        pandoc = Path(pypandoc.__file__).parent / "files" / "pandoc"
    else:
        try:
            pandoc = resolved_pandoc(None)[0]
        except ConversionError:
            sys.exit(0)
print(pandoc)
' "$CONFIG" 2>/dev/null || true
}
# Start that pandoc once before status does (see step 5 in the header): its first start after an install can
# take longer than the 60 s status gives it, and this wait is the installer's own, with progress lines. At
# most $PANDOC_START_SECONDS, the time a conversion gives pandoc; past that it is stopped and status says
# what it finds. Never fails the run: a pandoc that is missing or broken is the check's to report, with its
# fix. Quiet when the start takes under half a progress interval, which every start but the first does; one
# silent for longer ends with its "started after" line, so the status wait's first line comes a full interval
# later and shows a real count, not "status: still running, 1s" after 14 s of silence (B13 round 20 X36). Its
# clock is $PROGRESS_SINCE (see with_progress): the status wait after it goes on counting from this function's
# last line, or from its start when it printed none, the time status_pandoc took included.
PANDOC_START_SECONDS=300
start_pandoc_once() {
	local pandoc pid wd t0=$SECONDS since rc=0 shown=0 half
	PROGRESS_SINCE=$SECONDS
	pandoc="$(status_pandoc)"
	[ -n "$pandoc" ] && [ -x "$pandoc" ] || return 0
	since=$PROGRESS_SINCE
	"$pandoc" --version </dev/null >/dev/null 2>&1 &
	pid=$!
	# No poll: this shell waits on pandoc and goes on the moment it ends, while two children wait on their own
	# sleeps (an external sleep a poll was five forks a second for up to 300 s; B13 round 14 Q40, as with_progress
	# and with_timeout since load root cause 2026-10-17 X11). The lines are with_progress's ticker; it exits 3
	# when it printed one. The limit is with_timeout's watchdog. on_exit ends both (WAIT_TICKER, WAIT_WATCHDOG).
	# A failed kill in the ticker's trap (its sleep already reaped) is no error under set -e, which exited 1
	# and lost "pandoc: started after" (B13 round 16 T41, T79, the Q40 CI flake); and the ticker ends when
	# pandoc does, so a TERM bash 3.2 dropped leaves no ticker printing for ever (T80).
	(
		s="" turned=0 last=$since said=0
		trap 'kill "$s" 2>/dev/null || :; exit $((said ? 3 : 0))' TERM
		while kill -0 "$pid" 2>/dev/null; do
			if [ $((SECONDS - last)) -ge "$PROGRESS_EVERY" ]; then
				last=$SECONDS said=1
				# one text true of every run: a run stopped in this wait meets the same cold copy unreinstalled, and a
				# later start took 110 s at load 600 (B13 round 15 S17)
				say "pandoc: still running, $((SECONDS - t0))s (a new copy's first start can take a minute, and any start can on a busy Mac)"
			fi
			n=$SECONDS
			w=0.2
			[ "$turned" -eq 0 ] || [ $((last + PROGRESS_EVERY - n)) -lt 2 ] || w="$((last + PROGRESS_EVERY - n - 1)).8"
			sleep "$w" >/dev/null 2>&1 &
			s=$!
			wait "$s"
			s="" # reaped: the trap must not kill a pid the system may have given another process
			[ "$SECONDS" -eq "$n" ] || turned=1
		done
		exit $((said ? 3 : 0))
	) &
	WAIT_TICKER=$!
	watchdog "$PANDOC_START_SECONDS" "$pid" >/dev/null 2>&1 &
	wd=$!
	WAIT_WATCHDOG=$wd
	wait "$pid" 2>/dev/null || rc=$?
	kill "$WAIT_TICKER" "$wd" 2>/dev/null || true
	wait "$wd" 2>/dev/null || [ $? -ne 3 ] || rc=143 # its limit fired, as in with_timeout (C1494)
	wait "$WAIT_TICKER" 2>/dev/null || [ $? -ne 3 ] || shown=1
	WAIT_TICKER="" WAIT_WATCHDOG=""
	if [ "$rc" -ne 0 ] && [ $((SECONDS - t0)) -ge "$PANDOC_START_SECONDS" ]; then
		PROGRESS_SINCE=$SECONDS
		say "pandoc: no answer after ${PANDOC_START_SECONDS}s; status checks it next"
		return 0
	fi
	half=$((PROGRESS_EVERY / 2))
	[ "$half" -ge 1 ] || half=1
	[ "$shown" -eq 1 ] || [ $((SECONDS - since)) -ge "$half" ] || return 0
	PROGRESS_SINCE=$SECONDS
	say "pandoc: started after $((SECONDS - t0))s"
}
# The pipeline's status is status's. The limit is on agentsync, not on this function: a kill of the
# function's shell would leave agentsync running and writing the log.
status_run() { with_timeout "$STATUS_LIMIT" "$AGENTSYNC" status --config "$CONFIG" | tee "$DOCTOR_LOG"; }
step_start status
DOCTOR_RC=0
DOCTOR_TIMEOUT=0 # 1: status stopped at STATUS_LIMIT
DOCTOR_TCC_ONLY=0 # every [FAIL] line is the launcher's TCC_PENDING: not a stop; the wait (step 8) asks for the Allow when GO=1
if [ "$DRY_RUN" -eq 1 ]; then
	run "$AGENTSYNC" status --config "$CONFIG"
	step_end "done"
else
	DOCTOR_LOG="$(tmp_make)"
	# With --confirm-install-agent and a source, step 7 installs the LaunchAgents: status's launchd.* lines say
	# so instead of naming `agentsync install-agent` (a second instruction next to NEXT:). This step only: the
	# report written at the exit describes what is installed by then. Under AGENTSYNC_NO_NEXT_HINT=1 status
	# prints no NEXT, detail or policy lines (no label names in install.out).
	if [ "$INSTALL_AGENT" -eq 1 ] && [ "$HAVE_SOURCES" -eq 1 ]; then
		export AGENTSYNC_AGENT_STEP_PENDING=1
	fi
	start_pandoc_once
	# With progress lines, like the first sync: status can wait two minutes on one folder macOS holds for a
	# click, and it prints its lines only at its end.
	status_t0=$SECONDS
	with_progress "status" status_run || DOCTOR_RC=$?
	unset AGENTSYNC_AGENT_STEP_PENDING
	! at_limit "$DOCTOR_RC" "$status_t0" "$STATUS_LIMIT" || DOCTOR_TIMEOUT=1
	if [ "$DOCTOR_TIMEOUT" -eq 0 ] && [ "$DOCTOR_RC" -ne 0 ] && grep -q '^\[FAIL' "$DOCTOR_LOG" && [ -z "$(blocking_fails "$DOCTOR_LOG")" ]; then
		DOCTOR_TCC_ONLY=1
	fi
	if [ "$DOCTOR_TIMEOUT" -eq 1 ]; then
		step_end failed "$DOCTOR_RC" timeout
		limit_line status "$STATUS_LIMIT"
		LAST_ERROR="agentsync status stopped at its limit of ${STATUS_LIMIT}s"
	elif [ "$DOCTOR_TCC_ONLY" -eq 1 ]; then
		step_end "done" "$DOCTOR_RC" tcc-pending
	else
		# fail-lines only when status printed one; a status that exited non-zero with none (a traceback, a
		# config or lock error) is status-error, which still blocks the sync (B13 round 14 Q50)
		status_note=""
		if [ "$DOCTOR_RC" -ne 0 ] && grep -q '^\[FAIL' "$DOCTOR_LOG"; then
			status_note="fail-lines"
		elif [ "$DOCTOR_RC" -ne 0 ]; then
			status_note="status-error"
		fi
		step_end "done" "$DOCTOR_RC" "$status_note"
	fi
fi
DOCTOR_BLOCKS=0
if [ "$DOCTOR_RC" -ne 0 ] && [ "$DOCTOR_TCC_ONLY" -eq 0 ]; then
	DOCTOR_BLOCKS=1
fi

# ------------------------------------------------------------------------------------------------ 6. first sync
# Step 6 runs with a folder to sync and a status with no [FAIL] that stops it (SYNC_GO, KISS K02); steps 7-8
# also need --confirm-install-agent (GO). A dry run prints them all.
SYNC_GO=0
SYNC_SKIP_NOTE=""
if [ "$DRY_RUN" -eq 1 ]; then
	SYNC_GO=1
elif [ "$HAVE_SOURCES" -eq 0 ]; then
	SYNC_SKIP_NOTE="no-sources"
elif [ "$DOCTOR_BLOCKS" -eq 1 ]; then
	SYNC_SKIP_NOTE="status-failed"
else
	SYNC_GO=1
fi
GO=0
SKIP_NOTE="not-requested"
if [ "$INSTALL_AGENT" -eq 1 ]; then
	if [ "$SYNC_GO" -eq 1 ]; then
		GO=1
	else
		SKIP_NOTE="$SYNC_SKIP_NOTE"
		[ "$DOCTOR_BLOCKS" -eq 0 ] || warn "not installing the LaunchAgents: agentsync status reported failures"
	fi
fi
[ "$DOCTOR_TCC_ONLY" -eq 0 ] || [ "$GO" -eq 0 ] || action_once

# The first sync downloads nothing (--materialise-budget 0): the files already on this Mac are converted, and
# the one install command is not bounded by the folders' size; each later sync downloads and converts the
# online-only files it deferred.
FIRST_SYNC=(sync --once --materialise-budget 0)
FIRST_SYNC_NOTE=""
# What this step's lines call it: on a Mac whose sources.toml already existed it is one more sync, not the
# first. The install.log step stays "first-sync" either way (setup-report reads that name).
SYNC_LABEL="first sync"
[ "$CONFIG_STATE" = "created" ] || SYNC_LABEL="sync"
SYNC_SUMMARY_RE='converted [0-9]+, deferred [0-9]+ online-only'
# stderr as it comes. AGENTSYNC_QUIET_LOCK_WAIT=1: this step prints its own ticker, and its own wait line when its
# lock probe found the lock busy, so agentsync sends every lock-wait beat to DEBUG, the first too (B13 round 16
# T33), and leaves its skip WARNING to the stderr line beside it (B13 round 7 H31). AGENTSYNC_LOCK_WAIT_ANNOUNCED
# says whether the probe saw the lock busy: when it did not (a sync took the lock after the probe), agentsync says
# the wait once, as a plain line, and marks stdout so the note below books it (B13 round 17 U68). An older
# agentsync ignores both. The sync's own stderr goes out through fd 3, and the group's 2>/dev/null takes only
# bash's own job line for a child a signal killed ("line N: <pid> Killed: 9 <the command unexpanded>"), which
# reached install.out and both reports; SYNC_RC keeps 137 or 143 (B13 round 30 C320). It runs under
# with_timeout, which kills only the pid it started: exec makes that pid agentsync's, so the limit stops the sync.
first_sync_run() {
	{ AGENTSYNC_QUIET_LOCK_WAIT=1 AGENTSYNC_LOCK_WAIT_ANNOUNCED="$SYNC_LOCK_BUSY" \
		exec "$AGENTSYNC" "${FIRST_SYNC[@]}" --config "$CONFIG" >"$SYNC_OUT" 2>&3 3>&-; } 3>&2 2>/dev/null
}
# What the first sync printed: its "converted N, deferred M online-only" line(s) after a success, else all of
# it (a failure's detail, or an agentsync that prints no such line).
show_first_sync() { # RC
	local summary
	summary="$(grep -E "$SYNC_SUMMARY_RE" "$SYNC_OUT" 2>/dev/null || true)"
	if [ "$1" -eq 0 ] && [ -n "$summary" ]; then
		# the note a sync that starts a new manifest prints before its run line (cli, B13 round 24 B37, which made
		# the recovery WARNINGs on stderr DEBUG lines, so the note is the one sign): shown before the summary, in
		# the CLI's order, and never fed to the awk below (B13 round 25 D42: the re-run ruling 8's words lead to
		# starts that manifest at this step, and the note was dropped)
		LC_ALL=C grep -E '^[[:space:]]*note: a new manifest was started over ' "$SYNC_OUT" 2>/dev/null |
			LC_ALL=C sed "s/^[[:space:]]*/$SYNC_LABEL: /" || true
		printf '%s\n' "$summary" | sed "s/^[[:space:]]*/$SYNC_LABEL: /"
		[ -n "$FIRST_SYNC_NOTE" ] || FIRST_SYNC_NOTE="$(printf '%s\n' "$summary" | awk '
			{ for (i = 1; i < NF; i++) { if ($i == "converted") c += $(i + 1); if ($i == "deferred") d += $(i + 1)
				if (($i == "again" && $(i - 1) == "read") || ($i == "read" && $(i - 1) == "first")) r += $(i + 1)
				# and the first reads among them: the all-first head, or "(F of them a first read", once
				# "F of them read for the first time" (B13 round 12 N35); never "K of them withheld"
				if ($i == "read" && $(i - 1) == "first") f += $(i + 1)
				if ($i == "of" && $(i + 1) == "them" && (($(i + 2) == "a" && $(i + 3) == "first") ||
					($(i + 2) == "read" && $(i + 3) == "for"))) { x = $(i - 1); gsub(/[^0-9]/, "", x); f += x } } }
			END { printf "converted-%d-deferred-%d", c, d; if (r > 0) { printf "-reread-%d", r; if (f > 0) printf "-first-%d", f } }')"
		# the upgrade's one-time retry note (cli, B13 round 19 W18), which a sync that exits 0 printed only into
		# SYNC_OUT: shown after the summary, never fed to the awk above (B13 round 20 X85); other notes keep
		# their own handling
		LC_ALL=C grep -E '^[[:space:]]*note: .* an older build gave up on ' "$SYNC_OUT" 2>/dev/null |
			LC_ALL=C sed "s/^[[:space:]]*/$SYNC_LABEL: /" || true
		# and each item the sync could not read, its `error:` line, after the converted line so SYNC_SUMMARY_RE and
		# the report read that line as before: a sync that exits 0 printed it only into SYNC_OUT, so step 2 said
		# nothing of a file it could not read (B13 round 48 C3537)
		LC_ALL=C grep -E '^[[:space:]]+error: ' "$SYNC_OUT" 2>/dev/null | LC_ALL=C sed "s/^[[:space:]]*/$SYNC_LABEL: /" || true
	else
		cat "$SYNC_OUT" 2>/dev/null || true
	fi
}
step_start first-sync
SYNC_RC=0
if [ "$SYNC_GO" -eq 0 ]; then
	step_end skipped 0 "$SYNC_SKIP_NOTE"
elif [ "$DRY_RUN" -eq 1 ]; then
	run "$AGENTSYNC" "${FIRST_SYNC[@]}" --config "$CONFIG"
	step_end "done"
else
	say "$SYNC_LABEL: $AGENTSYNC sync --once --materialise-budget 0 (downloads nothing: the files already on this Mac are converted now; each later sync downloads and converts the online-only ones)"
	SYNC_OUT="$(tmp_make)"
	# A sync still running (step 2's wait ran out, or one started since) holds the config's lock, and this one
	# waits for it, up to 10 minutes (agentsync's INTERACTIVE_LOCK_WAIT_S): the note names the wait, so
	# install.log and the Summary do not put its seconds on conversion (B13 round 4 Q29). The probe is
	# uv_tool_install's. A line says so before the wait (B13 round 6 G37: it was said only in agentsync's own
	# WARNING lines on stderr, which the prompt never mentions); the setup prompt quotes its words, and it
	# starts with none of the prefixes the prompt hands to the person (NEXT:, WAITING ON YOU:, [warn]).
	SYNC_LOCK_BUSY=0 SYNC_LOCK_BARE=0
	l="$(sync_lock "$CONFIG")"
	if [ -n "$l" ] && [ -f "$l" ] && [ -x "$LOCKF" ]; then
		"$LOCKF" -k -n -s -t 0 "$l" /usr/bin/true 2>/dev/null || [ $? -ne 75 ] || SYNC_LOCK_BUSY=1
	fi
	# A lock body of blanks only names no holder: install.sh, a status or doctor check, or a cycle that has not
	# written its body yet holds it as well as a sync, so the line says so in cycle.UNRECORDED_LOCK_WAIT_QUIET's
	# words, the body read as the reinstall step reads it; a recorded body keeps the line the prompt quotes
	# (B13 round 32 C629; round 18 V40), and the note names that wait as the agentsync step's own token does,
	# never another sync's (B13 round 42 C2222)
	if [ "$SYNC_LOCK_BUSY" -eq 1 ]; then
		grc=0
		LC_ALL=C grep -q '[^[:space:]]' "$l" 2>/dev/null || grc=$?
		if [ "$grc" -eq 1 ]; then
			SYNC_LOCK_BARE=1
			say "$SYNC_LABEL: another sync is still running (or install.sh or a check holds the lock); waiting for it to end, at most 10 minutes"
		else
			say "$SYNC_LABEL: another sync is still running; waiting for it to end, at most 10 minutes"
		fi
	fi
	sync_t0=$SECONDS
	with_progress "$SYNC_LABEL" with_timeout "$FIRST_SYNC_LIMIT" first_sync_run || SYNC_RC=$?
	show_first_sync "$SYNC_RC"
	if [ "$SYNC_RC" -eq 0 ]; then
		# a wait the probe missed is booked too, from agentsync's stdout mark (cli.LOCK_WAITED_MARK; U68); a lock
		# whose body named no holder is waited-for-an-unrecorded-holder, the agentsync step's token for that fact,
		# which setup_report words as a wait for the lock to be free (B13 round 42 C2222); as is a wait the probe
		# missed on a lock whose body named no holder, which agentsync marks with cli.LOCK_WAITED_UNRECORDED_MARK,
		# read before the older mark an earlier build prints for every wait (B13 round 43 C2540)
		if { [ "$SYNC_LOCK_BUSY" -eq 1 ] && [ "$SYNC_LOCK_BARE" -eq 1 ]; } ||
			grep -qx "lock wait: this sync waited for the sync lock (no holder recorded)" "$SYNC_OUT" 2>/dev/null; then
			FIRST_SYNC_NOTE="${FIRST_SYNC_NOTE:+$FIRST_SYNC_NOTE-}waited-for-an-unrecorded-holder"
		elif [ "$SYNC_LOCK_BUSY" -eq 1 ] || grep -qx "lock wait: this sync waited for another sync's lock" "$SYNC_OUT" 2>/dev/null; then
			FIRST_SYNC_NOTE="${FIRST_SYNC_NOTE:+$FIRST_SYNC_NOTE-}waited-for-the-lock"
		fi
		step_end "done" 0 "$FIRST_SYNC_NOTE"
	elif [ "$SYNC_RC" -eq 80 ]; then
		step_end failed 80 tcc-denied
		LAST_ERROR="the first sync (agentsync sync --once) exited 80 ($(rc_meaning 80)): this terminal app may not read the folders"
		printf 'error: %s\n' "$LAST_ERROR" >&2
		term="$(terminal_app)"
		term="this terminal app${term:+ ($term)}"
		NEXT_MSG="$term was denied access to files managed by $(provider_name): allow it in System Settings > Privacy & Security > Files and Folders (turn on $(provider_name) under $term; a click, not a command), then re-run: $SELF$RERUN_ARGS"
		exit 1
	elif [ "$SYNC_RC" -eq 75 ]; then
		# agentsync's own "skipped: lock held by ..." line above names the holder; this one only closes the step
		# (B13 round 7 H31: a third line said the same news again).
		say "$SYNC_LABEL: skipped, lock busy"
		# under a holder that recorded nothing (the probe read a blank body, or one taken after the probe whose
		# body is still blank: a read, nothing locked or written) the note says so, never another sync's, as
		# setup_report words lock-busy-unrecorded-holder; lock-busy stays for a named holder and older logs (B13
		# round 46 C3024)
		grc=0
		[ -z "$l" ] || [ "$SYNC_LOCK_BARE" -eq 1 ] || LC_ALL=C grep -q '[^[:space:]]' "$l" 2>/dev/null || grc=$?
		if [ "$SYNC_LOCK_BARE" -eq 1 ] || [ "$grc" -eq 1 ]; then
			step_end skipped 75 lock-busy-unrecorded-holder
		else
			step_end skipped 75 lock-busy
		fi
	elif [ "$SYNC_RC" -eq 78 ]; then
		# A config the sync cycle refuses (a source still mirrored but gone from sources.toml: cycle.py's
		# _refuse_vanished_sources) loads, so the config step passed; a re-run fails the same way, and its fix
		# chooses what to sync, so the NEXT names the owner, as config_failed's does (B13 round 14 Q22). Status
		# FAILs it since B13 round 15 S7 (doctor's config.vanished_sources, the person's fix), which stops this
		# step before it: this branch is the backstop for an older installed build, whose status does not.
		step_end failed 78
		LAST_ERROR="the first sync (agentsync sync --once) exited 78 ($(rc_meaning 78))"
		printf 'error: %s\n' "$LAST_ERROR" >&2
		NEXT_MSG="the first sync refused the config $CONFIG (the configuration error above; ~/.local/bin/agentsync sync prints it again): fixing it is the person's, not a step for the agent, so show them the error and go on to the report; once it is fixed, the next run is: $SELF$RERUN_ARGS"
		exit 1
	elif [ "$SYNC_RC" -eq 65 ]; then
		# A manifest damaged under a table: init, add-source and status read only its schema, so the first sync
		# is where it shows. Its fix loses history, so it is the person's, as config_failed's 65 is; the sync
		# prints it again (status, at such damage, says only "cannot read the state"), and add-source has put
		# every folder in the config, so the re-run names none (B13 round 17 U55, U65).
		step_end failed 65 state-unreadable
		LAST_ERROR="the first sync (agentsync sync --once) exited 65 ($(rc_meaning 65))"
		printf 'error: %s\n' "$LAST_ERROR" >&2
		NEXT_MSG="agentsync's state file cannot be read (the first sync's error above, with its fix; ~/.local/bin/agentsync sync prints it again): fixing it is the person's, not a step for the agent, so show them the error and go on to the report; once it is fixed, the next run is: $SELF$RERUN_ARGS"
		exit 1
	elif at_limit "$SYNC_RC" "$sync_t0" "$FIRST_SYNC_LIMIT"; then
		step_end failed "$SYNC_RC" timeout
		limit_line "$SYNC_LABEL" "$FIRST_SYNC_LIMIT"
		LAST_ERROR="the first sync (agentsync sync --once) stopped at its limit of ${FIRST_SYNC_LIMIT}s"
		NEXT_MSG="the first sync did not finish within ${FIRST_SYNC_LIMIT}s (the line above); it is safe to re-run: $SELF$RERUN_ARGS"
		exit 1
	elif [ "$SYNC_RC" -ge 129 ] && [ "$SYNC_RC" -le 192 ] && case "$(rc_signal_words "$SYNC_RC")" in "stopped by "*) true ;; *) false ;; esac; then
		# A signal stopped the sync alone (a signal to the whole run goes to on_signal): it reported no error,
		# and since C320 nothing above may be its, so there is nothing to fix. Safe to re-run once, as
		# on_signal's NEXT says; a memory kill can repeat, so a second stop goes to the report (B13 round 31
		# ruling 58: C515). It never says nothing was printed: a sync can warn before it is killed. Only a code
		# kill -l names: 160 to 192 are no signal on macOS, a plain exit for the branch below.
		step_end failed "$SYNC_RC"
		LAST_ERROR="the first sync (agentsync sync --once) was $(rc_signal_words "$SYNC_RC") before it finished"
		printf 'error: %s\n' "$LAST_ERROR" >&2
		# The re-run's first sync stopped by a signal again, of any kind: the bound is install.log's, not the agent's
		# memory, so no second re-run is offered; the prompt's "not a step for you" rule sends it to the report
		# (B13 round 32 ruling 66: C615)
		if prior_signal_first_sync; then
			NEXT_MSG="the first sync was $(rc_signal_words "$SYNC_RC") before it finished again, on the re-run (the run before this one ended on a first sync a signal stopped too), by something outside install.sh: another re-run is the person's choice, not a step for the agent, so show them the error and go on to the report; once they want another try, the next run is: $SELF$RERUN_ARGS"
		else
			NEXT_MSG="the first sync was $(rc_signal_words "$SYNC_RC") before it finished, by something outside install.sh, not by an error it reported; it is safe to re-run once: $SELF$RERUN_ARGS; if the re-run's first sync is stopped by a signal again, of any kind, show the person this line and go on to the report"
		fi
		exit 1
	else
		step_end failed "$SYNC_RC"
		LAST_ERROR="the first sync (agentsync sync --once) exited $SYNC_RC$(rc_aside "$SYNC_RC")"
		printf 'error: %s\n' "$LAST_ERROR" >&2
		# a commit the land gate held: its first BLOCKING line's page and fix, quoted as sync's own NEXT quotes
		# them (loop.land_gate_step, its ", then sync again" left for this re-run), so the fix is named where
		# "fix what the first sync printed above" named none (B13 round 47 C3227, ruling 212). Only when the
		# run line says the land gate blocked the commit, and never a BLOCKING CYCLE line, so a sync that failed
		# after the gate passed keeps the bare words (B13 round 48 ruling 222, C3455 with C3465); counted as
		# loop.land_gate_step counts them, plural() alike (ruling 223, C3539)
		BLOCKED_LINE="" BLOCKED_N=0
		if LC_ALL=C grep -qF ' · commit none (blocked by the land gate)' "$SYNC_OUT" 2>/dev/null; then
			BLOCKED_LINE="$(LC_ALL=C sed -n '/^  BLOCKING CYCLE /d; s/^  BLOCKING [^ ][^ ]* //p' "$SYNC_OUT" 2>/dev/null | LC_ALL=C sed -n '1{s/, then sync again$//;p;}')"
			BLOCKED_N="$(LC_ALL=C grep -c '^  BLOCKING [^ ][^ ]* ' "$SYNC_OUT" 2>/dev/null)" || BLOCKED_N=0
			BLOCKED_N="$((BLOCKED_N - $(LC_ALL=C grep -c '^  BLOCKING CYCLE ' "$SYNC_OUT" 2>/dev/null || true)))"
		fi
		if [ -n "$BLOCKED_LINE" ]; then
			BLOCKED_COUNT="$BLOCKED_N blocking findings"
			[ "$BLOCKED_N" -ne 1 ] || BLOCKED_COUNT="1 blocking finding"
			NEXT_MSG="fix what the first sync printed above ($(rc_meaning "$SYNC_RC")): the land gate blocked its commit ($BLOCKED_COUNT, the BLOCKING lines above); the first: $BLOCKED_LINE; then re-run: $SELF$RERUN_ARGS"
		else
			NEXT_MSG="fix what the first sync printed above ($(rc_meaning "$SYNC_RC")), then re-run: $SELF$RERUN_ARGS"
		fi
		exit 1
	fi
fi

# ------------------------------------------------------------------------------------------------ 7. agent
step_start agent
AGENT_RC=0
WAIT_SINCE="$STEP_AT" # the wait reads the launcher lines logged from here on (the RunAtLoad run's too)
if [ "$GO" -eq 0 ]; then
	if [ "$INSTALL_AGENT" -eq 1 ]; then AGENT_RC=1; fi
	# Not asked for, but an earlier install left the LaunchAgents: say so, or the run reads as "no background
	# sync" on a Mac where it runs. Only the plist is checked (no launchctl call in a run that was not asked
	# for the agent step), so the line claims no more than "installed".
	if [ "$INSTALL_AGENT" -eq 0 ] && [ -e "$HOME/Library/LaunchAgents/$POLL_LABEL.plist" ]; then
		say "background sync: already installed by an earlier run ($POLL_LABEL); this run left it as it is, and $AGENTSYNC install-agent refreshes it"
	fi
	step_end skipped "$AGENT_RC" "$SKIP_NOTE"
elif [ "$SIMULATE" -eq 1 ]; then
	say "SIMULATED: $AGENTSYNC install-agent --config $CONFIG (no plist written, no launchctl call)"
	step_end "done" 0 simulated
elif [ "$DRY_RUN" -eq 1 ]; then
	run "$AGENTSYNC" install-agent --config "$CONFIG"
	step_end "done"
else
	"$AGENTSYNC" install-agent --config "$CONFIG" </dev/null || AGENT_RC=$?
	if [ "$AGENT_RC" -eq 0 ]; then
		say "the first background run starts now; if macOS asks $PROMPT_TEXT, click Allow"
		step_end "done"
	else
		LAST_ERROR="agentsync install-agent exited $AGENT_RC$(rc_aside "$AGENT_RC")"
		step_end failed "$AGENT_RC"
	fi
fi

# ------------------------------------------------------------------------------------------------ 8. wait
step_start wait
WAIT_RESULT="skipped" # ok | running | tcc | timeout | failed | skipped
WAIT_CODE=""          # the last background run's exit code
WAIT_STATE=""
WAIT_ERRLOG=""
WAIT_CANARIES="" # the job's --canary paths, one per line
PRINT_RC=0 # the last launchctl print's exit code in the wait
# One launchctl call; its code and stderr are kept, unsaid: a code that is not 0 may be normal against a
# running job, so only the end of a wait that failed names it.
KICK_RC=0
KICK_ERR=""
kickstart() {
	KICK_RC=0
	KICK_ERR="$("$LAUNCHCTL" kickstart "gui/$(id -u)/$POLL_LABEL" 2>&1 >/dev/null)" || KICK_RC=$?
}
tcc_lines() { # TCC_PENDING lines in the job's stderr log (the launcher's log)
	if [ -n "$WAIT_ERRLOG" ] && [ -f "$WAIT_ERRLOG" ]; then
		grep -c 'TCC_PENDING' "$WAIT_ERRLOG" 2>/dev/null || true
	else
		printf '0'
	fi
}
# The --canary paths of the job's launcher: the "arguments = {" block of `launchctl print`, one per line.
job_canaries() {
	printf '%s\n' "$1" | awk '
		/^\targuments = \{$/ { inside = 1; next }
		inside && /^\t\}$/ { exit }
		inside { sub(/^[\t ]+/, ""); if (want) { print; want = 0 } else if ($0 == "--canary") want = 1 }'
}
# Whether the running job's launcher (PID) is past the macOS access check: since WAIT_SINCE it logged
# CANARY_OK for every canary and no TCC_PENDING or TCC_DENIED (the launcher's quoting: \ and " escaped).
canaries_passed() { # PID
	local lines c q bs="\\" dq='"'
	[ -n "$1" ] && [ -n "$WAIT_CANARIES" ] && [ -n "$WAIT_ERRLOG" ] && [ -f "$WAIT_ERRLOG" ] || return 1
	lines="$(awk -v t0="$WAIT_SINCE" -v tag="agentsync-launcher[$1]: " '$1 >= t0 && index($0, tag)' "$WAIT_ERRLOG" 2>/dev/null || true)"
	[ -n "$lines" ] || return 1
	case "$lines" in
	*"]: TCC_PENDING"* | *"]: TCC_DENIED"*) return 1 ;;
	esac
	while IFS= read -r c; do
		[ -n "$c" ] || continue
		q=${c//"$bs"/$bs$bs} # unquoted: bash 3.2 keeps quotes in a quoted replacement
		q=${q//"$dq"/$bs$dq}
		case "$lines" in
		*"]: CANARY_OK path=$dq$q$dq"*) ;;
		*) return 1 ;;
		esac
	done <<EOF
$WAIT_CANARIES
EOF
}
if [ "$GO" -eq 0 ] || [ "$AGENT_RC" -ne 0 ]; then
	step_end skipped 0 "$([ "$AGENT_RC" -eq 0 ] && printf '%s' "$SKIP_NOTE" || printf '%s' agent-failed)"
elif [ "$SIMULATE" -eq 1 ]; then
	say "SIMULATED: $LAUNCHCTL kickstart gui/$(id -u)/$POLL_LABEL (no launchctl call)"
	say "SIMULATED: the first background run exited 0 ($(rc_meaning 0))"
	WAIT_RESULT="ok"
	WAIT_CODE=0
	step_end "done" 0 simulated
elif [ "$DRY_RUN" -eq 1 ]; then
	run "$LAUNCHCTL" kickstart "gui/$(id -u)/$POLL_LABEL"
	say "[dry-run] then: $LAUNCHCTL print gui/$(id -u)/$POLL_LABEL every ${WAIT_POLL}s for up to ${WAIT_SECONDS}s"
	step_end "done"
else
	p="$(launchd_print || true)"
	runs="$(launchd_field "$p" runs)"
	case "$runs" in '' | *[!0-9]*) runs=0 ;; esac
	WAIT_ERRLOG="$(launchd_field "$p" "stderr path")"
	WAIT_CANARIES="$(job_canaries "$p")"
	tcc0="$(tcc_lines)"
	target=$((runs + 1))
	if [ "$(launchd_field "$p" state)" = "running" ]; then
		target=$runs # the run install-agent started (RunAtLoad) is the one to wait for
	fi
	kickstart
	say "wait: started $POLL_LABEL; waiting up to ${WAIT_SECONDS}s (AGENTSYNC_WAIT_SECONDS, default 180) for its first run to pass the macOS access check or exit 0, with a progress line every ${PROGRESS_SECONDS}s"
	t0=$SECONDS
	last=$SECONDS
	while :; do
		PRINT_RC=0
		p="$(launchd_print)" || PRINT_RC=$?
		WAIT_STATE="$(launchd_field "$p" state)"
		runs="$(launchd_field "$p" runs)"
		case "$runs" in '' | *[!0-9]*) runs=0 ;; esac
		code="$(leading_int "$(launchd_field "$p" "last exit code")")"
		if [ "$(tcc_lines)" -gt "$tcc0" ]; then
			action_once
		fi
		if [ -z "$WAIT_ERRLOG" ]; then # the job was not loaded yet before the kickstart
			WAIT_ERRLOG="$(launchd_field "$p" "stderr path")"
			tcc0="$(tcc_lines)"
		fi
		[ -n "$WAIT_CANARIES" ] || WAIT_CANARIES="$(job_canaries "$p")"
		if [ "$WAIT_STATE" = "running" ] && canaries_passed "$(launchd_field "$p" pid)"; then
			WAIT_RESULT="running"
			break
		fi
		if [ -n "$p" ] && [ "$WAIT_STATE" != "running" ] && [ "$runs" -ge "$target" ] && [ -n "$code" ]; then
			WAIT_CODE="$code"
			if [ "$code" -eq 0 ]; then
				WAIT_RESULT="ok"
				break
			elif [ "$code" -eq 79 ] || [ "$code" -eq 75 ]; then
				[ "$code" -ne 79 ] || action_once
				say "wait: background run $runs exited $code$(rc_aside "$code"); starting it again"
				target=$((runs + 1))
				kickstart
			else
				WAIT_RESULT="failed"
				break
			fi
		fi
		if [ $((SECONDS - last)) -ge "$WAIT_EVERY" ]; then
			last=$SECONDS
			if [ "$ACTION_SHOWN" -eq 1 ]; then
				what="waiting for Allow on the macOS prompt"
			elif [ "$WAIT_STATE" = "running" ]; then
				what="the background run is running"
			else
				what="waiting for the background run"
			fi
			say "wait: $((SECONDS - t0))s of ${WAIT_SECONDS}s, $what (runs: $runs, last exit: ${code:-none})"
		fi
		if [ $((SECONDS - t0)) -ge "$WAIT_SECONDS" ]; then
			if [ "$WAIT_CODE" = "79" ] || { [ -z "$WAIT_CODE" ] && [ "$ACTION_SHOWN" -eq 1 ]; }; then
				WAIT_RESULT="tcc"
			else
				WAIT_RESULT="timeout"
			fi
			break
		fi
		sleep "$WAIT_POLL"
	done
	case "$WAIT_RESULT" in
	ok)
		say "wait: the first background run exited 0 ($(rc_meaning 0))"
		step_end "done" 0
		;;
	running)
		say "wait: the first background run is past the macOS access check (CANARY_OK for every protected folder)"
		say "background sync: running (first run converts online-only files; it continues after this command)"
		step_end "done" 0 running
		;;
	failed)
		LAST_ERROR="the first background run exited $WAIT_CODE$(rc_aside "$WAIT_CODE")"
		printf 'error: %s\n' "$LAST_ERROR" >&2
		step_end failed "$WAIT_CODE"
		;;
	*)
		# A print that failed is not a job that is not loaded (113, as the tests stub it); a refused kickstart is
		# a fact the wait could not see, said once the job is not running.
		state="${WAIT_STATE:-not loaded}"
		[ -n "$WAIT_STATE" ] || [ "$PRINT_RC" -eq 0 ] || [ "$PRINT_RC" -eq 113 ] || state="unread (launchctl print exited $PRINT_RC)"
		kick=""
		if [ "$KICK_RC" -ne 0 ] && [ "$WAIT_STATE" != "running" ]; then
			kick="; launchctl kickstart exited $KICK_RC"
			m="$(printf '%s\n' "$KICK_ERR" | head -n 1)"
			[ -z "$m" ] || kick="$kick: $m"
		fi
		LAST_ERROR="no background run exited 0 within ${WAIT_SECONDS}s (last exit: ${WAIT_CODE:-none}$([ -z "$WAIT_CODE" ] || { m="$(rc_meaning "$WAIT_CODE")"; [ "$m" = "exit $WAIT_CODE" ] || printf ', %s' "$m"; }); state: $state)$kick"
		printf 'error: %s\n' "$LAST_ERROR" >&2
		step_end failed "${WAIT_CODE:-3}" "$WAIT_RESULT"
		;;
	esac
fi

case ":$PATH:" in
*":$BIN_DIR:"*) ;;
*) say "note: $BIN_DIR is not on PATH; nothing to change: this setup and its NEXT lines call agentsync by its full path, ~/.local/bin/agentsync" ;;
esac

# ------------------------------------------------------------------------------------------------ next step
# The loop's NEXT (KISS K02): status once more, with its NEXT line on (AGENTSYNC_NO_NEXT_HINT unset). Only its
# [FAIL] and WAITING ON YOU lines are printed, above the one NEXT: its detail and policy lines would put label
# names into install.out. WAITING lines name source ids, which setup-report redacts, and one names folders
# in an exclude line (an empty cloud folder), which setup-report and the shell report show as <path>. The
# status step's own output (DOCTOR_LOG) never has that line: its heartbeat check names no folder. The group's
# 2>/dev/null also takes bash's own "Killed: 9" or "Terminated: 15" job line for a status a signal killed,
# which reached install.out and both reports; closing_status and its note read the exit code (B13 round 30 C320).
# The limit is on the env command, as status_run's is on agentsync, which env execs: the same pid.
loop_status_run() { { with_timeout "$STATUS_LIMIT" /usr/bin/env -u AGENTSYNC_NO_NEXT_HINT "$AGENTSYNC" status --config "$CONFIG" >"$LOOP_OUT"; } 2>/dev/null; }
# A local listing the step-5 status warned was held, that this closing status reads as ok, was cleared by this run's
# sync: say so, by source id as the heartbeat lines do, rather than leave the reader to infer it from a WAITING
# line that is missing (B13 round 6 G33). Run only when this run's sync ran and exited 0: a [FAIL] that skipped
# it prints none, and a busy lock's holder may list the folder, which this run's sync did not (B13 round 14 Q35).
# The warn says "; deletions held" since B13 round 12 N17 and "(deletions held)" before: the anchor matches both.
cleared_listings() {
	[ "$SYNC_GO" -eq 1 ] && [ "$SYNC_RC" -eq 0 ] || return 0
	[ -n "$DOCTOR_LOG" ] && [ -s "$DOCTOR_LOG" ] && [ -s "$LOOP_OUT" ] || return 0
	LC_ALL=C awk '
		FNR == NR { if ($0 ~ /^\[warn\] heartbeat\./ && index($0, "deletions held")) held[substr($2, 11)] = 1; next }
		$0 ~ /^\[ok  \] heartbeat\./ && (substr($3, 11) in held) { print substr($3, 11) }
	' "$DOCTOR_LOG" "$LOOP_OUT" | LC_ALL=C sort -u | while IFS= read -r id; do
		printf "heartbeat.%s: this run's sync listed it in full; deletions are no longer held\n" "$id"
	done
}
# A WAITING line on stdin with status's pointer to its own [warn] line below (loop.EMPTY_ROOT_GRANT_BELOW) gets the
# sync's pointer to status (loop.EMPTY_ROOT_GRANT_STATUS) back: install.sh copies no [warn] line after its waits,
# so "below" pointed at nothing; a test holds both strings to loop's. Older builds print neither: a no-op
# (B13 round 38 C1438 with C1426, ruling 131; never an "above" form, which install.out's order does not promise).
empty_grant_status() {
	# shellcheck disable=SC2016 # the backticks are loop's words, not a command
	LC_ALL=C sed 's/the source\.\([^ ]*\)\.listable \[warn\] line below names the folder and the Python/`~\/.local\/bin\/agentsync status`'"'"'s source.\1.listable [warn] line names the folder and the Python/'
}
loop_next() { # sets next, and EXIT_RC to 1 when that status found something that stops the loop
	local fails blocking held waits chmods srun=0
	LOOP_OUT="$(tmp_make)"
	# its exit status is its [FAIL] lines; 128 or more is a signal that stopped it, which `|| true` dropped, so
	# the run ended 0 on the fallback NEXT with nothing said (B13 round 27 P14). Keyed on the rc, never on an
	# empty LOOP_OUT: a status left running when only with_progress was stopped can still write it later, and
	# one stopped after its NEXT left that NEXT in it. The exit stays: the sync itself finished
	local t0=$SECONDS
	with_progress "status" loop_status_run || srun=$?
	if at_limit "$srun" "$t0" "$STATUS_LIMIT"; then
		limit_line "closing status" "$STATUS_LIMIT" # its rc stays 143 in the report line (closing_status=)
		LOOP_STOPPED="$srun"
	elif [ "$srun" -ge 128 ]; then
		# R81's phrase standing alone, as the report's _closing_stopped says it, never rc_meaning's 143 aside,
		# which ran into "before it finished" (B13 round 31 ruling 58: C513)
		say "note: the closing status was $(rc_signal_words "$srun") before it finished, so its NEXT line may be missing here: $AGENTSYNC status prints it again"
		LOOP_STOPPED="$srun"
	fi
	cleared_listings
	fails="$(grep '^\[FAIL' "$LOOP_OUT" 2>/dev/null || true)"
	blocking="$(blocking_fails "$LOOP_OUT")" # the launcher's TCC_PENDING alone does not stop the loop
	held="$(awk '/^WAITING ON YOU: macOS held the listing / { sub(/^WAITING ON YOU: /, ""); print; exit }' "$LOOP_OUT")"
	waits="$(grep '^WAITING ON YOU: ' "$LOOP_OUT" 2>/dev/null || true)"
	next="$(awk '/^NEXT: / { sub(/^NEXT: /, ""); print; exit }' "$LOOP_OUT")"
	[ -z "$fails" ] || printf '%s\n' "$fails"
	[ -z "$blocking" ] || EXIT_RC=1
	[ -z "$held" ] || EXIT_RC=1 # a listing macOS holds for an Allow click in this terminal (field N8b)
	if [ -n "$blocking" ] && misplaced_only "$LOOP_OUT"; then # its own fix, as the config step's NEXT (I36)
		misplaced_status_next "run $AGENTSYNC sync and follow its NEXT line"
	elif [ -n "$blocking" ] && persons_fails "$LOOP_OUT"; then
		next="$PERSONS_FAILS, run $AGENTSYNC sync and follow its NEXT line"
	elif [ -n "$blocking" ] && chmods="$(state_chmods "$LOOP_OUT")" && [ -n "$chmods" ]; then
		next="$STATE_CHMODS $chmods once, then re-run: $SELF$RERUN_ARGS; if the re-run names the same chmod again, show the person those lines, log it as a step 2 error and go on to the report"
	elif [ -n "$blocking" ] && chmods="$(mixed_chmods "$LOOP_OUT")" && [ -n "$chmods" ]; then # the chmod first (C808)
		next="$STATE_CHMODS $chmods once, then re-run: $SELF$RERUN_ARGS; the other [FAIL] lines above are the person's to fix (each names its fix): if the re-run stops on them alone, its NEXT says so; if it names the same chmod again, show the person those lines, log it as a step 2 error and go on to the report"
	elif [ -n "$blocking" ] || { [ -n "$fails" ] && [ -z "$held" ]; }; then # its NEXT points at a [FAIL] line "below"
		next="fix the [FAIL] lines above (each names its fix), then run $AGENTSYNC sync and follow its NEXT line"
	elif [ -n "$held" ]; then # the held listing is the NEXT, so its WAITING line is not printed twice
		next="$held"
		waits="$(printf '%s\n' "$waits" | grep -vxF "WAITING ON YOU: $held" || true)"
	elif [ -z "$next" ]; then
		next="run $AGENTSYNC sync and follow its NEXT line"
	fi
	if [ -n "$waits" ]; then # printed above the NEXT, which status puts first
		printf '%s\n' "$waits" | empty_grant_status
	fi
}
EXIT_RC=0
# --no-folder's NEXT: the person's choice, said as theirs, with the run that adds a folder if they choose one later
# (B13 round 44 ruling 178, C2658); never "no folder is synced yet" or "no folder to sync yet", so the setup
# prompt's folder rule never fires on it. Named as the report's setup_report.NO_FOLDER_CHOSEN_NEXT; the report's
# NO_FOLDER_NEXT is the bare run's "no folder is synced yet" literal below (B13 round 45 ruling 191, C2849)
NO_FOLDER_CHOSEN_NEXT="the person chose no folder, so this Mac syncs none of their folders: go on to the report; if they choose one later, the run is: $SELF$BASE_ARGS --source-local '<folder>' (one --source-local per folder)"
LOOP_STOPPED="" # the closing status's rc when a signal stopped it: install.log's report line says so (P14)
TCC_CLICK="turn on agentsync-launcher in System Settings > Privacy & Security > Files and Folders" # a click, not a command
# A status that timed out or blocks ends the run on its own NEXT (exit 1) before the two first-run branches
# below, so neither the person's none nor the bare first run's exit 2 hides a failed status, and the re-run that
# NEXT names keeps --no-folder (RERUN_ARGS) (B13 round 45 ruling 191, C2909)
if [ "$DRY_RUN" -eq 1 ]; then
	next="re-run without AGENTSYNC_INSTALL_DRY_RUN=1 to apply the steps above"
elif [ "$DOCTOR_TIMEOUT" -eq 1 ]; then
	EXIT_RC=1
	next="agentsync status did not finish within ${STATUS_LIMIT}s (the line above); it is safe to re-run: $SELF$RERUN_ARGS"
elif [ "$DOCTOR_BLOCKS" -eq 1 ] && misplaced_only "$DOCTOR_LOG"; then
	EXIT_RC=1 # add-source opened past it (--source-local): its own fix, as the config step's NEXT (B13 round 28 I36)
	misplaced_status_next "the next run is: $SELF$RERUN_ARGS"
elif [ "$DOCTOR_BLOCKS" -eq 1 ] && persons_fails "$DOCTOR_LOG"; then
	EXIT_RC=1
	next="$PERSONS_FAILS, the next run is: $SELF$RERUN_ARGS"
elif [ "$DOCTOR_BLOCKS" -eq 1 ] && chmods="$(state_chmods "$DOCTOR_LOG")" && [ -n "$chmods" ]; then
	EXIT_RC=1 # this account's own state at a mode that refuses it: the agent's chmod, as config_failed names it
	next="$STATE_CHMODS $chmods once, then re-run: $SELF$RERUN_ARGS; if the re-run names the same chmod again, show the person those lines, log it as a step 2 error and go on to the report"
elif [ "$DOCTOR_BLOCKS" -eq 1 ] && chmods="$(mixed_chmods "$DOCTOR_LOG")" && [ -n "$chmods" ]; then
	EXIT_RC=1 # the agent's chmod and the person's lines, each group whole: the chmod first (B13 round 34 C808)
	next="$STATE_CHMODS $chmods once, then re-run: $SELF$RERUN_ARGS; the other [FAIL] lines above are the person's to fix (each names its fix): if the re-run stops on them alone, its NEXT says so; if it names the same chmod again, show the person those lines, log it as a step 2 error and go on to the report"
elif [ "$DOCTOR_BLOCKS" -eq 1 ] && ! grep -q '^\[FAIL' "$DOCTOR_LOG" 2>/dev/null; then
	# status exited non-zero with no [FAIL] line (note=status-error, B13 round 14 Q50): a re-run fails the same
	# way, and a signal or a timeout prints no error, so the NEXT promises none (B13 round 15 S33, S58, S62)
	EXIT_RC=1
	next="agentsync status exited $DOCTOR_RC$(rc_aside "$DOCTOR_RC") with no [FAIL] line: what it printed above (its error, if it printed one; $AGENTSYNC status prints it again) is the person's to fix, not a step for the agent, so show them those lines and go on to the report; once fixed, the next run is: $SELF$RERUN_ARGS"
elif [ "$DOCTOR_BLOCKS" -eq 1 ]; then
	EXIT_RC=1
	next="fix the [FAIL] lines above (each names its fix), then re-run: $SELF$RERUN_ARGS"
elif [ "$NO_FOLDER" -eq 1 ] && [ "$CONFIG_STATE" = "created" ] && [ "$HAVE_SOURCES" -eq 0 ]; then
	next="$NO_FOLDER_CHOSEN_NEXT" # the person's none, exit 0: never the no-folder words the prompt's folder rule reads
elif [ "$CONFIG_STATE" = "created" ] && [ "$HAVE_SOURCES" -eq 0 ]; then
	EXIT_RC=2 # a first run with no folder: an existing config (inbox-only too) ends on status's NEXT below
	next="no folder to sync yet: list them with $SELF --list-folders, choose the folders to sync, then run: $SELF$BASE_ARGS --source-local '<folder>' (one --source-local per folder)"
elif [ "$INSTALL_AGENT" -eq 1 ] && [ "$WAIT_RESULT" != "ok" ] && [ "$WAIT_RESULT" != "running" ]; then
	EXIT_RC=1 # --confirm-install-agent asked for background sync: anything short of it is a failure
	if [ "$HAVE_SOURCES" -eq 0 ]; then
		next="choose a folder to sync, then re-run: $SELF$BASE_ARGS --source-local '<folder>'"
	elif [ "$AGENT_RC" -ne 0 ]; then
		next="read the install-agent error above, then re-run: $SELF$RERUN_ARGS"
	elif [ "$WAIT_RESULT" = "tcc" ]; then
		EXIT_RC=3
		next="macOS is still waiting for Allow for agentsync-launcher: click Allow if the prompt is showing, or $TCC_CLICK, then re-run: $SELF$RERUN_ARGS"
	elif [ "$WAIT_CODE" = "65" ]; then # the person's fix, as the first sync's 65 (B13 round 17 U55)
		next="the first background run exited 65 ($(rc_meaning 65)): agentsync's state file cannot be read (the error in ${WAIT_ERRLOG:-the err log of the job}, with its fix; ~/.local/bin/agentsync sync prints it again): fixing it is the person's, not a step for the agent, so show them the error and go on to the report; once it is fixed, the next run is: $SELF$RERUN_ARGS"
	elif [ "$WAIT_CODE" = "80" ]; then
		next="macOS denied agentsync-launcher access to files managed by $(provider_name) (an earlier \"Don't Allow\"): $TCC_CLICK, then re-run: $SELF$RERUN_ARGS"
	elif [ "$WAIT_RESULT" = "timeout" ]; then
		EXIT_RC=3
		next="the first background run did not exit 0 within ${WAIT_SECONDS}s (last exit: ${WAIT_CODE:-none}); check $AGENTSYNC status, then re-run: $SELF$RERUN_ARGS"
	else
		next="the first background run exited $WAIT_CODE$(rc_aside "$WAIT_CODE"); fix what $AGENTSYNC status and $WAIT_ERRLOG show, then re-run: $SELF$RERUN_ARGS"
	fi
else # the loop's NEXT, after the background-sync result when it was asked for
	loop_next
	# a config with no folder but the inbox: status puts its skill rule before its no-folder rule unless install.log's
	# latest install run completed a none (C3546, loop._person_chose_no_folder), which this run never is while it runs
	# (its start line is logged, its end line not yet; B13 round 49 ruling 241, C3605), and step 2
	# never syncs without a folder, so the skill stays missing and status said to sync; its place goes to the
	# no-folder NEXT with the --source-local re-run, exit 0 kept, after the [FAIL], held-listing and doctor
	# checks (B13 round 43 ruling 163, C2401), or --no-folder's NEXT, the person's choice (B13 round 44 C2658)
	if [ "$HAVE_SOURCES" -eq 0 ] && [ "$EXIT_RC" -eq 0 ]; then
		case "$next" in
		"the agentsync-docs skill is missing or out of date"*)
			next="no folder is synced yet: list them with $SELF --list-folders, choose the folders to sync, then run: $SELF$BASE_ARGS --source-local '<folder>' (one --source-local per folder)"
			[ "$NO_FOLDER" -eq 0 ] || next="$NO_FOLDER_CHOSEN_NEXT" # the person chose none (B13 round 44 C2658)
			;;
		esac
	fi
	# a bare run that ends 0 on status's rule-2 opener (`no folder is synced yet: ask the operator ...`, which
	# names add-source and a sync, never a step of setup) ends on this script's own --source-local form, its
	# opener kept so the prompt's folder rule still reads it, with a clause naming each paused or retired folder
	# as the person's edit; keyed on the NEXT text alone, HAVE_SOURCES state-blind (C2700), the --no-folder swap
	# below still the person's choice; loop.py's rule 2 unchanged (B13 round 46 C3003, amending ruling 191)
	if [ "$EXIT_RC" -eq 0 ]; then
		case "$next" in
		"no folder is synced yet: ask the operator"*)
			next="no folder is synced yet: list them with $SELF --list-folders, choose the folders to sync, then run: $SELF$BASE_ARGS --source-local '<folder>' (one --source-local per folder)$(held_sources_clause "$CONFIG")"
			;;
		esac
	fi
	# a run that ends 0 on status's rule-4 `nothing to draft yet` NEXT, which names add-source as the way to add a
	# folder, names this script's --source-local run in its place: setup adds folders through step 2, whose
	# `added source` lines the Finish counts. Its opener and its other words are kept, so the prompt's step 3
	# rule still reads it; never under --no-folder, the person's none; loop.py's words unchanged, since after
	# setup add-source is the way (B13 round 47 C3206, makes worse True for changing loop.py). Split at the
	# words, not a pattern substitution, so no character of the path is read as a pattern or as `&`.
	# loop.py's words byte for byte, its placeholder single-quoted with its fill-in rule (B13 round 49 C3722), so a
	# double-quoted literal, the backquotes escaped and the rule's '\'' written as it prints
	DRAFT_ADD_FROM="(\`~/.local/bin/agentsync add-source '<folder>'\`, the full path in single quotes, each ' in it written as '\'')"
	if [ "$EXIT_RC" -eq 0 ] && [ "$NO_FOLDER" -eq 0 ]; then
		case "$next" in
		"nothing to draft yet: "*"$DRAFT_ADD_FROM"*)
			next="${next%%"$DRAFT_ADD_FROM"*}($SELF$BASE_ARGS --source-local '<folder>', one --source-local per folder)${next#*"$DRAFT_ADD_FROM"}"
			;;
		esac
	fi
	# --no-folder honored at every NEXT that would ask for folders again, whatever HAVE_SOURCES counts: status's
	# rule 2 over an inbox-only config whose skill is current, or one whose folders are all paused or retired, and
	# the first-run words, each turn the person's choice; a bare run, with no --no-folder, keeps the NEXT the
	# C3003 rewrite above left: install.sh's own --source-local form, its opener and the held-folder clause (C2316
	# and C2700, amended by B13 round 46 C3003; B13 round 47 C3282 with C3309), and a [FAIL], held-listing,
	# chmod, sign-in or any other NEXT passes through (B13 round 45 ruling 191, C2910 with C2945, C2931, C2838
	# and C2860)
	# B13 round 48 ruling 227 (C3546): lane B's status now gives a completed none its own rule-2 step before the
	# skill rule (loop.NO_FOLDER_CHOSEN_LOOP_NEXT, agentsync's add-source words); under --no-folder step 2 says
	# install.sh's own words for it, as for the no-folder ones
	if [ "$NO_FOLDER" -eq 1 ] && [ "$EXIT_RC" -eq 0 ]; then
		case "$next" in
		"no folder is synced yet"* | "no folder to sync yet"* | "the person chose no folder"*) next="$NO_FOLDER_CHOSEN_NEXT" ;;
		esac
	fi
	if [ "$INSTALL_AGENT" -eq 1 ] && [ "$SIMULATE" -eq 1 ]; then
		next="background sync: simulated (AGENTSYNC_SIMULATE_LAUNCHD=1, no job runs); $next"
	elif [ "$INSTALL_AGENT" -eq 1 ]; then
		next="background sync: $WAIT_RESULT; $next"
	fi
fi
NEXT_MSG="$next"
[ "$EXIT_RC" -eq 0 ] || exit "$EXIT_RC" # the EXIT trap writes the report and prints NEXT
