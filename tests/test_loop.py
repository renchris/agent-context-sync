"""KISS K01: ``loop.next_step`` works the loop's next step out of disk state, one fixture per rule (1-10) and
per operator wait, asserting the exact NEXT / WAITING ON YOU / note lines. No line names a mirror path or
file."""

from __future__ import annotations

import ast
import dataclasses
import errno
import functools
import inspect
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from errno import EDEADLK
from pathlib import Path
from typing import Any

import pytest

from agentsync import arm_local, cli, governance, loop, materialise, paths, publish, setup_report, skill
from agentsync import config as config_module
from agentsync import cycle as cycle_module
from agentsync.arm_local import exclude_globs
from agentsync.config import (
    INBOX_ENTRY_FOLDER,
    INBOX_ENTRY_NOT_A_FOLDER,
    INBOX_ENTRY_UNREAD,
    Config,
    canonical_source_root,
    ensure_inbox,
    inbox_entry,
    inbox_source_table,
    inbox_state,
    kept_inbox_not_a_folder,
    live_inbox,
    load_config,
    local_source_table,
    set_source_exclude,
    toml_string,
)
from agentsync.cycle import HYDRATION_REFUSED, LISTING_HELD, NETWORK_POLICY_FAILED, RECORDING_WAITS, run_cycle
from agentsync.errors import DatalessRefusedError
from agentsync.manifest import Manifest
from agentsync.model import (
    SYNC_OUTPUT_END,
    ConversionStatus,
    CycleMode,
    LintFinding,
    PassKind,
    RowState,
    SourceKind,
    Verdict,
)
from agentsync.ops import doctor
from agentsync.ops.doctor import CheckResult, Severity
from agentsync.paths import expand
from test_cli import _assert_fix_parses
from test_config import _bounded

BIN = "~/.local/bin/agentsync"


def _named(config: Config, sid: str, what: str) -> str:
    """Where a wait says its folders are named (B13 round 6 G13, G42): STATE.md first, then the plain sync's
    alarm line (round 7 H35); ``sync -v`` only in the alarm, past its five names (round 7 H12)."""
    state = loop._shown(config.docs_repo / "_sync" / "STATE.md")
    return f"{state} keeps the alarm line for {sid}, which names {what} (a plain `{BIN} sync` prints it too)"


FIVE = "up to five, and past five how to list the rest"
"""What an empty-folder wait says the alarm line names with its folders (B13 round 9 K40: it names five)."""

BASELINE = 'the agentsync-docs skill\'s "Baseline questions" section (also in ~/agent-context/docs/AGENTS.md)'
"""Where rules 4, 6 and 8 send the agent: the skill's section, and the docs repo's AGENTS.md by its path
(every test here keeps the default docs repo under its own HOME)."""
DRAFT_WAIT = (
    "WAITING ON YOU: the baseline questions are a draft: in {}, keep up to about 10 in questions.md (all of "
    "them if there are fewer), correct the answers in answers.md, and change both files to status: confirmed"
)
"""The draft baseline's wait; ``{}`` is the docs repo's ``_eval`` folder as the line shows it."""
NOTE_NAME = "Quarterly Note.txt"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """A synced folder holding one small text file."""
    root = tmp_path / "Work"
    root.mkdir()
    (root / NOTE_NAME).write_text("The purchase order is approved.\n", encoding="utf-8")
    return root


def _setup(tmp_path: Path, *tables: str) -> Config:
    """``init`` with no source (a docs repo and the template sources.toml), then ``tables`` appended in
    place of the inbox init adds (KISS K05), which a test adds back with ``ensure_inbox``."""
    cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["init", "--config", str(cfg)]) == 0
    (box,) = load_config(cfg).sources
    assert box.path is not None
    text = cfg.read_text(encoding="utf-8").removesuffix(inbox_source_table(box.id, box.path))
    cfg.write_text(text + "".join(tables), encoding="utf-8")
    return load_config(cfg)


def _synced(tmp_path: Path, folder: Path, extra: str = "") -> Config:
    config = _setup(tmp_path, local_source_table("work", folder) + extra)
    assert run_cycle(config, mode=None).exit_code == 0
    return config


def _lines(config: Config) -> list[str]:
    """next_step's lines, checked for leaks: no mirror path and no source file name, ever."""
    lines = loop.next_step(config).lines()
    for line in lines:
        low = line.lower()
        assert "mirror/" not in low and not any(n in low for n in ("quarterly", "big.bin", "small.txt")), line
    return lines


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _eval(config: Config, questions: str, answers: str, *results: str) -> None:
    root = config.docs_repo / "_eval"
    _write(root / "questions.md", f"status: {questions}\n\n1. Who approved the purchase order?\n")
    _write(root / "answers.md", f"status: {answers}\n\n1. Finance.\n")
    for kind in results:
        _write(root / f"results-2026-10-04-{kind}.md", "1. Finance. (1 search, 1 file)\n")


def _hand_written(config: Config, n: int) -> None:
    for i in range(n):
        _write(
            config.docs_repo / "topics" / "area" / f"page-{i:02d}.md",
            "---\nprovenance: hand-written\nsources: []\n---\nA hand-made page.\n",
        )


# ---- rule 1: a status FAIL names its fix -----------------------------------------------------------------


def test_rule_1_missing_docs_repo(tmp_path: Path, folder: Path) -> None:
    config = _setup(tmp_path, local_source_table("work", folder))
    shutil.rmtree(config.docs_repo)
    assert _lines(config) == [
        f"NEXT: the docs repo does not exist yet: run `{BIN} add-source '<folder>'` (the full path in "
        "single quotes, each ' in it written as '\\'') with the "
        "folder of source 'work' (it creates whatever is missing)"
    ]
    assert " init" not in _lines(config)[0]  # KISS K14: init is hidden, NEXT names the visible verb


def test_rule_1_missing_docs_repo_without_a_folder(tmp_path: Path) -> None:
    config = _setup(tmp_path)
    shutil.rmtree(config.docs_repo)
    assert _lines(config) == [
        f"NEXT: the docs repo does not exist yet: run `{BIN} add-source '<folder>'` (the full path in "
        "single quotes, each ' in it written as '\\'') with a "
        "folder to sync (it creates whatever is missing)"
    ]


def _docs_path_state(config: Config, state: str) -> None:
    """Puts the docs repo's path of ``config`` (an initialised git repo) in ``state``, a row of
    :func:`test_rule_1_and_doctor_read_the_docs_path_alike_c3238`."""
    docs = config.docs_repo
    if state == "git":
        return
    shutil.rmtree(docs)
    if state == "folder":
        docs.mkdir()
    elif state == "file":
        docs.write_text("not a folder\n", encoding="utf-8")
    elif state == "dangling link":
        docs.symlink_to(docs.parent / "gone")
    elif state == "link to a folder":
        real = docs.parent / "real-docs"
        real.mkdir()
        docs.symlink_to(real)
    elif state == "parent a file":
        shutil.rmtree(docs.parent)
        docs.parent.write_text("not a folder\n", encoding="utf-8")
    elif state in ("parent not writable", "parent another account's"):
        docs.parent.chmod(0o555)
    elif state == "dangling parent":  # B13 round 48 C3466: ~/agent-context a link to nothing
        shutil.rmtree(docs.parent)
        docs.parent.symlink_to(docs.parent.parent / "gone")
    else:
        assert state == "missing", state


@pytest.mark.parametrize(
    ("state", "route"),
    [
        ("git", None),
        ("folder", "add-source"),
        ("missing", "add-source"),
        ("link to a folder", "add-source"),
        ("file", loop.DOCS_NOT_A_FOLDER_STEP),
        ("dangling link", loop.DOCS_NOT_A_FOLDER_STEP),
        ("parent a file", loop.DOCS_PARENT_STEP),
        ("parent not writable", loop.DOCS_PARENT_STEP),
        ("parent another account's", loop.DOCS_PARENT_STEP),
        ("dangling parent", loop.DOCS_PARENT_STEP),
    ],
)
def test_rule_1_and_doctor_read_the_docs_path_alike_c3238(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, route: str | None
) -> None:
    """B13 round 47 C3238 (ruling 211): rule 1 sent the agent to add-source whenever ``<docs>/.git`` was not
    there, so a file at the docs path, or ``~/agent-context`` itself a file, got add-source, which wrote a
    [[source]] table and then failed on the path, while doctor's docs_repo.git FAILed it with the person's
    fix. Both now read ``paths.docs_repo_state``: add-source only where docs_repo.git is ok, the person's
    NEXT (no add-source, no step chained after it) where it FAILs, and a git repo passes rule 1's docs
    check.

    B13 round 48 C3545 with C3449 and C3479 (ruling 226): the two FAILs' fixes were ``move <repo> aside``
    and ``mkdir -p <repo>``, which PERSONS_FIX_RE read as the agent's while this NEXT called them the
    person's, and the ``mkdir -p`` stops on the same file above. Each now opens ``the person `` and names
    the repair by the anchor; C3466: a link to nothing above the docs path is not a folder, never creatable.
    """
    config = _setup(tmp_path)
    _docs_path_state(config, state)
    real_uid = os.getuid()
    try:
        if state in ("parent not writable", "parent another account's") and os.access(
            config.docs_repo.parent, os.W_OK
        ):
            pytest.skip("this account writes a mode-0555 folder")
        with monkeypatch.context() as m:
            if state == "parent another account's":  # the folder's owner stubbed as another account
                m.setattr(doctor.os, "getuid", lambda: real_uid + 1)
            [check] = [r for r in doctor._check_docs_repo(config) if r.name == "docs_repo.git"]
        step = loop.next_step(config)
        if route is None:
            assert check.ok and step.step not in (loop.DOCS_NOT_A_FOLDER_STEP, loop.DOCS_PARENT_STEP)
            assert "add-source" not in step.step, step.step
        elif route == "add-source":
            assert check.ok, check
            assert step.rule == 1 and step.step.startswith("the docs repo does not exist yet: run `"), step
        else:
            assert not check.ok, check
            assert step.rule == 1 and step.step == route, step
            assert "add-source" not in step.step and "run `" not in step.step
            assert "not a step for the agent" in step.step
            # the person's words, by the anchor, never ``mkdir`` or a delete (C3545, C3449, C3479)
            repo = config.docs_repo
            shown, above = doctor._shell_path(repo), Path(os.path.realpath(repo.parent))
            want = {
                "file": (
                    f"{repo} exists but is not a directory",
                    f"the person moves {shown} aside, keeping a copy",
                ),
                "parent a file": (
                    f"{repo} does not exist and {above}, a path above it, is not a folder",
                    f"the person moves {doctor._shell_path(above)} aside, keeping a copy, or sets "
                    "[agentsync] docs_repo to another path",
                ),
                "dangling parent": (
                    f"{repo} does not exist and {repo.parent}, a path above it, is not a folder",
                    f"the person moves {doctor._shell_path(repo.parent)} aside, keeping a copy, or sets "
                    "[agentsync] docs_repo to another path",
                ),
                "parent not writable": (
                    f"{repo} does not exist and this account cannot write to or search {above}",
                    f"the person runs chmod u+wx {doctor._shell_path(above)}",
                ),
                "parent another account's": (
                    f"{repo} does not exist and this account cannot write to or search {above}",
                    "the person sets [agentsync] docs_repo to a folder this account can write",
                ),
            }
            want["dangling link"] = want["file"]
            assert (check.detail, check.fix) == want[state], check
            assert doctor.is_persons_fix(check.fix), check.fix
            assert not (check.fix or "").startswith("mkdir") and "delete" not in (check.fix or ""), check.fix
            if state in (
                "parent a file",
                "dangling parent",
            ):  # the fix's move clears the path: no Not a directory
                moved = repo.parent.with_name(repo.parent.name + ".aside")
                repo.parent.rename(moved)  # moved aside, kept
                assert paths.docs_repo_state(repo)[0] == "creatable"
                repo.mkdir(parents=True)  # what add-source then does over the cleared path
    finally:
        if state in ("parent not writable", "parent another account's"):
            config.docs_repo.parent.chmod(0o755)


def test_rule_1_names_the_docs_fail_as_the_persons_c3238(tmp_path: Path) -> None:
    """C3238's words: the NEXT points at the docs_repo.git [FAIL] line and never repeats a path (§16.20) or
    doctor's ``mkdir -p``, which cannot work where ``~/agent-context`` is a file."""
    config = _setup(tmp_path)
    shutil.rmtree(config.docs_repo)
    config.docs_repo.write_text("not a folder\n", encoding="utf-8")
    assert _lines(config) == [
        "NEXT: something that is not a folder is where the docs repo belongs (a file, or a link to no "
        "folder): moving it aside, keeping a copy, as the fix on the docs_repo.git [FAIL] line below says, "
        "is the person's, not a step for the agent: show them that line"
    ]
    shutil.rmtree(config.docs_repo.parent)
    config.docs_repo.parent.write_text("not a folder\n", encoding="utf-8")
    assert _lines(config) == [
        "NEXT: the docs repo does not exist and cannot be created: a path above it is not a folder, or this "
        "account cannot write to it (the docs_repo.git [FAIL] line below names it); fixing that is the "
        "person's, not a step for the agent: show them that line"
    ]
    assert "mkdir" not in loop.DOCS_PARENT_STEP and str(tmp_path) not in loop.DOCS_PARENT_STEP


def test_a_docs_path_under_the_cloud_folder_reads_as_doctor_reads_it_c3238(tmp_path: Path) -> None:
    """Ruling 211's cloud row: a docs path linked into ``~/Library/CloudStorage`` takes the same reading in
    both callers: a file there is the person's NEXT beside doctor's docs_repo.git FAIL, never add-source; a
    folder there is no docs-path NEXT of rule 1's (docs_repo.location's own FAIL speaks for the location)."""
    config = _setup(tmp_path)
    cloud = Path.home() / "Library" / "CloudStorage" / "OneDrive-Contoso" / "kb"
    cloud.parent.mkdir(parents=True)
    shutil.rmtree(config.docs_repo)
    cloud.write_text("not a folder\n", encoding="utf-8")
    config.docs_repo.symlink_to(cloud)
    checks = {r.name: r for r in doctor._check_docs_repo(config)}
    assert not checks["docs_repo.location"].ok and not checks["docs_repo.git"].ok
    assert loop.next_step(config).step == loop.DOCS_NOT_A_FOLDER_STEP
    cloud.unlink()
    cloud.mkdir()
    checks = {r.name: r for r in doctor._check_docs_repo(config)}
    assert checks["docs_repo.git"].ok
    assert loop.next_step(config).step not in (loop.DOCS_NOT_A_FOLDER_STEP, loop.DOCS_PARENT_STEP)


def test_rule_1_missing_or_stale_skill(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    want = [
        f"NEXT: the agentsync-docs skill is missing or out of date: run `{BIN} sync` (it writes the skill; "
        "if this line is still here after that sync, the skills folder cannot be written: tell the operator)"
    ]
    (path,) = skill.skill_paths()
    path.write_text("an older skill\n", encoding="utf-8")
    assert _lines(config) == want
    path.unlink()
    assert _lines(config) == want
    assert loop.next_step(config).rule == 1


def test_rule_1_graph_sign_in_then_the_callers_fix(tmp_path: Path) -> None:
    config = _setup(tmp_path)
    text = config.config_path.read_text(encoding="utf-8")
    text += '\n[graph]\nclient_id = "00000000-0000-0000-0000-000000000001"\n'  # no [graph] in the template
    text += '\n[[source]]\nid = "drive"\nkind = "graph_drive"\ndrive_id = "me"\n'
    config.config_path.write_text(text, encoding="utf-8")
    config = load_config(config.config_path)
    skill.write_skill(config.docs_repo)
    with Manifest(config.state_paths.db) as manifest:
        manifest.sync_sources(config.sources)
        manifest.set_auth_state("REAUTH_REQUIRED", ["drive"])
    assert _lines(config) == [f"NEXT: sign-in required for drive: run `{BIN} graph login`"]
    with Manifest(config.state_paths.db) as manifest:
        manifest.set_auth_state("ok", ["drive"])
    step = loop.next_step(config, fixes=["run the fix doctor names", "a second fix"])
    assert (step.rule, step.step) == (1, "run the fix doctor names")


# ---- rule 2: nothing to sync -----------------------------------------------------------------------------


def test_rule_2_no_folder_source(tmp_path: Path) -> None:
    config = _setup(tmp_path)
    skill.write_skill(config.docs_repo)
    want = [
        "NEXT: no folder is synced yet: ask the operator which folders to sync "
        "(`~/src/agent-context-sync/scripts/install.sh --list-folders` lists them), then run "
        f"`{BIN} add-source '<folder>'` (the full path in single quotes, each ' in it written as '\\'') for "
        f"each, then `{BIN} sync`"
    ]
    assert _lines(config) == want
    assert ensure_inbox(config.config_path)[1] is not None
    assert _lines(load_config(config.config_path)) == want, "the inbox alone is not a folder source"


_NONE_CLEAN = (
    "2026-11-25T10:00:00Z run=20261125T100000Z-4242 start args=--no-folder\n"
    "2026-11-25T10:00:01Z run=20261125T100000Z-4242 step=config result=done note=created\n"
    "2026-11-25T10:00:02Z run=20261125T100000Z-4242 step=status result=done\n"
    "2026-11-25T10:00:03Z run=20261125T100000Z-4242 end rc=0 seconds=3\n"
)


def _later_run(args: str, rc: int = 0) -> str:
    listing = (
        "2026-11-25T11:00:01Z run=20261125T110000Z-4343 step=list-folders result=done\n"
        if args == "--list-folders"
        else ""
    )
    return (
        f"2026-11-25T11:00:00Z run=20261125T110000Z-4343 start args={args}\n{listing}"
        f"2026-11-25T11:00:03Z run=20261125T110000Z-4343 end rc={rc} seconds=3\n"
    )


@pytest.mark.parametrize(
    ("log", "extra", "chosen"),
    [
        (_NONE_CLEAN, "", True),
        (_NONE_CLEAN.replace("end rc=0", "end rc=1"), "", False),  # a none that did not complete
        (_NONE_CLEAN.replace("step=status result=done", "step=status result=failed"), "", False),
        (
            _NONE_CLEAN.replace(
                "result=done\n2026-11-25T10:00:03Z", "result=done note=timeout\n2026-11-25T10:00:03Z"
            ),
            "",
            False,
        ),
        (_NONE_CLEAN.replace("args=--no-folder", "args="), "", False),  # a bare run
        (_NONE_CLEAN + _later_run("--source-local /x"), "", False),  # a later run chose a folder
        (_NONE_CLEAN + _later_run(""), "", False),  # a later bare run
        (_NONE_CLEAN + _later_run("--list-folders"), "", True),  # a listing run is not an install run
        (_NONE_CLEAN, "paused", False),  # a source added by hand, in any state
        (_NONE_CLEAN, "retired", False),
        ("", "", False),  # no install.log
    ],
    ids=[
        "completed-none",
        "rc-1",
        "failed-step",
        "blocking-note",
        "bare",
        "later-source-local",
        "later-bare",
        "later-list-folders",
        "hand-added-paused",
        "hand-added-retired",
        "no-log",
    ],
)
def test_rule_2_gives_the_persons_choice_only_after_a_completed_none_c3241(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch, log: str, extra: str, chosen: bool
) -> None:
    """B13 round 47 C3241 (ruling 213): after install.sh's completed --no-folder run, a plain status or sync
    reached rule 2 and asked the folder question again. Rule 2 gives the person's choice, worded as
    NO_FOLDER_CHOSEN_NEXT, only when sources.toml holds no source but the inbox in any state and install.log's
    latest install run is a completed none; otherwise rule 2's words byte for byte."""
    table = ""
    if extra:
        reason = "\nretired_reason = 'done'" if extra == "retired" else ""
        table = local_source_table("work", folder) + f"state = '{extra}'{reason}\n"
    config = _setup(tmp_path, table)
    skill.write_skill(config.docs_repo)
    ensure_inbox(config.config_path)
    config = load_config(config.config_path)
    setup_log = tmp_path / "setup" / "install.log"
    setup_log.parent.mkdir(parents=True, exist_ok=True)
    if log:
        setup_log.write_text(log, encoding="utf-8")
    monkeypatch.setenv(loop.SETUP_LOG_ENV, str(setup_log))
    rule_2 = (
        "NEXT: no folder is synced yet: ask the operator which folders to sync "
        "(`~/src/agent-context-sync/scripts/install.sh --list-folders` lists them), then run "
        f"`{BIN} add-source '<folder>'` (the full path in single quotes, each ' in it written as '\\'') for "
        f"each, then `{BIN} sync`"
    )
    assert _lines(config) == [f"NEXT: {loop.NO_FOLDER_CHOSEN_LOOP_NEXT}" if chosen else rule_2]
    # the twins: install.sh's own NEXT for that run, in the report's one copy, says the same up to its command
    said = setup_report.NO_FOLDER_CHOSEN_NEXT.partition("the run is: ")[0]
    assert loop.NO_FOLDER_CHOSEN_LOOP_NEXT.partition("the run is: ")[0] == said
    assert loop.SETUP_LOG_ENV == setup_report.SETUP_LOG_ENV


def test_rule_2_reads_no_choice_from_an_install_log_that_is_no_file_c3241(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 47 C3241 (round 47's entry-kind rule): a FIFO, a folder or a dangling link at install.log is
    no choice and is never opened, so status never waits on it."""
    config = _setup(tmp_path)
    skill.write_skill(config.docs_repo)
    for kind in ("fifo", "folder", "dangling"):
        at = tmp_path / f"log-{kind}"
        if kind == "fifo":
            os.mkfifo(at)
        elif kind == "folder":
            at.mkdir()
        else:
            at.symlink_to(tmp_path / "gone.log")
        monkeypatch.setenv(loop.SETUP_LOG_ENV, str(at))
        assert _lines(config)[0].startswith("NEXT: no folder is synced yet"), kind


@pytest.mark.parametrize(
    ("log", "chosen"), [(_NONE_CLEAN, True), ("", False)], ids=["completed-none", "no-log"]
)
def test_a_completed_none_gives_the_choice_with_the_skill_not_written_c3546(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, log: str, chosen: bool
) -> None:
    """B13 round 48 C3546 (ruling 227): no sync runs after the person's none, so the skill is never written,
    and status's skill rule sent the reader to run a sync the setup never runs. The skill rule yields to a
    completed none; a doctor fix still comes first, and with no none the skill rule stands."""
    config = _setup(tmp_path)
    ensure_inbox(config.config_path)
    config = load_config(config.config_path)
    assert loop.skill_state(expand(config.docs_repo)) != "current"
    setup_log = tmp_path / "setup" / "install.log"
    setup_log.parent.mkdir(parents=True, exist_ok=True)
    if log:
        setup_log.write_text(log, encoding="utf-8")
    monkeypatch.setenv(loop.SETUP_LOG_ENV, str(setup_log))
    skill_next = (
        f"NEXT: the agentsync-docs skill is missing or out of date: run `{BIN} sync` (it writes the skill; "
        "if this line is still here after that sync, the skills folder cannot be written: tell the operator)"
    )
    assert _lines(config) == [f"NEXT: {loop.NO_FOLDER_CHOSEN_LOOP_NEXT}" if chosen else skill_next]
    fixed = loop.next_step(config, fixes=["run the fix doctor names"]).lines()
    assert fixed[0] == ("NEXT: run the fix doctor names" if chosen else skill_next)


_BARE_NO_FOLDER = (
    "2026-11-25T11:00:00Z run=20261125T110000Z-4343 start args=\n"
    "2026-11-25T11:00:01Z run=20261125T110000Z-4343 step=config result=done note=existing\n"
    "2026-11-25T11:00:03Z run=20261125T110000Z-4343 end rc=0 seconds=3 next=no-folder\n"
)
"""A bare step 2 after the none: install.sh ended it on its no-folder NEXT (C3467's end key)."""


@pytest.mark.parametrize("case", ["bare no-folder run", "folder added by hand", "doctor fix", "no log"])
def test_the_skill_rule_yields_to_a_setup_run_that_ended_on_no_folder_c3724(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """B13 round 49 C3724 (ruling 241): after a bare step 2 on a none Mac (its end line `next=no-folder`, its
    run no completed none), the skill was still unwritten, so status sent the reader to run a sync while
    step 2's NEXT sent them to the folder question. The skill rule also yields when no live source but the
    inbox exists and the newest install run ended `next=no-folder`, the log read once: rule 2's own words.
    A folder added by hand, or no log, keeps the skill rule; a doctor fix still comes first."""
    table = local_source_table("work", folder) if case == "folder added by hand" else ""
    config = _setup(tmp_path, table)
    ensure_inbox(config.config_path)
    config = load_config(config.config_path)
    assert loop.skill_state(expand(config.docs_repo)) != "current"
    setup_log = tmp_path / "setup" / "install.log"
    setup_log.parent.mkdir(parents=True, exist_ok=True)
    if case != "no log":
        setup_log.write_text(_NONE_CLEAN + _BARE_NO_FOLDER, encoding="utf-8")
    monkeypatch.setenv(loop.SETUP_LOG_ENV, str(setup_log))
    skill_next = (
        f"NEXT: the agentsync-docs skill is missing or out of date: run `{BIN} sync` (it writes the skill; "
        "if this line is still here after that sync, the skills folder cannot be written: tell the operator)"
    )
    rule_2 = (
        "NEXT: no folder is synced yet: ask the operator which folders to sync "
        "(`~/src/agent-context-sync/scripts/install.sh --list-folders` lists them), then run "
        f"`{BIN} add-source '<folder>'` (the full path in single quotes, each ' in it written as '\\'') for "
        f"each, then `{BIN} sync`"
    )
    if case == "doctor fix":
        assert loop.next_step(config, fixes=["run the fix doctor names"]).lines()[0] == (
            "NEXT: run the fix doctor names"
        )
        return
    want = rule_2 if case == "bare no-folder run" else skill_next
    assert _lines(config) == [want]


def test_no_add_source_placeholder_is_double_quoted_and_its_fill_in_rule_survives_the_shell_c3722() -> None:
    """B13 round 49 C3722 (makes worse True for single quotes alone): loop.py's four `add-source "<folder>"`
    placeholders, filled in for a name holding `$`, ran it through the shell's expansion and exited 2 `no
    such folder`. No string agentsync's own code holds names `add-source "<` any more: each is
    `add-source '<folder>'` with the fill-in rule in words, which, followed for a name holding `$`, a
    backquote and an apostrophe, gives the shell the name byte for byte; install.sh's DRAFT_ADD_FROM is the
    nothing-to-draft parenthetical, byte for byte."""
    import ast  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    src = Path(loop.__file__).parent
    found: list[str] = []
    for module in ("loop.py", "cli.py", "cycle.py", "publish.py", "skill.py"):
        tree = ast.parse((src / module).read_text(encoding="utf-8"))
        docs = {
            id(n.body[0].value)
            for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef))
            and n.body
            and isinstance(n.body[0], ast.Expr)
            and isinstance(n.body[0].value, ast.Constant)
        }
        found += [
            f"{module}: {n.value}"
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and id(n) not in docs
            and 'add-source "<' in n.value
        ]
    assert not found, found
    assert loop.ADD_SOURCE_PLACEHOLDER == "`~/.local/bin/agentsync add-source '<folder>'`"
    assert loop.ADD_SOURCE_FILL_IN == "the full path in single quotes, each ' in it written as '\\''"
    said = f"{loop.ADD_SOURCE_PLACEHOLDER} ({loop.ADD_SOURCE_FILL_IN})"
    assert said in loop.NO_FOLDER_CHOSEN_LOOP_NEXT, loop.NO_FOLDER_CHOSEN_LOOP_NEXT
    name = "/Users/dana/Contoso $HOME `id` it's"
    filled = "'" + name.replace("'", "'\\''") + "'"  # the rule, followed as written
    command = loop.ADD_SOURCE_PLACEHOLDER.strip("`").replace("'<folder>'", filled)
    assert command.startswith("~/.local/bin/agentsync add-source '")
    argv = command.split(" ", 2)[2]
    out = subprocess.run(["/bin/sh", "-c", f"printf '%s' {argv}"], capture_output=True, check=True, text=True)
    assert out.stdout == name, out.stdout
    script = (Path(loop.__file__).parents[2] / "scripts" / "install.sh").read_text(encoding="utf-8")
    [line] = [ln.strip() for ln in script.splitlines() if ln.strip().startswith("DRAFT_ADD_FROM=")]
    shown = subprocess.run(
        ["/bin/bash", "-c", f'{line}; printf "%s" "$DRAFT_ADD_FROM"'],
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    assert shown == f"({loop.ADD_SOURCE_PLACEHOLDER}, {loop.ADD_SOURCE_FILL_IN})", shown
    # the nothing-to-draft line holds it, as test_nothing_to_draft_names_only_an_inbox_that_is_read_c2602 pins


# ---- rule 3: the sync has not caught up --------------------------------------------------------------------


def test_rule_3_never_synced(tmp_path: Path, folder: Path) -> None:
    config = _setup(tmp_path, local_source_table("work", folder))
    skill.write_skill(config.docs_repo)
    assert _lines(config) == [
        f"NEXT: 1 source not fully listed or converted yet (work): run `{BIN} sync` again"
    ]


def test_rule_3_two_sources_never_synced(tmp_path: Path, folder: Path) -> None:
    """B13 round 16 T86: rule 3's count, pinned at 2 (round 15 S65 pinned only 1)."""
    other = tmp_path / "Other"
    other.mkdir()
    (other / NOTE_NAME).write_text("The plan.\n", encoding="utf-8")
    config = _setup(tmp_path, local_source_table("work", folder), local_source_table("other", other))
    skill.write_skill(config.docs_repo)
    assert _lines(config) == [
        f"NEXT: 2 sources not fully listed or converted yet (other, work): run `{BIN} sync` again"
    ]


def test_rule_3_a_local_file_not_converted_yet(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    with Manifest(config.state_paths.db) as manifest:
        (row,) = [r for r in manifest.iter_items("work") if not r.is_dir]
        manifest.set_verdict("work", row.stable_id, Verdict.DEFERRED)  # e.g. over the source's max_files
    assert _lines(config) == [
        f"NEXT: 1 source not fully listed or converted yet (work): run `{BIN} sync` again"
    ]


# ---- online-only files never hold the loop at rule 3 ------------------------------------------------------


def test_online_only_deferrals_are_a_note_and_reach_rules_4_to_9(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A budget-0 first sync defers both online-only files; the one larger than the source's budget can never
    download on its own (a WAITING line), the other is a note. Neither holds the loop at rule 3."""
    (folder / "big.bin.txt").write_text("x" * 4000, encoding="utf-8")
    (folder / "small.txt").write_text("small\n", encoding="utf-8")
    online = {(folder / n).stat().st_ino for n in ("big.bin.txt", "small.txt")}
    real = materialise.is_dataless

    def fake(st: os.stat_result) -> bool:  # mocked SF_DATALESS: no File Provider in a test
        return st.st_ino in online or real(st)

    monkeypatch.setattr(materialise, "is_dataless", fake)
    monkeypatch.setattr(arm_local, "is_dataless", fake)
    config = _setup(tmp_path, local_source_table("work", folder) + "max_materialise_bytes = 1000\n")
    assert run_cycle(config, mode=None, budget_bytes=0).exit_code == 0
    waits_and_note = [
        "WAITING ON YOU: 1 online-only file in work is larger than the per-run download budget: run "
        f"`{BIN} materialise --budget BYTES` with BYTES above its size, or raise that source's "
        "max_materialise_bytes",
        "note: 1 online-only file in work waits for a later sync's download budget; it does not block the "
        "next step",
    ]
    assert _lines(config) == [
        f"NEXT: draft the baseline questions: follow step 1 (Draft) of {BASELINE}, then run `{BIN} sync`",
        *waits_and_note,
    ]
    _eval(config, "draft", "draft")
    assert _lines(config)[0].startswith("NEXT: stop: the operator confirms")
    _eval(config, "confirmed", "confirmed")
    assert loop.next_step(config).rule == 6
    _eval(config, "confirmed", "confirmed", "before")
    _hand_written(config, 1)
    assert _lines(config) == [
        f"NEXT: 1 curation row queued: run `{BIN} curate`, curate it, then run `{BIN} sync`; session done",
        *waits_and_note,
    ]


def test_an_os_refused_download_is_a_wait_until_a_later_sync_reads_it(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS refusing a download (EDEADLK) is no budget matter: a WAITING line, not the budget note, and never
    rule 3. A later sync that reads the file clears it."""
    (folder / "small.txt").write_text("small\n", encoding="utf-8")
    online = {(folder / "small.txt").stat().st_ino}
    real_dataless, real_materialise = materialise.is_dataless, arm_local.materialise

    def fake(st: os.stat_result) -> bool:  # mocked SF_DATALESS: no File Provider in a test
        return st.st_ino in online or real_dataless(st)

    def refuse(src: Path, dest: Path, budget: materialise.ByteBudget) -> materialise.MaterialiseResult:
        if src.name == "small.txt":
            raise DatalessRefusedError(str(src), EDEADLK, "materialisation refused (EDEADLK)")
        return real_materialise(src, dest, budget)

    monkeypatch.setattr(materialise, "is_dataless", fake)
    monkeypatch.setattr(arm_local, "is_dataless", fake)
    monkeypatch.setattr(arm_local, "materialise", refuse)
    config = _setup(tmp_path, local_source_table("work", folder))
    run_cycle(config, mode=None)
    assert _lines(config) == [
        f"NEXT: draft the baseline questions: follow step 1 (Draft) of {BASELINE}, then run `{BIN} sync`",
        "WAITING ON YOU: 1 online-only file in work could not be downloaded (macOS refused): in Finder, "
        f"choose Download Now (or Always Keep on This Device) on its folder, then run `{BIN} sync`",
    ]
    monkeypatch.setattr(arm_local, "materialise", real_materialise)
    assert run_cycle(config, mode=None).exit_code == 0
    assert _lines(config) == [
        f"NEXT: draft the baseline questions: follow step 1 (Draft) of {BASELINE}, then run `{BIN} sync`"
    ]


def test_the_online_only_waits_agree_with_a_count_of_two(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 16 T86: round 15 S65's over-budget and refused waits choose their noun, verb and pronoun by
    the count, and every pin used a count of 1: two files read "are", "their size" and "their folder"."""
    for name in ("big-1.bin.txt", "big-2.bin.txt"):
        (folder / name).write_text("x" * 4000, encoding="utf-8")
    online = {(folder / n).stat().st_ino for n in ("big-1.bin.txt", "big-2.bin.txt")}
    real_dataless, real_materialise = materialise.is_dataless, arm_local.materialise

    def fake(st: os.stat_result) -> bool:  # mocked SF_DATALESS: no File Provider in a test
        return st.st_ino in online or real_dataless(st)

    monkeypatch.setattr(materialise, "is_dataless", fake)
    monkeypatch.setattr(arm_local, "is_dataless", fake)
    config = _setup(tmp_path, local_source_table("work", folder) + "max_materialise_bytes = 1000\n")
    assert run_cycle(config, mode=None, budget_bytes=0).exit_code == 0
    assert _lines(config)[1:] == [
        "WAITING ON YOU: 2 online-only files in work are larger than the per-run download budget: run "
        f"`{BIN} materialise --budget BYTES` with BYTES above their size, or raise that source's "
        "max_materialise_bytes",
    ]

    def refuse(src: Path, dest: Path, budget: materialise.ByteBudget) -> materialise.MaterialiseResult:
        if src.name.startswith("big-"):
            raise DatalessRefusedError(str(src), EDEADLK, "materialisation refused (EDEADLK)")
        return real_materialise(src, dest, budget)

    monkeypatch.setattr(arm_local, "materialise", refuse)
    config = _setup(tmp_path / "again", local_source_table("work", folder))
    run_cycle(config, mode=None)
    assert _lines(config)[1:] == [
        "WAITING ON YOU: 2 online-only files in work could not be downloaded (macOS refused): in Finder, "
        f"choose Download Now (or Always Keep on This Device) on their folder, then run `{BIN} sync`",
    ]


def test_a_folder_a_sync_cannot_list_is_a_wait_and_reaches_rule_4(tmp_path: Path) -> None:
    """An empty folder in a OneDrive tree leaves every local walk incomplete, and no sync clears it: the
    operator's wait, never rule 3 (it would loop). The wait names the table as sources.toml writes it
    (``id = "work"``, so a search for the printed text finds it) and the file by its path, with ``~`` under
    the home folder (v10 rehearsal, 2026-10-08: it said ``id = 'work' in sources.toml``)."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(Path.home() / "agent-context", local_source_table("work", root))
    assert config.config_path == Path.home() / "agent-context" / "ctx" / "sources.toml"
    assert 'id = "work"\n' in config.config_path.read_text(encoding="utf-8")
    for _ in range(2):
        run_cycle(config, mode=None)
        assert _lines(config) == [
            f"NEXT: draft the baseline questions: follow step 1 (Draft) of {BASELINE}, then run `{BIN} sync`",
            "WAITING ON YOU: 1 empty cloud folder keeps the listing of work incomplete: an empty folder in "
            "a cloud folder is expected and loses nothing, but while the listing is incomplete, deletions in "
            "work are held, not applied, and another sync does not complete it; if the folder is "
            "meant to be empty, "
            f"run `{BIN} exclude-empty work` (it adds the folder to that source's exclude in "
            "~/agent-context/ctx/sources.toml; an excluded folder is not mirrored if it later gains files); "
            + _named(config, "work", "the folder"),
        ]
    with Manifest(config.state_paths.db) as manifest:
        assert not manifest.get_source("work").enumeration_complete  # type: ignore[union-attr]
        assert manifest.get_meta("empty_cloud_dirs:work") == '["Empty"]', "what the sync's walk found"
    state = (config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    # STATE.md and status give the same wait, but for where its folders are named: STATE.md names its own
    # ## work section, not itself (B13 round 8 J33)
    stated = _lines(config)[1].replace(
        _named(config, "work", "the folder"),
        f"the alarm line under ## work below names the folder (a plain `{BIN} sync` prints it too)",
    )
    assert stated != _lines(config)[1] and stated in state.splitlines(), "STATE.md and status give one wait"
    # The wait comes from that walk: status lists no folder of the source, here not even a missing one.
    shutil.move(root, root.with_name("Work moved"))
    assert f"run `{BIN} exclude-empty work`" in _lines(config)[1]
    shutil.move(root.with_name("Work moved"), root)
    # B13 round 4 Q71: the command the line names writes the exclude (the default globs kept). The wait is
    # gone and the step is to sync; that pass is complete.
    path = config.config_path
    assert cli.main(["exclude-empty", "work", "--config", str(path)]) == cli.EXIT_OK
    assert 'exclude = ["~$*", "*.tmp", ".~lock.*#", "/Empty/"]\n' in path.read_text(encoding="utf-8")
    config = load_config(path)
    assert _lines(config) == [
        f"NEXT: 1 source not fully listed or converted yet (work): run `{BIN} sync` again"
    ]
    run_cycle(config, mode=None)
    assert not any(ln.startswith("WAITING ON YOU") for ln in _lines(config))
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_source("work").enumeration_complete  # type: ignore[union-attr]
        assert manifest.get_meta("empty_cloud_dirs:work") == ""


def test_the_empty_folder_wait_points_where_a_plain_sync_names_its_folders(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 6 G13, G42: the wait sent the reader to ``sync -v``, a full sync, to learn folder names the
    plain sync's alarm line had already printed. It now points at that alarm, which every cycle (the
    background one too) keeps in STATE.md, so the names are reachable with no ``-v`` and no write; the
    alarm names five, and ``sync -v`` is named for the rest. The wait itself still names no folder, and the
    setup report shows STATE.md without its path."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    names = [f"Empty {c}" for c in "ABCDEF"]
    for name in names:
        (root / name).mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    capsys.readouterr()
    assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
    (alarm,) = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("    alarm: ")]
    assert all(f"'{n}'" in alarm for n in names[:5])
    assert f"(+1 more; `{BIN} sync -v` logs each one)" in alarm, "the alarm points past its five (H12)"
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert not any(n in wait for n in names), "the wait keeps a count and never a path"
    state_md = config.docs_repo / "_sync" / "STATE.md"
    assert f"{loop._shown(state_md)} keeps the alarm line for work, which names " in wait
    assert "sync -v" not in wait, "the alarm names it when it holds names back, never the wait (H12)"
    kept = [ln for ln in state_md.read_text(encoding="utf-8").splitlines() if ln.startswith("alarm: ")]
    assert any(all(f"'{n}'" in ln for n in names[:5]) for ln in kept), kept
    shown = setup_report._eval_by_name(wait, config)
    # B13 round 7 H36 (the report names the docs repo's STATE.md in words) and H35 (STATE.md first)
    assert "the docs repo's _sync/STATE.md keeps the alarm line for work, which names " in shown, shown
    assert str(config.docs_repo) not in shown


def test_one_empty_folder_is_never_sent_to_a_full_sync(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 7 H12, H35: one empty folder's wait ended "(the first five; `sync -v` logs each one)", which
    sends a reader with one folder to a full sync that downloads files, and named the alarm "a sync prints"
    first, which step 2 and status do not show. The alarm names its one folder, and neither line names
    ``sync -v``; the wait names STATE.md first. B13 round 10 L14, L36, L38: the wait said the alarm names
    "up to five, and how to list any more", a pointer an alarm of five or fewer folders lacks; it now says
    the pointer comes past five."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty A").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    capsys.readouterr()
    assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
    (alarm,) = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("    alarm: ")]
    assert "'Empty A'" in alarm and "sync -v" not in alarm and "more" not in alarm
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert "sync -v" not in wait and "first five" not in wait and "how to list any more" not in wait
    # B13 round 14 Q23, Q41: one folder stored, which the alarm names: no five clause
    assert wait.endswith(
        f"keeps the alarm line for work, which names the folder (a plain `{BIN} sync` prints it too)"
    )
    assert "up to five" not in wait, wait


def test_beside_a_fail_the_syncs_guard_stops_on_the_wait_says_the_sync_waits_on_it_c520(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C520 (ruling 60): with holds.json a folder, which the sync's guard stops on, the
    empty-folder wait said "(a plain sync prints it too)" while every sync stopped before its alarm. It now
    names the check whose [FAIL] stops it, keeps the exclude-empty offer, and a hold the hold list lost
    (whose sync runs) and no FAIL keep the plain words."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty A").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    cfg = str(config.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    plain = f"which names the folder (a plain `{BIN} sync` prints it too)"

    def wait() -> str:
        (line,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU") and "empty cloud" in ln]
        return line

    assert wait().endswith(plain), wait()
    state = expand(config.state_paths.root)
    holds = governance._holds_file(state)
    holds.mkdir(parents=True)
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) != cli.EXIT_OK, "the sync's guard stops on it"
    stopped = (
        f"which names the folder (once the governance.hold [FAIL] line is fixed, a plain `{BIN} sync` prints "
        "it too; until then no sync runs)"
    )
    assert wait().endswith(stopped) and f"`{BIN} exclude-empty work`" in wait(), wait()
    since = loop._named_since(config, "work", 2, stopped="governance.hold")
    assert since.endswith(
        f"once the governance.hold [FAIL] line is fixed, a plain `{BIN} sync` prints it again "
        "with the 2 folders left; until then no sync runs"
    ), since
    holds.rmdir()
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    holds.write_text('{"holds": []}\n', encoding="utf-8")
    assert governance.hold_list_state(state) == "lost"
    assert wait().endswith(plain), wait()


@pytest.mark.parametrize("which", ["governance", "policy"])
def test_a_config_table_that_does_not_load_is_a_sync_stop_c1246(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    """B13 round 37 C1246 (ruling 124): with [governance] history_days = "thirty", or a policy.toml that does
    not load, every sync exits 78 before its alarm, but _sync_stops was empty, so the wait still said a plain
    sync prints the alarm. The refusal is a stop: the wait names its [FAIL] line, as curate's fix and the
    heartbeat clause do, and with the table restored the plain words come back."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty A").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    cfg = str(config.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    plain = f"which names the folder (a plain `{BIN} sync` prints it too)"

    def wait_and_fails() -> tuple[str, set[str]]:
        capsys.readouterr()
        cli.main(["status", "--config", cfg])
        out = capsys.readouterr().out.splitlines()
        (line,) = [ln for ln in out if ln.startswith("WAITING ON YOU") and "empty cloud" in ln]
        return line, {ln.split()[1] for ln in out if ln.startswith("[FAIL] ")}

    table = config.config_path.read_text(encoding="utf-8")
    policy = config.config_path.parent / "policy.toml"
    check = "governance.config" if which == "governance" else "policy"
    if which == "governance":
        config.config_path.write_text(table + '\n[governance]\nhistory_days = "thirty"\n', encoding="utf-8")
    else:
        policy.write_text('[policy]\nrefuse_unlabelled = "maybe"\n', encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_CONFIG, "the cycle exits 78 on it"
    assert loop._sync_stops(config) == (check,)
    assert loop._sync_stopped_on(config) == check
    wait, fails = wait_and_fails()
    assert wait.endswith(
        f"which names the folder (once the {check} [FAIL] line is fixed, a plain `{BIN} sync` prints it too; "
        "until then no sync runs)"
    ), wait
    assert check in fails, fails
    assert f"no sync runs until the {check} [FAIL] line is fixed" in cli.curate_stop_fix(check)
    assert (
        doctor.stopped_listing_clause(check)
        == f"no sync lists it again until the {check} [FAIL] line is fixed"
    )
    config.config_path.write_text(table, encoding="utf-8")
    policy.unlink(missing_ok=True)
    assert loop._sync_stops(config) == ()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    wait, _fails = wait_and_fails()
    assert wait.endswith(plain), wait


@pytest.mark.parametrize("which", ["purge-record.json", "governance/suppressed.json", "hold-record.json"])
def test_a_governance_file_this_account_cannot_open_says_no_sync_runs_c639(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    """B13 round 32 C639 (ruling 65): with purge-record.json or the suppression list at 0000, every sync
    stopped on it in its refused kind, past the guard C520's wait asked, so the wait still said a plain sync
    prints the alarm. It names governance.suppressed, the check that FAILs either, until the mode is fixed;
    a hold record at 0000, which the sync runs over, keeps the plain words."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty A").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    cfg = str(config.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    plain = f"which names the folder (a plain `{BIN} sync` prints it too)"

    def wait() -> str:
        (line,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU") and "empty cloud" in ln]
        return line

    state = expand(config.state_paths.root)
    path = state / which
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"purge-record.json": '{"purges": []}', "hold-record.json": '{"holds": []}'}.get(which, "{}")
    path.write_text(body + "\n", encoding="utf-8")
    path.chmod(0o000)
    try:
        capsys.readouterr()
        rc = cli.main(["sync", "--config", cfg])
        if which == "hold-record.json":
            assert rc == cli.EXIT_OK and wait().endswith(plain), wait()
            return
        assert rc != cli.EXIT_OK, "the sync stops on it in its refused kind"
        stopped = (
            "which names the folder (once the governance.suppressed [FAIL] line is fixed, a plain "
            f"`{BIN} sync` prints it too; until then no sync runs)"
        )
        assert wait().endswith(stopped), wait()
    finally:
        path.chmod(0o600)
    assert wait().endswith(plain), wait()


def test_a_governance_folder_this_account_cannot_search_names_the_line_status_prints_c639(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """C639's review: with governance/ itself at 0000, the suppression list's refused read named
    governance.suppressed, a line status does not print (its fix is the folder's chmod, said on
    governance.hold's line). The wait names governance.hold, whose [FAIL] status prints."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    root.mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
    gov = governance.governance_dir(expand(config.state_paths.root))
    gov.mkdir(exist_ok=True)
    gov.chmod(0o000)
    try:
        assert loop._sync_stopped_on(config) == "governance.hold"
        capsys.readouterr()
        cli.main(["status", "--config", str(config.config_path)])
        out = capsys.readouterr().out.splitlines()
        assert [ln for ln in out if ln.startswith("[FAIL] governance.hold ")], out
    finally:
        gov.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
def test_a_wait_beside_two_sync_stops_names_both_fail_lines_c1048(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 36 C1048 (ruling 116, C933's unbuilt half): with governance/ and purge-record.json both
    refused, the wait named the folder's stop alone and said a plain sync prints the alarm once it is fixed,
    but after that chmod the sync still stopped on the record. The wait names every stop the sync meets, in
    its order, each a [FAIL] line status prints, and _sync_stopped_on stays the first; each chmod drops one,
    and with none left the plain words come back."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty A").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    cfg = str(config.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    state = expand(config.state_paths.root)
    gov = governance.governance_dir(state)
    if not gov.exists():
        assert loop._sync_stops(config) == ()  # a plain install: no governance/ is no stop
        gov.mkdir(mode=0o700)
    record = governance.purge_record_file(state)
    record.write_text('{"purges": []}\n', encoding="utf-8")
    lock = expand(config.state_paths.lock)
    lock.touch()

    def wait_and_fails() -> tuple[str, set[str]]:
        capsys.readouterr()
        cli.main(["status", "--config", cfg])
        out = capsys.readouterr().out.splitlines()
        (line,) = [ln for ln in out if ln.startswith("WAITING ON YOU") and "empty cloud" in ln]
        return line, {ln.split()[1] for ln in out if ln.startswith("[FAIL] ")}

    def stopped(*names: str) -> str:
        return (
            f"which names the folder (once {loop.fail_lines(names)}, a plain `{BIN} sync` prints it too; "
            "until then no sync runs)"
        )

    record.chmod(0o000)
    gov.chmod(0o000)
    try:
        assert loop._sync_stops(config) == ("governance.hold", "governance.suppressed")
        assert loop._sync_stopped_on(config) == "governance.hold"
        wait, fails = wait_and_fails()
        assert wait.endswith(stopped("governance.hold", "governance.suppressed")), wait
        assert "the governance.hold and governance.suppressed [FAIL] lines are fixed" in wait, wait
        assert {"governance.hold", "governance.suppressed"} <= fails, fails
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        capsys.readouterr()
        table = config.config_path.read_text(encoding="utf-8")
        cli.main(["exclude-empty", "work", "--config", cfg])  # the third writer: exclude-empty's own clause
        said = capsys.readouterr().out
        config.config_path.write_text(table, encoding="utf-8")  # the folder back in, for the waits below
        assert "once the governance.hold and governance.suppressed [FAIL] lines are fixed, " in said, said
        gov.chmod(0o700)
        wait, fails = wait_and_fails()
        assert wait.endswith(stopped("governance.suppressed")), wait
        assert "governance.suppressed" in fails, fails
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        lock.chmod(0o000)
        gov.chmod(0o000)
        assert loop._sync_stops(config) == ("lock", "governance.hold", "governance.suppressed")
        wait, fails = wait_and_fails()
        assert "the lock, governance.hold and governance.suppressed [FAIL] lines are fixed" in wait, wait
        assert {"lock", "governance.hold", "governance.suppressed"} <= fails, fails
    finally:
        gov.chmod(0o700)
        lock.chmod(0o600)
        record.chmod(0o600)
    assert loop._sync_stops(config) == () and loop._sync_stopped_on(config) is None
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    wait, _fails = wait_and_fails()
    assert wait.endswith(f"which names the folder (a plain `{BIN} sync` prints it too)"), wait


def test_a_wait_beside_two_guard_stops_names_both_fail_lines_c1301(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 37 C1301 (ruling 124): _sync_stops took the guard's first stop alone, so with a folder at
    heartbeat.json and one at purge-record.json the wait said a plain sync prints the alarm once the
    heartbeat line is fixed, and after that rmdir the sync still stopped on the record. Every stop of the
    guard is named, each a [FAIL] line status prints; with none left the plain words come back. A damaged
    governance file beside a not-a-file stop is named too."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty A").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    cfg = str(config.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    state = expand(config.state_paths.root)
    heartbeat = expand(config.state_paths.heartbeat)
    record = governance.purge_record_file(state)

    def wait_and_fails() -> tuple[str, set[str]]:
        capsys.readouterr()
        cli.main(["status", "--config", cfg])
        out = capsys.readouterr().out.splitlines()
        (line,) = [ln for ln in out if ln.startswith("WAITING ON YOU") and "empty cloud" in ln]
        return line, {ln.split()[1] for ln in out if ln.startswith("[FAIL] ")}

    def stopped(*names: str) -> str:
        return (
            f"which names the folder (once {loop.fail_lines(names)}, a plain `{BIN} sync` prints it too; "
            "until then no sync runs)"
        )

    heartbeat.unlink()
    heartbeat.mkdir()
    record.unlink(missing_ok=True)
    record.mkdir()
    assert loop._sync_stops(config) == ("heartbeat", "governance.suppressed")
    assert loop._sync_stopped_on(config) == "heartbeat"
    assert doctor.state_not_a_file(config, manifest=False, damaged=True, lost=True) == next(
        doctor.state_stops(config, manifest=False, damaged=True, lost=True)
    )
    wait, fails = wait_and_fails()
    assert wait.endswith(stopped("heartbeat", "governance.suppressed")), wait
    assert "the heartbeat and governance.suppressed [FAIL] lines are fixed" in wait, wait
    assert {"heartbeat", "governance.suppressed"} <= fails, fails
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    heartbeat.rmdir()
    assert loop._sync_stops(config) == ("governance.suppressed",)
    wait, fails = wait_and_fails()
    assert wait.endswith(stopped("governance.suppressed")), wait
    assert "governance.suppressed" in fails, fails
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    record.rename(state / "purge-record.json.aside")
    assert loop._sync_stops(config) == ()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    wait, _fails = wait_and_fails()
    assert wait.endswith(f"which names the folder (a plain `{BIN} sync` prints it too)"), wait
    # a not-a-file stop beside a damaged governance file: the damaged read runs on the regular file alone
    queue = governance.governance_dir(state) / "purge-queue.json"
    queue.parent.mkdir(mode=0o700, exist_ok=True)
    queue.write_text("{not json\n", encoding="utf-8")
    heartbeat.unlink()
    heartbeat.mkdir()
    assert loop._sync_stops(config) == ("heartbeat", "governance.purge_queue")
    wait, fails = wait_and_fails()
    assert wait.endswith(stopped("heartbeat", "governance.purge_queue")), wait
    assert {"heartbeat", "governance.purge_queue"} <= fails, fails


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
@pytest.mark.parametrize("mode", [0o000, 0o600])
def test_a_governance_folder_this_account_cannot_search_keeps_the_wait_and_statuss_lines_c829(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: int
) -> None:
    """B13 round 34 C829: with governance/ at 0000 (or 0600) the purge queue's refused open was a plain
    GovernanceError, not GovernanceUnreadError, so next_step dropped every wait (the empty-folder wait among
    them, which the report then filed as unexpected) and status collapsed to one "cannot read the state"
    line, its HOLD, last runs and source lines gone. The wait stays in the form beside the sync's stop, and
    status keeps its lines."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty A").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    cfg = str(config.config_path)
    held = '\n[governance]\nhold = true\nhold_reason = "Contoso matter 7"\nhold_owner = "Contoso legal"\n'
    config.config_path.write_text(config.config_path.read_text(encoding="utf-8") + held, encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    gov = governance.governance_dir(expand(config.state_paths.root))
    gov.mkdir(exist_ok=True)
    gov.chmod(mode)
    try:
        assert loop._sync_stopped_on(config) == "governance.hold"
        (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU") and "empty cloud" in ln]
        assert wait.endswith(
            f"which names the folder (once the governance.hold [FAIL] line is fixed, a plain `{BIN} sync` "
            "prints it too; until then no sync runs)"
        ), wait
        capsys.readouterr()
        cli.main(["status", "--config", cfg])
        out = capsys.readouterr().out.splitlines()
    finally:
        gov.chmod(0o700)
    assert any(ln.startswith("last runs:") for ln in out), out
    assert any(ln.startswith("HOLD: ") and "(config)" in ln for ln in out), out
    assert any(ln.startswith("WAITING ON YOU") and "empty cloud" in ln for ln in out), out
    assert loop.QUEUE_REFUSED_NOTE not in "\n".join(out), "the stopped sync's FAIL speaks, no note"
    # status maps the note to its own forms (C959): neither may stand in for the stopped sync's FAIL either
    assert loop.QUEUE_REFUSED_BARE not in "\n".join(out), "the stopped sync's FAIL speaks, no note"


def test_the_bare_queue_clauses_docstring_says_a_refused_table_prints_the_fail_c1027() -> None:
    """B13 round 36 C1027 (ruling 116): QUEUE_REFUSED_BARE's docstring said a refused [governance] prints no
    governance.purge_queue [FAIL] line, while since C958 it does (C959's test shows it). The docstring says
    the bare clause is for a status where no such line prints, and that a table that does not load takes
    the line's form."""
    tree = ast.parse(Path(inspect.getfile(loop)).read_text(encoding="utf-8"))
    body = tree.body
    (at,) = [
        n
        for n, node in enumerate(body)
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", "") == "QUEUE_REFUSED_BARE" for t in node.targets)
    ]
    doc = body[at + 1]
    assert isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant), (
        "QUEUE_REFUSED_BARE has no docstring"
    )
    words = " ".join(str(doc.value.value).split())
    assert "a refused [governance] prints none" not in words, words
    assert "since C958 a [governance] that does not load prints that line too" in words, words


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of any mode")
def test_a_purge_queue_this_account_cannot_open_is_still_named_by_a_sync_that_runs_c829(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """C829's verifier: widening the except alone made a sync over purge-queue.json at 0000 (which runs) say
    nothing of the queue in its output or STATE.md, the only record a background job keeps. A note says the
    queue cannot be opened and points at status's governance.purge_queue line."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    cfg = str(config.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    state = expand(config.state_paths.root)
    with Manifest(config.state_paths.db) as m:
        sid = next(r.stable_id for r in m.iter_items("work"))
    selector = governance.PurgeSelector(stable_id=sid, source_id="work")
    assert governance.enqueue_purge(state, selector, governance.PurgeReason.ERASURE_REQUEST)
    queue = governance._queue_file(state)
    queue.chmod(0o000)
    try:
        capsys.readouterr()
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
        said = capsys.readouterr()
        state_md = (config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    finally:
        queue.chmod(0o600)
    assert loop.QUEUE_REFUSED_NOTE in said.out + said.err, said
    assert loop.QUEUE_REFUSED_NOTE in state_md, state_md


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of any mode")
def test_status_points_the_refused_queues_note_at_its_own_fail_line_c959(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 35 C959 (ruling 109): the refused queue's note told a reader of status to run status. Status
    maps it at its render to `the governance.purge_queue [FAIL] line below says why` when it prints that line
    (a [governance] that does not load prints that line too since C958, but stops every sync, so the note is
    not said there since round 37 C1246), else to the bare clause; sync, curate and STATE.md keep the
    constant."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    cfg = str(config.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    state = expand(config.state_paths.root)
    with Manifest(config.state_paths.db) as m:
        sid = next(r.stable_id for r in m.iter_items("work"))
    selector = governance.PurgeSelector(stable_id=sid, source_id="work")
    assert governance.enqueue_purge(state, selector, governance.PurgeReason.ERASURE_REQUEST)
    queue = governance._queue_file(state)
    outs: list[str] = []
    loaded = Path(cfg).read_text(encoding="utf-8")
    queue.chmod(0o000)
    try:
        for table in ("", '\n[governance]\nhold = "yes"\n', "no queue line"):
            if table == "no queue line":  # a status that prints no governance.purge_queue [FAIL] line
                # over a table that loads: a refused one stops every sync, which says no note (C1246)
                Path(cfg).write_text(loaded, encoding="utf-8")
                real = cli._governance_checks
                monkeypatch.setattr(
                    cli,
                    "_governance_checks",
                    lambda c, real=real: [r for r in real(c) if r.name != "governance.purge_queue"],
                )
            elif table:
                path = Path(cfg)
                path.write_text(path.read_text(encoding="utf-8") + table, encoding="utf-8")
            capsys.readouterr()
            cli.main(["status", "--config", cfg])
            outs.append(capsys.readouterr().out)
    finally:
        queue.chmod(0o600)
    out = outs[0]
    assert loop.NOTE_PREFIX + loop.QUEUE_REFUSED_NOTE_STATUS in out.splitlines(), out
    assert "[FAIL] governance.purge_queue" in out and loop.QUEUE_REFUSED_NOTE not in out, out
    # a [governance] that does not load stops every sync (exit 78), so the note, which speaks of a sync that
    # runs over the refused queue, is not said; the queue's own [FAIL] line still is (B13 round 37 C1246)
    out = outs[1]
    assert "[FAIL] governance.config" in out and "[FAIL] governance.purge_queue" in out, out
    assert loop.QUEUE_REFUSED_BARE not in out, out
    bare = outs[2]
    assert loop.NOTE_PREFIX + loop.QUEUE_REFUSED_BARE in bare.splitlines(), bare
    assert loop.QUEUE_REFUSED_NOTE_STATUS not in bare and loop.QUEUE_REFUSED_NOTE not in bare, bare


def test_the_sixth_folder_is_pointed_at_when_the_waits_split_the_folders(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 7 H12: the alarm's five-name cap counts every unknown folder of the source, while each wait
    counts only its own kind; three empty folders and three that held files make two waits of three. The
    pointer at ``sync -v`` sits where the cap is applied, so the sixth folder is still reached from either
    wait, through the alarm STATE.md keeps."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    for c in "ABC":
        (root / f"Empty {c}").mkdir(parents=True)
        _write(root / f"Held {c}" / f"memo {c}.txt", f"Memo {c} for Project Alpha.\n")
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
    for c in "ABC":
        (root / f"Held {c}" / f"memo {c}.txt").unlink()
    capsys.readouterr()
    assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
    (alarm,) = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("    alarm: ")]
    assert alarm.count("'Empty ") + alarm.count("'Held ") == 5
    assert f"(+1 more; `{BIN} sync -v` logs each one)" in alarm
    waits = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert [w.split(" empty cloud folders")[0] for w in waits] == ["WAITING ON YOU: 3"] * 2, waits
    assert all(_named(config, "work", "").split(", which")[0] in w and "sync -v" not in w for w in waits)
    state_md = config.docs_repo / "_sync" / "STATE.md"
    kept = [ln for ln in state_md.read_text(encoding="utf-8").splitlines() if ln.startswith("alarm: ")]
    assert any(f"(+1 more; `{BIN} sync -v` logs each one)" in ln for ln in kept), kept


def test_six_empty_folders_on_one_wait_are_not_said_to_be_all_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 9 K40: with six empty folders the one exclude-empty wait said the alarm line "names the
    folder(s)", but the alarm names five and how to list the sixth. An empty-folder wait whose walk stored
    more than five now says the alarm names the folders, up to five, and past five how to list the rest; at
    one to five it names the folder(s) alone (B13 round 14 Q23, Q41; round 15 S45) (B13 round 10 L36: "up
    to five, and how to list any more" promised a pointer one to five folders lack); no path and no
    ``sync -v`` in the wait (round 7 H12, round 5 F43)."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    for n in range(1, 7):
        (root / f"Empty {n}").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    capsys.readouterr()
    assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
    (alarm,) = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("    alarm: ")]
    assert alarm.count("'Empty ") == 5 and f"(+1 more; `{BIN} sync -v` logs each one)" in alarm, alarm
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait.startswith("WAITING ON YOU: 6 empty cloud folders keep the listing of work incomplete")
    assert wait.endswith(
        "keeps the alarm line for work, which names the folders, up to five, and past five how to list the "
        f"rest (a plain `{BIN} sync` prints it too)"
    ), wait
    assert "Empty 1" not in wait and "sync -v" not in wait
    state = (config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert (
        "the alarm line under ## work below names the folders, up to five, and past five how to list the "
        "rest" in state
    )


def test_the_empty_folders_keep_finders_order_in_the_alarm_the_stored_list_and_the_exclude_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 27 P128: the walk sorted its empty folders by code point, so the alarm named 'Empty
    Subfolder 10' to '13' then '8', and held '9' back behind "+1 more". The walk sorts them once, Finder's
    way (a run of digits by its number, case folded), so the alarm, the stored list and the exclude line's
    first five all name 8 to 12, and agree that 13 is the one held back."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    names = [f"Empty Subfolder {n}" for n in range(8, 14)]
    for name in names:
        (root / name).mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    capsys.readouterr()
    assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
    (alarm,) = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("    alarm: ")]
    shown = ", ".join(repr(n) for n in names[:5])
    assert f"{shown} (+1 more; `{BIN} sync -v` logs each one)" in alarm, alarm
    with Manifest(config.state_paths.db) as m:
        stored = json.loads(m.get_meta("empty_cloud_dirs:work") or "[]")
    assert stored == names, stored
    (src,) = [s for s in config.sources if s.id == "work"]
    advice = arm_local.exclude_advice(src, stored, "~/agent-context/sources.toml")
    assert all(f'"/{n}/"' in advice for n in names[:5]) and names[5] not in advice, advice
    assert sorted(["b 2", "B 10", "a 10", "A 9"], key=arm_local.natural_key) == ["A 9", "a 10", "b 2", "B 10"]
    # B13 round 28 I24, I105: Finder's order (localizedStandardCompare, measured on this Mac): a space, then
    # punctuation, before digits and letters, a component at a time, and fewer zeros first
    by_key = functools.partial(sorted, key=arm_local.natural_key)
    assert by_key(["b10", "b 2", "b2", "Empty Subfolder"]) == ["b 2", "b2", "b10", "Empty Subfolder"]
    assert by_key(["a1", "a 1", "a_1"]) == ["a 1", "a_1", "a1"]
    assert by_key(["b10", "b 2", "b2", "b-2", "file01", "file1", "x/a10/c", "x/a 2"]) == [
        "b 2",
        "b-2",
        "b2",
        "b10",
        "file1",
        "file01",
        "x/a 2",
        "x/a10/c",
    ]
    assert by_key(["b2", "B 2", "b 2", "b_2", "b.2", "b-2"]) == ["b 2", "B 2", "b_2", "b-2", "b.2", "b2"]
    # B13 round 29 C212: an accent is taken off its letter for the tokens and breaks a tie after them, before
    # the zeros, acute before grave, in NFC and NFD alike (localizedStandardCompare, measured on this Mac)
    finder = [
        ["Ecole", "\u00c9t\u00e9 2026", "Etude", "Facture"],
        ["e", "\u00e9", "f"],
        ["\u00f1u", "nz", "oa"],
        ["\u00d6lbild", "Oz", "Pa"],
        ["e1", "e01", "\u00e91", "\u00e901"],
        ["E", "\u00c9", "\u00e8"],
        ["Ee", "\u00c9e", "\u00e8e"],
        ["Viet", "Vi\u00eat", "Vi\u1ec7t"],
        ["1 \u00c9t\u00e9", "01 \u00c9t\u00e9"],  # the accents per letter: a zero moves none of them
        ["e1\u00e9", "e01\u00e9"],
    ]
    for form in ("NFC", "NFD"):
        for listed in finder:
            names = [unicodedata.normalize(form, n) for n in listed]
            assert by_key(reversed(names)) == names, (form, names)
    # Finder puts "straße" first; the accents' trim keeps it tied with "strasse", as the key before did
    assert by_key(["strat", "stra\u00dfe", "strasse", "strase"]) == [
        "strase",
        "strasse",
        "stra\u00dfe",
        "strat",
    ]


def test_status_points_the_heartbeat_at_a_wait_only_while_the_loop_has_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R151: status reads the loop before its checks. While the empty cloud folder's wait is there, the
    incomplete listing's check points at it (R38: no command, since status prints it); once the folder is
    excluded and no sync has run, the loop's step is to sync again and so is the check's, with no note."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    for _ in range(3):
        run_cycle(config, mode=None)

    def heartbeat() -> CheckResult:
        (r,) = [c for c in cli._build_status(config).checks if c.name == "heartbeat.work"]
        assert not r.ok and r.detail.startswith("enumeration incomplete for 3"), r
        return r

    # B13 round 6 G44: one wait about work, so "the line", as the sync's alarm says it
    assert heartbeat().fix == (
        "the WAITING ON YOU line about work says what stops the listing and what to do: another sync "
        "does not clear it"
    )
    assert loop.next_step(config, count_queue=False).wait_counts == {"work": 1}
    # a breaker wait names work too, so two lines are about it: "each" (G44 review)
    now = datetime.now(UTC)
    with Manifest(config.state_paths.db) as manifest:
        manifest.trip_breaker(
            "work",
            candidates=1,
            tripped_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            until=(now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    assert loop.next_step(config, count_queue=False).wait_counts == {"work": 2}
    assert (heartbeat().fix or "").startswith("each WAITING ON YOU line about work ")
    with Manifest(config.state_paths.db) as manifest:
        manifest.clear_breaker("work")
    path = config.config_path
    path.write_text(path.read_text(encoding="utf-8") + 'exclude = ["/Empty/"]\n', encoding="utf-8")
    config = load_config(path)
    assert heartbeat().fix == "~/.local/bin/agentsync sync; another full walk lists it"
    _assert_fix_parses(heartbeat().fix)
    monkeypatch.setenv(loop.NO_NEXT_HINT_ENV, "1")
    r = heartbeat()
    # B13 round 8 J12: install.sh's status names no sync to run, since install's own sync runs next
    assert r.fix is None and r.note == doctor._LISTING_YOURS_NOTE


def test_status_says_each_wait_line_when_one_source_has_more_than_one(tmp_path: Path) -> None:
    """B13 round 6 G44: the heartbeat fix says "the WAITING ON YOU line" only when status knows exactly one
    wait explains it. One source's empty-folder block can print up to three, here the clear line and the
    gone line, so the count is of the waits, never of the checks (one per source)."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    for name in ("first.txt", "second.txt"):
        _write(root / "Reports" / "2026" / name, "The quarter closed on time.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    run_cycle(config, mode=None)
    shutil.rmtree(root / "Reports" / "2026")
    (root / "Reports" / "2026").mkdir()
    for _ in range(3):
        run_cycle(config, mode=None)
    step = loop.next_step(config, count_queue=False)
    assert len(step.waits) == 2 and step.checks == ("heartbeat.work",) and step.wait_counts == {"work": 2}
    (r,) = [c for c in cli._build_status(config).checks if c.name == "heartbeat.work"]
    assert r.fix == (
        "each WAITING ON YOU line about work says what stops the listing and what to do: another sync "
        "does not clear it"
    )
    # without the loop's count (the setup report's doctor), "each" stays: it may show none
    from agentsync.ops import doctor  # noqa: PLC0415

    (r,) = [c for c in doctor._check_heartbeat(config) if c.name == "heartbeat.work"]
    assert r.fix is not None and r.fix.startswith("each WAITING ON YOU line about work ")


def test_status_next_is_the_loops_with_and_without_a_fail(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R151 review: status reads the loop before its checks, without rule 9's count of the queue. Its NEXT
    is still the loop's, byte for byte: rule 9's count with no FAIL, and rule 1's step with one, which reads
    no queue at all (as before); the queue is counted no more often than before."""
    config = _synced(tmp_path, folder)
    _hand_written(config, 1)
    counted: list[int] = []
    real = loop.queue_rows

    def queue_rows(cfg: Config) -> int:
        counted.append(1)
        return real(cfg)

    monkeypatch.setattr(loop, "queue_rows", queue_rows)
    fail = CheckResult("fake.check", False, "broken", Severity.ERROR, fix="do the thing")
    for checks in ([], [fail]):
        monkeypatch.setattr(cli, "_status_checks", lambda config, **kw: list(checks))  # noqa: B023
        counted.clear()
        status = cli._build_status(config)
        reads = len(counted)
        want = loop.next_lines(config, fixes=[cli._fail_step(c) for c in checks])
        assert list(status.loop) == want and want[0].startswith("NEXT: "), want
        # The loop line counts the queue once ("to curate N"); rule 9 once more, and rule 1 not at all.
        if checks:
            assert reads == 1 and want[0].startswith("NEXT: the fake.check check failed"), reads
        else:
            assert reads == 2 and want[0].startswith("NEXT: 1 curation row queued"), reads


def test_the_exclude_wait_counts_the_mirrored_files_the_walk_did_not_list(tmp_path: Path) -> None:
    """N26: while a cloud folder keeps the listing incomplete, files deleted upstream stay mirrored, and the
    wait counts them (never a path), so the person knows what completing the listing checks. The paste
    retires none of them: the first complete pass marks them absent, the next removes them as deleted."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty").mkdir(parents=True)
    for n in range(6):
        _write(root / "Planning" / f"plan {n}.txt", f"Plan {n} is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    run_cycle(config, mode=None)
    first = next(ln for ln in _lines(config) if ln.startswith("WAITING ON YOU: 1 empty cloud folder "))
    assert first.endswith("later gains files); " + _named(config, "work", "the folder")), "none missed yet"
    for n in range(4):
        (root / "Planning" / f"plan {n}.txt").unlink()
    run_cycle(config, mode=None)
    wait = next(ln for ln in _lines(config) if ln.startswith("WAITING ON YOU: 1 empty cloud folder "))
    assert wait == first + (
        "; the last walk of work did not list 4 files the mirror still has: once the listing is complete, "
        "later syncs take out the pages of those still absent, with the usual deletion check"
    )
    assert "plan" not in wait.lower() and "Planning" not in wait
    # A row last listed under an earlier `path` is retired as a scope change, not checked: not counted.
    with Manifest(config.state_paths.db) as manifest:
        kept = manifest.get_meta("scope_root:work")
        manifest.set_meta("scope_root:work", f"99:{root}")
    assert not any("did not list" in ln for ln in _lines(config))
    with Manifest(config.state_paths.db) as manifest:
        manifest.set_meta("scope_root:work", kept or "")
    path = config.config_path
    path.write_text(path.read_text(encoding="utf-8") + 'exclude = ["~$*", "*.tmp", ".~lock.*#", "/Empty/"]\n')
    config = load_config(path)
    run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_source("work").enumeration_complete  # type: ignore[union-attr]
        assert manifest.live_count("work") == 6, "the paste retired none of them"
        assert manifest.unlisted_count("work") == 4
    run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.live_count("work") == 2, "absent from two complete passes: deletion notices now"
        assert manifest.unlisted_count("work") == 0


def test_a_pass_that_failed_after_its_walk_counts_no_file_as_not_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N26: a pass that fails after its walk and before its transaction commits records a FULL run_sources
    row with its error and stamps no row. Counted against it, every mirrored file reads as not listed."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty").mkdir(parents=True)
    for n in range(6):
        _write(root / "Planning" / f"plan {n}.txt", f"Plan {n} is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    run_cycle(config, mode=None)
    first = next(ln for ln in _lines(config) if ln.startswith("WAITING ON YOU: 1 empty cloud folder "))

    def fail(*args: object, **kwargs: object) -> object:
        raise RuntimeError("the classifier failed")

    monkeypatch.setattr(cycle_module, "_classify_pass", fail)
    run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.last_source_pass("work").error  # type: ignore[union-attr]
        assert manifest.unlisted_count("work") == 0
    assert first in _lines(config), "the wait stands, with no count"


def test_an_empty_cloud_folder_that_held_mirrored_files_gets_no_exclude_line(tmp_path: Path) -> None:
    """A folder usually becomes empty because its files were removed upstream, and while the listing is
    incomplete those deletions are held. Excluding the folder would retire their pages as a scope change:
    no deletion breaker, no purge queued. So the line to paste names only folders with nothing mirrored
    below them, and the other folders get the count and the consequence instead."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    for name in ("first.txt", "second.txt"):
        _write(root / "Reports" / "2026" / name, "The quarter closed on time.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    run_cycle(config, mode=None)
    shutil.rmtree(root / "Reports" / "2026")
    (root / "Reports" / "2026").mkdir()
    run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.live_count("work") == 3, "the listing is incomplete: both deletions are held"
    waits = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    # B13 round 13 O35: each line's own count is 1, and "the folders" counts the two the alarm names
    assert waits == [
        "WAITING ON YOU: 1 empty cloud folder keeps the listing of work incomplete: an empty folder in "
        "a cloud folder is expected and loses nothing, but while the listing is incomplete, deletions in "
        "work are held, not applied, and another sync does not complete it; if the folder is "
        "meant to be empty, "
        f"run `{BIN} exclude-empty work` (it adds the folder to that source's exclude in "
        f"{config.config_path}; an "
        "excluded folder is not mirrored if it later gains files); " + _named(config, "work", "the folders"),
        "WAITING ON YOU: 1 empty cloud folder in work held 2 files the mirror still has (the listing "
        "stays incomplete, so their deletion is held; another sync does not clear it): if the files were "
        "removed on purpose, remove the empty folder from the cloud drive too, and later syncs take the "
        "pages out with the usual deletion check; excluding such a folder instead retires its pages at "
        "once, with no deletion check and no purge queued; " + _named(config, "work", "the folders"),
    ]
    # B13 round 16 T39: the walk missed only the folder's own two files, which its line already counts and
    # says later syncs take out: no "in all" saying them again
    assert sum(w.count("did not list") for w in waits) == 0, waits
    assert not any("Reports" in ln or "2026" in ln for ln in _lines(config))
    # Removed upstream too, the folder no longer stops the listing once the other one is excluded, and the
    # deletions take the usual path: absent from two complete passes, then gone.
    shutil.rmtree(root / "Reports")
    (root / "Empty").rmdir()
    for _ in range(3):
        run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_source("work").enumeration_complete  # type: ignore[union-attr]
        assert manifest.live_count("work") == 1
    assert [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")] == [
        f"WAITING ON YOU: 2 queued purges: preview with `{BIN} purge --queue --dry-run` (writes nothing) "
        f"before you run `{BIN} purge --queue` (rewrites history)"
    ], "deleted upstream, not retired: each deletion queued its purge"


def test_a_gone_folder_line_says_in_all_only_for_files_missed_beside_its_own(tmp_path: Path) -> None:
    """B13 round 16 T39: the gone line's "in all" said its one missed file twice when the walk missed no
    other. With a file also gone elsewhere, the count is more than the folder's own: "in all" stays, and says
    which of them lie under the folder, as the could-not-be-listed line does."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    _write(root / "Gone" / "old.txt", "An old memo.\n")
    _write(root / "Other" / "kept.txt", "The plan.\n")
    _write(root / "Other" / "dropped.txt", "A draft.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    run_cycle(config, mode=None)
    (root / "Gone" / "old.txt").unlink()
    (root / "Other" / "dropped.txt").unlink()
    run_cycle(config, mode=None)
    [gone] = [ln for ln in _lines(config) if "empty cloud folder in work held 1 file" in ln]
    assert gone.endswith(
        "; in all, the last walk of work did not list 2 files the mirror still has, the one under the empty "
        "folder above among them: once the listing is complete, later syncs take out the pages of those "
        "still absent, with the usual deletion check"
    ), gone


def test_an_empty_cloud_folder_in_an_inbox_gets_the_waits_of_a_local_source(tmp_path: Path) -> None:
    """b13 N27 (b): an empty cloud folder keeps an inbox's listing incomplete on every pass, as in a local
    source, so it gets the same WAITING ON YOU lines (the exclude line only for a folder with nothing
    mirrored below it), never the inbox note's "a later sync lists it"; once the folders are gone the
    held deletion takes the usual path."""
    box = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Drop"
    (box / "Empty").mkdir(parents=True)
    for rel in ("keep.txt", "Kept/old.txt"):
        _write(box / rel, "The purchase order is approved.\n")
    config = _setup(tmp_path, inbox_source_table("drop", box) + "quiescence_s = 0\n")
    run_cycle(config, mode=None)
    (box / "Kept" / "old.txt").unlink()
    for _ in range(2):
        run_cycle(config, mode=None)
        with Manifest(config.state_paths.db) as manifest:
            assert manifest.live_count("drop") == 2, "the listing is incomplete: the deletion is held"
        lines = _lines(config)
        assert [ln for ln in lines if ln.startswith("WAITING ON YOU")] == [
            "WAITING ON YOU: 1 empty cloud folder keeps the listing of drop incomplete: an empty folder in "
            "a cloud folder is expected and loses nothing, but while the listing is incomplete, deletions in "
            "drop are held, not applied, and another sync does not complete it; if the folder is "
            "meant to be empty, "
            f"run `{BIN} exclude-empty drop` (it adds the folder to that source's exclude in "
            f"{config.config_path}; "
            "an excluded folder is not mirrored if it later gains files); "
            + _named(config, "drop", "the folders"),
            "WAITING ON YOU: 1 empty cloud folder in drop held 1 file the mirror still has (the "
            "listing stays incomplete, so its deletion is held; another sync does not clear it): if the "
            "file was removed on purpose, remove the empty folder from the cloud drive too, and later "
            "syncs take its page out with the usual deletion check; excluding such a folder instead retires "
            "its page at once, with no deletion check and no purge queued; "  # one file, one page (U51)
            + _named(config, "drop", "the folders"),
        ]  # B13 round 16 T39: its one missed file is the folder's own, said once
        assert not any("did not list" in ln for ln in lines), lines
        assert not any(ln.startswith("note: ") for ln in lines)
    (box / "Empty").rmdir()
    (box / "Kept").rmdir()
    for _ in range(3):
        run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_source("drop").enumeration_complete  # type: ignore[union-attr]
        assert manifest.live_count("drop") == 1
    assert [ln for ln in _lines(config) if ln.startswith(("WAITING ON YOU", "note: "))] == [
        f"WAITING ON YOU: 1 queued purge: preview with `{BIN} purge --queue --dry-run` (writes nothing) "
        f"before you run `{BIN} purge --queue` (rewrites history)"
    ], "deleted, not retired: the deletion queued its purge"


def test_doctor_points_an_inbox_held_by_an_empty_cloud_folder_at_the_loops_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop said another sync does not clear an inbox's empty cloud folder while doctor's heartbeat fix
    said a full pass clears it. Doctor now asks the loop's own predicate: that inbox gets the local folder's
    status pointer (a note under install.sh), and an inbox left incomplete by anything else keeps sync -v
    (B13 round 2 R53)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - only this test needs it

    cloud = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso"
    held, other = cloud / "Drop", cloud / "Bare"
    (held / "Empty").mkdir(parents=True)
    _write(held / "keep.txt", "The purchase order is approved.\n")
    other.mkdir()
    config = _setup(
        tmp_path, inbox_source_table("drop", held) + "quiescence_s = 0\n" + inbox_source_table("bare", other)
    )
    for _ in range(4):
        run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        by_id = {s.id: s for s in config.sources}
        assert loop.empty_cloud_folders_held(manifest, by_id["drop"])
        assert not loop.empty_cloud_folders_held(manifest, by_id["bare"])
    assert "heartbeat.drop" in loop.next_step(config, count_queue=False).checks
    checks = {c.name: c for c in doctor._check_heartbeat(config)}
    assert checks["heartbeat.drop"].fix == (
        "each WAITING ON YOU line about drop says what stops the listing and what to do: another sync does "
        "not clear it"
    )
    assert (
        checks["heartbeat.bare"].fix
        == "~/.local/bin/agentsync sync -v; a full pass that lists all of bare clears this"
    )
    monkeypatch.setenv(loop.NO_NEXT_HINT_ENV, "1")
    checks = {c.name: c for c in doctor._check_heartbeat(config)}
    assert (checks["heartbeat.drop"].fix, checks["heartbeat.drop"].note) == (
        None,
        doctor._LISTING_YOURS_NOTE,
    )
    assert checks["heartbeat.bare"].fix is not None and checks["heartbeat.bare"].note is None


def test_an_inbox_file_the_walk_withheld_is_not_in_the_count(tmp_path: Path) -> None:
    """b13 R101 (was §16.39 N26's Known limit): an inbox walk leaves a file that changed too recently out
    of its listing, but the file is there: the pass stamps its row seen, so it never counts as "not listed"
    beside an empty cloud folder, and is never a deletion candidate."""
    box = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Drop"
    (box / "Empty").mkdir(parents=True)
    _write(box / "keep.txt", "The purchase order is approved.\n")
    config = _setup(tmp_path, inbox_source_table("drop", box) + "quiescence_s = 0\n")
    run_cycle(config, mode=None)
    paste = (
        "WAITING ON YOU: 1 empty cloud folder keeps the listing of drop incomplete: an empty folder in "
        "a cloud folder is expected and loses nothing, but while the listing is incomplete, deletions in "
        "drop are held, not applied, and another sync does not complete it; if the folder is "
        "meant to be empty, "
        f"run `{BIN} exclude-empty drop` (it adds the folder to that source's exclude in "
        f"{config.config_path}; an "
        "excluded folder is not mirrored if it later gains files); " + _named(config, "drop", "the folder")
    )
    assert [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")] == [paste]
    ahead = time.time() + 3600  # dated ahead of the clock: withheld by every walk, and never waited for
    os.utime(box / "keep.txt", (ahead, ahead))
    run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.unlisted_count("drop") == 0
        assert manifest.unseen_live("drop", manifest.last_runs(1)[0][0]) == []
        assert manifest.live_count("drop") == 1, "withheld, not deleted"
    assert [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")] == [paste]


def test_withheld_inbox_files_leave_a_real_deletion_in_the_count(tmp_path: Path) -> None:
    """b13 R101: held-back files (new ones with no row, and a mirrored one) take nothing off the count of
    mirrored files the walk did not list: a file deleted upstream still counts, alone."""
    box = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Drop"
    (box / "Empty").mkdir(parents=True)
    for name in ("keep.txt", "gone.txt"):
        _write(box / name, f"The purchase order for {name} is approved.\n")
    config = _setup(tmp_path, inbox_source_table("drop", box) + "quiescence_s = 0\n")
    run_cycle(config, mode=None)
    (box / "gone.txt").unlink()
    ahead = time.time() + 3600
    for name in ("keep.txt", "new 1.txt", "new 2.txt", "new 3.txt"):
        _write(box / name, "Still being written.\n")
        os.utime(box / name, (ahead, ahead))
    run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.unlisted_count("drop") == 1
        assert manifest.live_count("drop") == 2, "the listing is incomplete: the deletion is held"
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait.endswith(
        "; the last walk of drop did not list 1 file the mirror still has: once the listing is complete, "
        "later syncs take out its page if it is still absent, with the usual deletion check"
    )


def test_an_inbox_listing_left_incomplete_by_no_empty_folder_promises_nothing(tmp_path: Path) -> None:
    """b13 N27 (b): an empty inbox root in a cloud tree is unknown on every pass too (and so is a folder
    it cannot read): the general note says which cause a later sync clears, and what names the cause."""
    box = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Drop"
    box.mkdir(parents=True)
    config = _setup(tmp_path, inbox_source_table("drop", box))
    run_cycle(config, mode=None)
    notes = [ln for ln in _lines(config) if ln.startswith("note: ")]
    assert notes == [
        "note: the inbox (drop) was not fully listed: a later sync lists a file that was still being "
        "written, but not a folder it cannot read or an empty cloud folder "
        f"(`{BIN} sync -v` names the cause); it does not block the next step"
    ]


@pytest.mark.skipif(sys.platform != "darwin", reason="off macOS the attribute read fails: a domain")
@pytest.mark.usefixtures("real_domain_check")
def test_an_empty_folder_in_a_plain_provider_folder_gets_no_wait(tmp_path: Path) -> None:
    """b13 R1: a rehearsal's sandbox makes its provider folder with mkdir, not a File Provider domain, so an
    empty subfolder there is just empty: the listing completes and no wait asks for an exclude."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Project Alpha"
    (root / "Empty Subfolder").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    run_cycle(config, mode=None)
    assert not any(ln.startswith(("WAITING ON YOU", "note: ")) for ln in _lines(config))
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_source("work").enumeration_complete  # type: ignore[union-attr]
        assert manifest.get_meta("empty_cloud_dirs:work") in (None, "")


def test_a_walk_incomplete_only_for_its_sentinel_gets_a_sentinel_wait(tmp_path: Path) -> None:
    """A missing sentinel also leaves every local walk incomplete, with no empty folder to name. B13 round 11
    M59: the wait said folders could not be listed and offered a grant or an exclude, though every folder
    was listed and neither clears a sentinel; with no folder stored by that walk the sentinel is the only
    cause, so the wait says so, offers no exclude, and names where the sentinel is set. A sentinel beside a
    folder the walk stored keeps the folder wait."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root) + 'sentinel = "KEEP.txt"\n')
    run_cycle(config, mode=None)
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait == (
        "WAITING ON YOU: the sentinel set for work was missing at its last sync, so its listing is "
        "incomplete and deletions in work are held (another sync does not clear it): restore it in the "
        'folder of work, or change or remove sentinel in [[source]] id = "work" in '
        f"{loop._shown(config.config_path)}"
    )
    assert "could not be listed" not in wait and "exclude" not in wait and "KEEP.txt" not in wait
    (alarm,) = [ln for ln in _kept_alarms(config) if "sentinel" in ln]
    assert "unknown dir" not in alarm, alarm
    # §16.39 N16: the wait explains that source's heartbeat warn
    assert loop.next_step(config, count_queue=False).checks == ("heartbeat.work",)


def _sentinel_missed(tmp_path: Path) -> tuple[Config, Path]:
    """A local source whose sentinel KEEP.txt was missing at its one sync: the sentinel wait."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root) + 'sentinel = "KEEP.txt"\n')
    run_cycle(config, mode=None)
    assert any("the sentinel set for work was missing" in ln for ln in _lines(config))
    return config, root


@pytest.mark.parametrize("sentinel", ["", 'sentinel = "Quarterly Note.txt"\n'])
def test_a_sentinel_removed_or_changed_after_a_miss_says_sync_again(tmp_path: Path, sentinel: str) -> None:
    """B13 round 12 N51: the sentinel wait keyed on today's sources.toml, so removing the sentinel as it says
    turned it into "one or more folders in work could not be listed ... another sync does not clear it" with
    a grant or an exclude as the fix, though no such folder exists and one sync cleared it; changing it to a
    file that exists kept the sentinel wait. The walk stores the sentinel it missed, and once sources.toml no
    longer sets that one, the next sync looks again."""
    config, _root = _sentinel_missed(tmp_path)
    path = config.config_path
    path.write_text(path.read_text(encoding="utf-8").replace('sentinel = "KEEP.txt"\n', sentinel))
    config = load_config(path)
    step = loop.next_step(config, count_queue=False)
    assert step.rule == 3 and "work" in step.step and not step.waits, step
    assert "heartbeat.work" not in step.checks
    run_cycle(config, mode=None)
    assert not any(ln.startswith("WAITING ON YOU") for ln in _lines(config))
    assert loop.next_step(config, count_queue=False).rule != 3


def test_a_walk_from_before_the_stored_folders_never_blames_a_present_sentinel(tmp_path: Path) -> None:
    """B13 round 12 N51: a walk from before B13 round 10 L68 stored no folder, and with a sentinel set it
    landed on "the sentinel set for work was missing" whatever the cause, here a locked folder beside a
    present sentinel. The sentinel wait now needs the miss the walk stored; with none, the folder wait keeps
    every cause."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    _write(root / "KEEP.txt", "keep\n")
    _write(root / "Zz Locked" / "memo.txt", "Memo for Project Alpha.\n")
    config = _setup(tmp_path, local_source_table("work", root) + 'sentinel = "KEEP.txt"\n')
    (root / "Zz Locked").chmod(0)
    try:
        run_cycle(config, mode=None)
    finally:
        (root / "Zz Locked").chmod(0o755)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_meta(cycle_module._SENTINEL_MISSING_META + "work") in (None, "")
        for meta in (cycle_module._UNLISTED_DIRS_META, cycle_module._UNLISTED_KINDS_META):
            manifest.set_meta(meta + "work", "")
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert "the sentinel set for work was missing" not in wait, wait
    assert "could not be listed (no access, or a missing folder or sentinel; another sync" in wait, wait


def _locked_then_excluded(tmp_path: Path, folder: Path, *, mirrored: bool) -> Config:
    """``Locked`` under ``folder`` could not be listed at the last sync (after one that mirrored its file
    when ``mirrored``), and sources.toml excludes it since."""
    _write(folder / "Locked" / "memo.txt", "Memo for Project Alpha.\n")
    config = _setup(tmp_path, local_source_table("work", folder))
    if mirrored:
        run_cycle(config, mode=None)
    (folder / "Locked").chmod(0)
    try:
        run_cycle(config, mode=None)
        assert any("could not be listed" in ln for ln in _lines(config))
        path = config.config_path
        path.write_text(path.read_text(encoding="utf-8") + 'exclude = ["/Locked/"]\n', encoding="utf-8")
        return load_config(path)
    finally:
        (folder / "Locked").chmod(0o755)


@pytest.mark.parametrize("mirrored", [False, True])
def test_a_folder_excluded_since_the_walk_that_could_not_list_it_says_sync_again(
    tmp_path: Path, folder: Path, mirrored: bool
) -> None:
    """B13 round 12 N52: once the folder a walk could not list is excluded, status kept "one or more folders
    in work could not be listed (... another sync does not clear it)", with the generic grant as its fix
    (and, mirrored first, the warning against the exclude already made), though the next sync completed the
    listing. As with stored empty cloud folders all excluded since (B13 round 11 M58), it is rule 3 now."""
    config = _locked_then_excluded(tmp_path, folder, mirrored=mirrored)
    step = loop.next_step(config, count_queue=False)
    assert step.rule == 3 and "work" in step.step, step
    assert not any("could not be listed" in w for w in step.waits), step.waits
    assert "heartbeat.work" not in step.checks
    run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_source("work").enumeration_complete  # type: ignore[union-attr]
    assert not any("could not be listed" in ln for ln in _lines(config))


def _locked_beside_a_held_deletion(tmp_path: Path, *, mirrored: bool) -> Config:
    """``Zz Locked`` could not be listed (from the first sync, or after one that mirrored its file when
    ``mirrored``), and Other.txt, mirrored, was deleted since: its deletion is held."""
    root = _mixed_root(0)
    _write(root / "Other.txt", "Other notes.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    if mirrored:
        run_cycle(config, mode=None)
    (root / "Zz Locked").chmod(0)
    try:
        run_cycle(config, mode=None)
        (root / "Other.txt").unlink()
        run_cycle(config, mode=None)
    finally:
        (root / "Zz Locked").chmod(0o755)
    return config


def test_a_folder_holding_no_mirrored_file_gets_the_plain_exclude_beside_a_held_deletion(
    tmp_path: Path,
) -> None:
    """B13 round 12 N54: a locked folder that holds no mirrored file, beside a deletion held elsewhere: the
    alarm offered "or exclude it", while the wait called the access fix "the safe fix" and warned that the
    exclude retires the pages under it, though none are. The wait now decides by the folders, as the alarm
    and the empty-folder branch do (B13 round 11 M57): the plain exclude, and the held file counted in a
    clause of its own."""
    config = _locked_beside_a_held_deletion(tmp_path, mirrored=False)
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait == (
        "WAITING ON YOU: 1 folder in work could not be listed (refused with EACCES; another sync "
        "does not clear it): "
        + _named(config, "work", "the folder that could not be listed")
        + f"; {_MODE_FIX_ONE}, or add it "
        f"to that source's exclude in {loop._shown(config.config_path)}; the last walk of work did not "
        "list 1 file the mirror still has, and its deletion stays held until a sync lists work in full"
    )
    (alarm,) = [ln for ln in _kept_alarms(config) if "could not be read" in ln]
    assert "or exclude it" in alarm, alarm


def test_a_folder_holding_mirrored_files_keeps_the_safe_words_beside_a_held_deletion(tmp_path: Path) -> None:
    """B13 round 12 N54: the same with a mirrored file under the locked folder keeps the safe words and one
    count, for the file under it and the deletion held elsewhere."""
    config = _locked_beside_a_held_deletion(tmp_path, mirrored=True)
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert f"{_MODE_FIX_ONE} (the safe fix); the last walk of work did not list 2 files" in wait, wait
    assert "deletion stays held" not in wait, wait


def test_two_sources_with_one_fix_share_a_line_only_with_one_cause(tmp_path: Path) -> None:
    """B13 round 12 N12, N38: sources were grouped by their fix alone; the cause now differs by whether
    sources.toml sets a sentinel, so a source with one and a source without never share one bracket. Since
    B13 round 13 O49 the clause needs the walk to have missed it: alpha's KEEP.txt is missing."""
    tables, locked = [], []
    for sid, extra in (("alpha", 'sentinel = "KEEP.txt"\n'), ("beta", ""), ("gamma", "")):
        root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / sid.title()
        _write(root / NOTE_NAME, "The purchase order is approved.\n")
        _write(root / "Locked" / "memo.txt", "Memo for Project Alpha.\n")
        locked.append(root / "Locked")
        tables.append(local_source_table(sid, root) + extra)
    config = _setup(tmp_path, *tables)
    for path in locked:
        path.chmod(0)
    try:
        run_cycle(config, mode=None)
    finally:
        for path in locked:
            path.chmod(0o755)
    waits = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert len(waits) == 2, waits
    assert waits[0].startswith(
        "WAITING ON YOU: 1 folder in alpha could not be listed (refused with EACCES, or a missing "
        "sentinel; another sync does not clear it): "
    ), waits
    assert waits[1].startswith(
        "WAITING ON YOU: one or more folders in each of beta and gamma could not be listed (refused with "
        "EACCES; another sync does not clear it): "
    ), waits


def test_a_folder_a_sync_cannot_list_for_another_reason_points_at_sync_v(tmp_path: Path) -> None:
    """A sentinel beside a folder the walk could not read keeps the folder wait (B13 round 11 M59: only a walk
    incomplete for its sentinel alone gets the sentinel wait), and the wait says what names the cause."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root) + 'sentinel = "KEEP.txt"\n')
    _write(root / "Zz Locked" / "memo.txt", "Memo for Project Alpha.\n")
    (root / "Zz Locked").chmod(0)
    try:
        run_cycle(config, mode=None)
    finally:
        (root / "Zz Locked").chmod(0o755)
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    # B13 round 12 N12, N38: the cause by the kind the walk stored, and the sentinel while one is set, since a
    # walk that missed it beside a folder lands here (KEEP.txt is missing too)
    assert wait.startswith(
        "WAITING ON YOU: 1 folder in work could not be listed (refused with EACCES, or a missing "
        "sentinel; another sync does not clear it): "
    ), wait
    # B13 round 10 L67: the alarm names what could not be listed, so the wait says that, never "names it";
    # round 14 Q41: it names the one folder the walk stored, so the wait says so, with no five clause
    assert "names it" not in wait and "names the folder that could not be listed (a plain" in wait, wait


def test_two_sources_that_cannot_be_listed_get_a_plural_wait(tmp_path: Path) -> None:
    """B13 round 7 H50: two sources whose folder could not be listed shared one wait that read as one alarm
    line ("the alarm line a sync prints for alpha, beta, also kept in ..."), one folder ("a folder in alpha,
    beta") and one source ("that source's exclude"). Each source has its own alarm, so the line is plural
    throughout and its ids are joined with "and"."""
    tables, locked = [], []
    for sid in ("alpha", "beta"):
        root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / sid.title()
        _write(root / NOTE_NAME, "The purchase order is approved.\n")
        _write(root / "Locked" / "memo.txt", "Memo for Project Alpha.\n")
        locked.append(root / "Locked")
        tables.append(local_source_table(sid, root))
    config = _setup(tmp_path, *tables)
    for path in locked:
        path.chmod(0)
    try:
        run_cycle(config, mode=None)
    finally:
        for path in locked:
            path.chmod(0o755)
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    state = loop._shown(config.docs_repo / "_sync" / "STATE.md")
    assert wait == (
        # B13 round 12 N12, N38: no sentinel set and EACCES stored: no "a missing folder or sentinel"
        "WAITING ON YOU: one or more folders in each of alpha and beta could not be listed (refused with "
        f"EACCES; another sync does not clear it): {state} keeps the alarm lines for "
        f"alpha and beta, which name the folders that could not be listed (a plain `{BIN} sync` prints them "
        "too); "
        f"{_MODE_FIX}, or add each to its source's exclude in {loop._shown(config.config_path)}"
    )
    alarms = [
        ln for ln in (config.docs_repo / "_sync" / "STATE.md").read_text().splitlines() if "'Locked'" in ln
    ]
    assert len([ln for ln in alarms if ln.startswith("alarm: ")]) == 2, "one alarm line per source"


def test_a_folder_a_sync_cannot_list_after_it_mirrored_files_warns_what_an_exclude_retires(
    tmp_path: Path, folder: Path
) -> None:
    """b13 R102: once a folder holding mirrored files cannot be listed, the wait counts them and says that
    adding the folder to the exclude retires their pages at once, as the gone line does; it no longer offers
    the exclude beside the access grant as an equal choice."""
    for n in range(30):
        _write(folder / "Locked" / f"memo {n:02d}.txt", f"Memo {n} for Project Alpha.\n")
    config = _synced(tmp_path, folder)
    (folder / "Locked").chmod(0)
    try:
        run_cycle(config, mode=None)
        waits = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    finally:
        (folder / "Locked").chmod(0o755)
    assert waits == [
        "WAITING ON YOU: 1 folder in work could not be listed (refused with EACCES; another sync "
        "does not clear it): " + _named(config, "work", "the folder that could not be listed") + "; "
        f"{_MODE_FIX_ONE} (the safe fix); the last walk of work did not list 30 files the mirror still "
        "has, and adding such a folder to that source's exclude retires the pages under it at once, with no "
        "deletion check and no purge queued"
    ]
    assert loop.next_step(config, count_queue=False).checks == ("heartbeat.work",)


def _two_locked(tmp_path: Path, extra: str = "", *, keep: bool = False) -> tuple[Config, Path]:
    """``Locked A`` and ``Locked B`` (nothing mirrored under either) could not be listed at the one sync of
    ``work``; ``extra`` is appended to its [[source]], and ``keep`` writes a KEEP.txt sentinel file."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    if keep:
        _write(root / "KEEP.txt", "keep\n")
    for name in ("Locked A", "Locked B"):
        _write(root / name / "memo.txt", "Memo for Project Alpha.\n")
        (root / name).chmod(0)
    config = _setup(tmp_path, local_source_table("work", root) + extra)
    try:
        run_cycle(config, mode=None)
    finally:
        for name in ("Locked A", "Locked B"):
            (root / name).chmod(0o755)
    return config, root


def test_the_could_not_list_wait_counts_the_folders_the_walk_stored(tmp_path: Path) -> None:
    """B13 round 13 O16, O35: the walk's WARNING said "2 folder(s) could not be listed" and the alarm "2 could
    not be read", while the wait said "one or more folders in work", though the walk stored every name. The
    wait counts them now, singular for one ("add it", "check its owner"), "still" once one is excluded, so a
    count below the alarm's reads true; "one or more" stays for state that stored none."""
    config, _root = _two_locked(tmp_path)
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait == (
        "WAITING ON YOU: 2 folders in work could not be listed (refused with EACCES; another sync does not "
        "clear it): "
        + _named(config, "work", "the folders that could not be listed")
        + f"; {_MODE_FIX}, or add each one to that "
        f"source's exclude in {loop._shown(config.config_path)}"
    )
    path = config.config_path
    path.write_text(path.read_text(encoding="utf-8") + 'exclude = ["/Locked A/"]\n', encoding="utf-8")
    config = load_config(path)
    (wait,) = [w for w in loop.next_step(config, count_queue=False).waits if "could not be listed" in w]
    assert wait == (
        "1 folder in work could not be listed and is still not excluded (refused with EACCES; another sync "
        "does not clear it): "
        + _named(config, "work", "the folders that could not be listed")
        + f"; {_MODE_FIX_ONE}, or add it "
        f"to that source's exclude in {loop._shown(config.config_path)}"
    )
    assert "folder(s)" not in wait and "each one" not in wait, wait
    with Manifest(config.state_paths.db) as manifest:
        for meta in (cycle_module._UNLISTED_DIRS_META, cycle_module._UNLISTED_KINDS_META):
            manifest.set_meta(meta + "work", "")
    (wait,) = [w for w in loop.next_step(config, count_queue=False).waits if "could not be listed" in w]
    assert wait.startswith("one or more folders in work could not be listed (no access, "), wait
    # no sentinel set: nothing stored keeps the folders' fix alone (B13 round 13 O53)
    assert "sentinel set for" not in wait and wait.endswith(f"exclude in {loop._shown(path)}"), wait


def test_a_could_not_list_wait_names_a_sentinel_only_when_the_walk_missed_it(tmp_path: Path) -> None:
    """B13 round 13 O49: with a sentinel set, the cause said "or a missing sentinel" whether or not the walk
    found it, though the walk stores the one it missed. A sentinel found adds nothing; the same walk with
    KEEP.txt missing keeps the clause
    (test_a_folder_a_sync_cannot_list_for_another_reason_points_at_sync_v)."""
    config, _root = _two_locked(tmp_path, 'sentinel = "KEEP.txt"\n', keep=True)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_meta(cycle_module._SENTINEL_MISSING_META + "work") in (None, "")
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait.startswith(
        "WAITING ON YOU: 2 folders in work could not be listed (refused with EACCES; another sync does not "
        "clear it): "
    ), wait
    assert "sentinel" not in wait, wait


def test_a_walk_that_stored_no_cause_offers_the_sentinel_fix_beside_the_folders(tmp_path: Path) -> None:
    """B13 round 13 O53: a sentinel missed by a v20 walk, which stores no miss, gave the folder wait with only
    a grant or an exclude as its fix until the next sync. Which cause is blamed stays as it was, since no
    absent meta tells "found" from "never stored" (N51); the wait offers the sentinel's fix beside the
    folders' whenever sources.toml sets one, and only then."""
    config, _root = _sentinel_missed(tmp_path)
    with Manifest(config.state_paths.db) as manifest:
        manifest.set_meta(cycle_module._SENTINEL_MISSING_META + "work", "")  # as a v20 walk leaves it
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    shown = loop._shown(config.config_path)
    assert wait == (
        "WAITING ON YOU: one or more folders in work could not be listed (no access, or a missing folder or "
        "sentinel; another sync does not clear it): " + _named(config, "work", loop._WHAT_FAILED) + "; grant "
        f"Files and Folders access, or add each one to that source's exclude in {shown}; if the sentinel set "
        "for work is what is missing, restore it in the folder of work, or change or remove sentinel in "
        f'[[source]] id = "work" in {shown}'
    )
    run_cycle(config, mode=None)
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait.startswith("WAITING ON YOU: the sentinel set for work was missing"), wait


_MODE_FIX = (
    "check the owner and mode of each one with `ls -ld`, since a folder's own permissions keep this account "
    "out and no Files and Folders grant overrides them"
)
_MODE_FIX_ONE = (
    "check its owner and mode with `ls -ld`, since its own permissions keep this account out and no Files "
    "and Folders grant overrides them"
)


def test_a_could_not_list_wait_words_its_fix_by_how_the_folder_refused(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 11 M42: a folder unreadable by its own mode (EACCES) was told to grant Files and Folders
    access, which no grant overrides; TCC refuses with EPERM. The walk stores each folder's kind, and the
    wait gives EACCES the owner-and-mode check, EPERM the grant, and both of them each fix; state from before
    the kinds were stored keeps the generic words."""
    _write(folder / "Locked" / "memo.txt", "Memo for Project Alpha.\n")
    _write(folder / "Private" / "memo.txt", "Memo for Project Alpha.\n")
    config = _setup(tmp_path, local_source_table("work", folder))
    tail = f", or add each one to that source's exclude in {loop._shown(config.config_path)}"
    real = arm_local._list_dir
    codes: dict[str, int] = {}

    def refuse(path: Path, *, dir_dataless: bool) -> list[os.DirEntry[str]]:
        if (code := codes.get(path.name)) is not None:
            raise PermissionError(code, os.strerror(code), str(path))
        return real(path, dir_dataless=dir_dataless)

    monkeypatch.setattr(arm_local, "_list_dir", refuse)
    # neither folder is ever listed, so the mirror holds nothing under them: the plain wait each time
    # B13 round 12 N12, N38: the cause in the bracket follows the same kinds, never "a missing folder or
    # sentinel" beside a fix that rules both out
    for refused, cause, fix in (
        ({"Locked": errno.EACCES, "Private": errno.EACCES}, "refused with EACCES", _MODE_FIX),
        (
            {"Locked": errno.EPERM, "Private": errno.EPERM},
            "refused with EPERM",
            "grant Files and Folders access",
        ),
        # a provider error is the sync app's (B13 round 11 review: the grant cannot clear it either)
        (
            {"Locked": errno.EDEADLK, "Private": errno.EDEADLK},
            "a sync-app error or a folder that vanished",
            "check that each one opens in Finder and that its sync app is running",
        ),
        (
            {"Locked": errno.EACCES, "Private": errno.EPERM},
            "refused with EPERM or EACCES",
            "grant Files and Folders access for those refused with EPERM, and check the owner and mode "
            "(`ls -ld`) of those refused with EACCES",
        ),
        (
            {"Locked": errno.EACCES, "Private": errno.EDEADLK},
            "refused with EACCES, or a sync-app error or a folder that vanished",
            "check the owner and mode (`ls -ld`) of those refused with EACCES, and check that the others "
            "open in Finder and that their sync app is running",
        ),
    ):
        codes.clear()
        codes.update(refused)
        run_cycle(config, mode=None)
        (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
        assert wait.endswith(f"; {fix}{tail}"), (refused, wait)
        assert f"could not be listed ({cause}; another sync does not clear it): " in wait, (refused, wait)
    with Manifest(config.state_paths.db) as manifest:  # a walk from before B13 round 11 M42
        manifest.set_meta(cycle_module._UNLISTED_KINDS_META + "work", "")
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait.endswith(f"; grant Files and Folders access{tail}"), wait
    assert "(no access, or a missing folder or sentinel; another sync does not clear it)" in wait, wait


def test_a_source_root_a_sync_cannot_list_never_offers_an_exclude(tmp_path: Path, folder: Path) -> None:
    """b13 R102/R103 review: a root that cannot be listed, is missing or is empty cannot be excluded, so its
    wait offers no exclude, also when mirrored files went unlisted; it says what to do for the root itself."""
    config = _synced(tmp_path, folder)
    root_wait = (
        "WAITING ON YOU: the folder of work itself could not be listed or is empty (an unmounted volume, a "
        "sync client that has not filled it yet, or no access; another sync does not clear it): mount it or "
        "let the sync client fill it, or grant Files and Folders access; to stop syncing it on purpose, set "
        f'state = "paused" in [[source]] id = "work" in {config.config_path}'
    )
    folder.chmod(0)
    try:
        run_cycle(config, mode=None)
        waits = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    finally:
        folder.chmod(0o755)
    # B13 round 11 M42: a mode-000 root refuses with EACCES: no unmounted volume, and no grant overrides it
    assert waits == [
        "WAITING ON YOU: the folder of work itself could not be listed: its own permissions do not let this "
        "account read it (EACCES; no Files and Folders grant overrides them, and another sync does not clear "
        "it): check its owner and mode with `ls -ld`; to stop syncing it on purpose, set "
        f'state = "paused" in [[source]] id = "work" in {config.config_path}'
    ]
    assert loop.next_step(config, count_queue=False).checks == ("heartbeat.work",)
    # B13 round 14 Q6, Q11, Q34: a root renamed away is a folder that does not exist, not one to mount, fill
    # or grant access to: put it back or fix the path
    folder.rename(folder.with_name("Work renamed"))
    run_cycle(config, mode=None)
    assert [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")] == [
        "WAITING ON YOU: the folder of work does not exist (renamed, moved or deleted; nothing is deleted, "
        "and another sync does not clear it): put it back under that name, or fix path in [[source]] id = "
        f'"work" in {config.config_path}; to stop syncing it on purpose, set state = "paused" in [[source]] '
        f'id = "work" in {config.config_path}'
    ]
    assert loop.next_step(config, count_queue=False).checks == ("heartbeat.work",)
    folder.with_name("Work renamed").rename(folder)
    # a root that is there but empty (an unmounted volume's mount point) keeps the words for that
    aside = tmp_path / "aside"
    aside.mkdir()
    for child in list(folder.iterdir()):
        child.rename(aside / child.name)
    run_cycle(config, mode=None)
    assert [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")] == [root_wait]
    for child in list(aside.iterdir()):
        child.rename(folder / child.name)
    run_cycle(config, mode=None)
    assert not any(ln.startswith("WAITING ON YOU") for ln in _lines(config))


_S_BESIDE_A_COUNT = re.compile(r"\b\d+ [^;:,()]*?\(s\)")
"""A noun with "(s)" after a number that counts it (B13 round 14 Q24, Q38, Q42, Q57, Q81)."""


def test_the_alarm_names_words_follow_the_walks_stored_count() -> None:
    """B13 round 14 Q23, Q41: one empty folder's wait said the alarm "names the folder, up to five, and past
    five how to list the rest", and five's too, though the alarm lists one to five in full. The clause
    follows how many folders the walk stored, which the alarm counts, never chosen by the wait's own count.
    Once five of six are excluded since, the alarm names five folders now excluded and hides the sixth behind
    "+1 more": the wait says the alarm predates the exclude and that a sync prints it again, and counts its
    folder as still not excluded (B13 round 15 S32, S66). No "(s)" beside a count in the alarm or the wait
    (Q24, Q38, Q42)."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(Path.home() / "agent-context", local_source_table("work", root))

    def clear_wait() -> str:
        [wait] = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU") and "exclude-empty" in ln]
        return wait

    for n, names in (
        (1, "the folder (a plain"),
        (5, "the folders (a plain"),
        (6, f"the folders, {loop._UP_TO_FIVE}"),
    ):
        for i in range(n):
            (root / f"Empty {i}").mkdir(exist_ok=True)
        run_cycle(config, mode=None)
        assert f"which names {names}" in clear_wait(), (n, clear_wait())
        # B13 round 14 Q43: "(it adds it to ...)" named the command and the folder with one word
        assert ("(it adds the folder to " if n == 1 else "(it adds them to ") in clear_wait()
        assert "it adds it" not in clear_wait()
        [alarm] = _kept_alarms(config)
        assert alarm.startswith(f"alarm: ``{n} unknown {'dir' if n == 1 else 'dirs'} — {n} empty cloud "), (
            alarm
        )
        assert not _S_BESIDE_A_COUNT.search(alarm) and not _S_BESIDE_A_COUNT.search(clear_wait()), alarm
    src = config.sources[0]
    set_source_exclude(
        config.config_path, "work", exclude_globs(src, [f"Empty {i}" for i in range(5)]), expected=src.exclude
    )
    config = load_config(config.config_path)
    # B13 round 15 S32, S66: the alarm is from before that exclude, so it names five folders now excluded and
    # hides the one left behind its "+1 more"; the wait says so, and its one folder is "still not excluded"
    assert clear_wait().startswith(
        "WAITING ON YOU: 1 empty cloud folder, still not excluded, keeps the listing of work incomplete"
    )
    assert (
        "keeps the alarm line for work from its last sync, before the exclude, so it may name folders now "
        f"excluded; a plain `{BIN} sync` prints it again with the 1 folder left"
    ) in clear_wait(), clear_wait()
    assert loop._UP_TO_FIVE not in clear_wait() and "prints it too" not in clear_wait()
    [in_state] = [
        ln
        for ln in loop.next_lines(config, in_state=True)
        if ln.startswith("WAITING ON YOU") and "exclude-" in ln
    ]
    assert (
        "the alarm line under ## work below is from that source's last sync, before the exclude" in in_state
    )
    assert "STATE.md" not in in_state, in_state
    run_cycle(config, mode=None)  # the walk stores the one left: the words are the plain ones again
    assert clear_wait().startswith(
        "WAITING ON YOU: 1 empty cloud folder keeps the listing of work incomplete"
    )
    assert "which names the folder (a plain" in clear_wait() and "still not excluded" not in clear_wait()


def test_a_gone_line_names_the_folders_the_alarm_lists_after_an_exclude_since(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 14 Q58: with one clear and one gone empty folder, the gone line said the alarm "names the
    folders"; after exclude-empty took the clear one and before the next sync, "names the folder", while
    STATE.md's alarm still listed both. The words follow the walk's stored count; the next sync stores one.
    Round 15 S32, S66: before that sync the line says the alarm predates the exclude, and its one folder is
    still not excluded. Q81: its file count reads "held 1 file", "its deletion", "if the file was removed",
    "its page"."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    _write(root / "Gone" / "plan.txt", "The plan.\n")
    config = _setup(Path.home() / "agent-context", local_source_table("work", root))
    run_cycle(config, mode=None)
    (root / "Gone" / "plan.txt").unlink()
    (root / "Empty").mkdir()
    run_cycle(config, mode=None)

    def gone_line() -> str:
        [line] = [ln for ln in _lines(config) if "held 1 file the mirror still has" in ln]
        return line

    assert "so its deletion is held" in gone_line() and "if the file was removed on purpose" in gone_line()
    assert (
        "later syncs take its page out" in gone_line() and "which names the folders (a plain" in gone_line()
    )
    capsys.readouterr()
    assert cli.main(["exclude-empty", "work", "--config", str(config.config_path)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "(1 empty cloud folder added)" in out, out
    assert "; 1 empty cloud folder in work was left as it is: it held 1 file the mirror still has (" in out, (
        out
    )
    assert not _S_BESIDE_A_COUNT.search(out), out
    # B13 round 15 S32: the alarm the command points at is from before its exclude
    since = (
        "keeps the alarm line for work from its last sync, before the exclude, so it may name folders now "
    )
    assert since in out and "which names" not in out, out
    config = load_config(config.config_path)
    # B13 round 15 S66: one folder beside an alarm of two is the one still not excluded; S32: that alarm is
    # from before the exclude
    assert gone_line().startswith(
        "WAITING ON YOU: 1 empty cloud folder in work, still not excluded, held 1 file"
    )
    assert since in gone_line() and "with the 1 folder left" in gone_line(), gone_line()
    assert "which names" not in gone_line() and "prints it too" not in gone_line()
    assert any("'Empty', 'Gone'" in alarm for alarm in _kept_alarms(config)), _kept_alarms(config)
    run_cycle(config, mode=None)
    assert "which names the folder (a plain" in gone_line() and "still not excluded" not in gone_line()
    assert not any(_S_BESIDE_A_COUNT.search(ln) for ln in [*_lines(config), *_kept_alarms(config)])


_KEPT = "; nothing is deleted, and another sync does not clear it): "
_FIX_GAMMA = 'or fix path in [[source]] id = "gamma"'


def _signed_out(app: str) -> str:
    return (
        f"(renamed, moved or deleted in {app}, or {app} is not signed in on this Mac{_KEPT}put it back under "
        f"that name, sign in to {app} or let it finish setting up, {_FIX_GAMMA}"
    )


def _app_gone(app: str) -> str:
    """B13 round 16 T19: the app's own folder is gone, so the sign-in comes first and no put-back."""
    return (
        f"({app} is not signed in on this Mac, since its own folder is gone too, or it was renamed, moved or "
        f"deleted{_KEPT}sign in to {app} or let it finish setting up, {_FIX_GAMMA}"
    )


_LIBRARY = (
    f"(renamed, moved or deleted, or its SharePoint library is not synced on this Mac{_KEPT}sync the "
    f"SharePoint library to this Mac with Sync on its SharePoint page, put the folder back under that name, "
    f"{_FIX_GAMMA}"
)


@pytest.mark.parametrize(
    ("provider", "beside", "state", "words", "unstored"),
    [
        ("Dropbox-Contoso", None, "signed-out", _app_gone("Dropbox"), _app_gone("Dropbox")),
        ("OneDrive-SharedLibraries-Contoso", "OneDrive-Contoso", "library", _LIBRARY, _LIBRARY),
        # B13 round 15 S41: with no OneDrive-Contoso beside it OneDrive is signed out, as doctor's [FAIL] says
        (
            "OneDrive-SharedLibraries-Contoso",
            None,
            "signed-out",
            _app_gone("OneDrive"),
            _app_gone("OneDrive"),
        ),
        # B13 round 15 S3: a folder renamed in a signed-in OneDrive, and another account's folder
        (
            "OneDrive-Contoso",
            "OneDrive-Contoso",
            "signed-in",
            f"(renamed, moved or deleted in OneDrive, or not synced on this Mac{_KEPT}put it back under that "
            f"name, sync that folder in OneDrive, {_FIX_GAMMA}",
            _signed_out("OneDrive"),
        ),
        (
            "OneDrive-Fabrikam",
            "OneDrive-Contoso",
            "other-account",
            "(renamed, moved or deleted, or the OneDrive account it belongs to is not signed in on this Mac, "
            f"while another OneDrive folder is there{_KEPT}sign in to OneDrive with the account it belongs "
            f"to, put it back under that name, {_FIX_GAMMA}",
            _app_gone("OneDrive"),  # with no state stored, the gone app folder is all one lstat says
        ),
    ],
    ids=["dropbox", "library", "library-signed-out", "renamed", "other-account"],
)
def test_a_cloud_source_root_that_is_gone_names_its_app_not_a_grant(
    tmp_path: Path, provider: str, beside: str | None, state: str, words: str, unstored: str
) -> None:
    """B13 round 14 Q6, Q11, Q34: a source whose app folder is gone (Dropbox signed out) or whose SharePoint
    library is not synced read "could not be listed or is empty ...: mount it or let the sync client fill
    it, or grant Files and Folders access", while step 1 and doctor named the sign-in. The walk stores the
    root as missing and the wait names the app's fixes, reading nothing at status. Round 15 S3: the walk also
    stores what the provider folder said of the sign-in (doctor's provider_state), so a folder renamed in a
    signed-in OneDrive, or another account's, is not said to be signed out; S41: a library folder is a
    library not synced only beside its organization's OneDrive folder (the fixture pinned the library words
    for a signed-out OneDrive). A walk from before S3 stored no state: the words follow the path and that one
    lstat."""
    from agentsync.ops import doctor  # noqa: PLC0415

    cloud = Path(os.environ["HOME"]) / "Library" / "CloudStorage"
    root = cloud / provider / "Shared Gamma"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    if beside is not None:
        _write(cloud / beside / "General" / "a.txt", "The plan.\n")
    config = _setup(tmp_path, local_source_table("gamma", root))
    assert run_cycle(config, mode=None).exit_code == 0
    shutil.rmtree(root)
    if provider != beside:
        (cloud / provider).rmdir()
    assert doctor.provider_state(cloud / provider) == state  # the state doctor's [FAIL] fix follows
    run_cycle(config, mode=None)
    key = cycle_module._ROOT_MISSING_STATE_META + "gamma"
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_meta(cycle_module._UNLISTED_KINDS_META + "gamma") == '{".": "missing"}'
        assert manifest.get_meta(key) == state
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait.startswith(f"WAITING ON YOU: the folder of gamma does not exist {words} in "), wait
    assert "Files and Folders" not in wait and "unmounted" not in wait and "Shared Gamma" not in wait
    assert "Fabrikam" not in wait  # no path, the provider's name neither: the sync's alarm names it
    with Manifest(config.state_paths.db) as manifest:
        manifest.set_meta(key, "")
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert wait.startswith(f"WAITING ON YOU: the folder of gamma does not exist {unstored} in "), wait
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    run_cycle(config, mode=None)
    with Manifest(config.state_paths.db) as manifest:
        assert manifest.get_meta(key) == ""  # cleared once the root is back


def test_a_signed_out_app_whose_folder_is_there_keeps_the_put_back(tmp_path: Path) -> None:
    """B13 round 16 T19, the other side: an app folder that is there but empty (signed out or still setting
    up) reads as signed out too, and there the folder may also have been renamed in the app, so the
    sign-in comes first and the put-back stays."""
    cloud = Path(os.environ["HOME"]) / "Library" / "CloudStorage"
    root = cloud / "Dropbox-Contoso" / "Shared Gamma"
    root.parent.mkdir(parents=True)
    config = _setup(tmp_path, local_source_table("gamma", root))
    wait = loop._missing_root_wait(config, "gamma", "pause", state="signed-out")
    assert wait.startswith(
        "the folder of gamma does not exist (Dropbox is not signed in on this Mac or is still setting up, or "
        f"it was renamed, moved or deleted in Dropbox{_KEPT}sign in to Dropbox or let it finish setting up, "
        f"put it back under that name, {_FIX_GAMMA}"
    ), wait
    assert "Shared Gamma" not in wait and "Contoso" not in wait
    assert loop._missing_root_wait(config, "gamma", "pause").startswith(
        f"the folder of gamma does not exist {_signed_out('Dropbox')}"
    ), "no state stored and the app folder there: the words of a walk from before round 15 S3"


def test_an_inbox_folder_that_does_not_exist_is_a_wait_not_a_later_sync_note(
    tmp_path: Path, folder: Path
) -> None:
    """B13 round 14 Q34 (review): the inbox walk stores a missing root too, but the inbox branch came first
    and noted "a later sync lists a file that was still being written", which no sync does for a folder that
    is gone. It gets the missing-root wait."""
    config, _ = ensure_inbox(_synced(tmp_path, folder).config_path)
    run_cycle(config, mode=None)
    [inbox] = [s for s in config.sources if s.id == "inbox"]
    assert inbox.path is not None
    box = Path(inbox.path).expanduser()
    shutil.rmtree(box)
    run_cycle(config, mode=None)
    lines = _lines(config)
    assert any(ln.startswith("WAITING ON YOU: the folder of inbox does not exist (") for ln in lines), lines
    assert not any("was not fully listed" in ln for ln in lines), lines


@pytest.mark.parametrize(("gone", "empty"), [(7, 0), (1, 6)])
def test_exclude_empty_says_the_alarm_names_five_only_past_five(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], gone: int, empty: int
) -> None:
    """B13 round 14 Q41's rule (review): exclude-empty's line about the folders it left said the alarm "names
    them" with seven stored, where the alarm names five and how to list the rest. Round 15 S42: one folder
    left beside six it excluded read "names it, up to five", and the alarm's five did not hold it; past five
    the line takes the loop's words, "the folders", and once it excluded some, says the alarm predates that
    (S32)."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    for i in range(empty):
        (root / f"Empty {i}").mkdir(parents=True)
    for i in range(gone):
        _write(root / f"Gone {i}" / "plan.txt", "The plan.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    run_cycle(config, mode=None)
    for i in range(gone):
        (root / f"Gone {i}" / "plan.txt").unlink()
    run_cycle(config, mode=None)
    capsys.readouterr()
    assert cli.main(["exclude-empty", "work", "--config", str(config.config_path)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    left = (
        "7 empty cloud folders in work were left as they are: they held 7 files the mirror still has ("
        if gone == 7
        else ("1 empty cloud folder in work was left as it is: it held 1 file the mirror still has (")
    )
    assert left in out, out
    assert "which names it" not in out and "which names them" not in out, out  # B13 round 17 U49
    if empty:  # it excluded the six: the alarm is from before that (B13 round 15 S32)
        assert "before the exclude, so it may name folders now excluded" in out and "which names" not in out
    else:
        assert f"which names the folders, {loop._UP_TO_FIVE}" in out, out


def test_a_gone_root_under_volumes_is_a_volume_to_mount(tmp_path: Path) -> None:
    """B13 round 14 Q34: under /Volumes a gone root is most likely a volume not mounted (by its path only)."""
    config = _setup(tmp_path, local_source_table("work", tmp_path / "w"))
    config = dataclasses.replace(
        config, sources=(dataclasses.replace(config.sources[0], path=Path("/Volumes/Contoso Disk/Work")),)
    )
    wait = loop._missing_root_wait(config, "work", "PAUSE")
    assert wait == (
        "the folder of work does not exist (its volume is not mounted, or it was renamed, moved or "
        "deleted; nothing is deleted, and another sync does not clear it): mount the volume, or fix path in "
        f'[[source]] id = "work" in {config.config_path}; to stop syncing it on purpose, PAUSE'
    )


def test_a_listing_macos_holds_is_a_click_allow_wait_for_every_source_under_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Field N8 review: a walk that times out on a privacy prompt says click Allow, never "exclude it" (once
    the prompt is answered, a narrowed scope would retire the folder's pages past the deletion breaker). A
    second source under the same cloud folder is not read that pass: it would wait on the same prompt."""
    cloud = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso"
    first, second = cloud / "Alpha", cloud / "Beta"
    for root in (first, second):
        _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("alpha", first) + local_source_table("beta", second))
    real = arm_local._list_dir
    release = threading.Event()
    listed: list[Path] = []

    def held(path: Path, *, dir_dataless: bool) -> list[os.DirEntry[str]]:
        listed.append(path)
        if path == first:
            release.wait(5.0)
        return real(path, dir_dataless=dir_dataless)

    monkeypatch.setattr(arm_local, "_list_dir", held)
    monkeypatch.setattr(arm_local, "LISTING_TIMEOUT_S", 0.2, raising=False)
    try:
        run_cycle(config, mode=None)
    finally:
        release.set()
    assert not any(p == second or second in p.parents for p in listed), listed
    lines = _lines(config)
    assert (
        "WAITING ON YOU: macOS held the listing of alpha, beta for a privacy prompt: click Allow on the "
        f"macOS prompt (it can sit behind other windows), then run `{BIN} sync`"
    ) in lines, lines
    assert not any("exclude it" in line for line in lines), lines
    # §16.39 N16: the wait explains the heartbeat warn of every source it names
    assert loop.next_step(config, count_queue=False).checks == ("heartbeat.alpha", "heartbeat.beta")
    monkeypatch.setattr(arm_local, "_list_dir", real)
    run_cycle(config, mode=None)
    assert not any("privacy prompt" in line for line in _lines(config))


def test_a_graph_source_the_network_refuses_is_an_it_wait(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    text = config.config_path.read_text(encoding="utf-8")
    text += '\n[graph]\nclient_id = "00000000-0000-0000-0000-000000000001"\n'
    text += '\n[[source]]\nid = "drive"\nkind = "graph_drive"\ndrive_id = "me"\n'
    config.config_path.write_text(text, encoding="utf-8")
    config = load_config(config.config_path)
    with Manifest(config.state_paths.db) as manifest:
        manifest.sync_sources(config.sources)
        manifest.set_auth_state("ok", ["drive"])
        run_id = manifest.begin_run(CycleMode.POLL, host="test", pid=1)
        manifest.record_source_pass(
            run_id, "drive", pass_kind=None, enumeration_complete=False, cursor_reset=False, counts={},
            skipped_reason=f"{NETWORK_POLICY_FAILED}network-policy (TLS inspection)",
        )  # fmt: skip
    assert _lines(config) == [
        f"NEXT: draft the baseline questions: follow step 1 (Draft) of {BASELINE}, then run `{BIN} sync`",
        "WAITING ON YOU: the network refuses Microsoft Graph for drive (proxy, TLS inspection or PAC): IT "
        f"must allow it; `{BIN} it-request --out ~/agent-context/it-request-draft.md` drafts the request",
    ]


# ---- rules 4-6: the baseline before the first curated page ------------------------------------------------


def test_rule_4_draft_the_baseline_questions(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    assert _lines(config) == [
        f"NEXT: draft the baseline questions: follow step 1 (Draft) of {BASELINE}, then run `{BIN} sync`"
    ]


def test_rule_5_the_operator_confirms_a_draft(tmp_path: Path, folder: Path) -> None:
    """One synced repo for the three states: ``_eval`` rewrites both files and ``next_step`` only reads.
    The wait says where the two files are (v9 rehearsal, 2026-10-07: it named ``_eval/questions.md`` and
    left whoever confirms them to work out the folder): the docs repo's ``_eval`` folder. Setup puts the
    docs repo under the home folder, and there it is written with ``~``, as every command in these lines
    is, so the line holds no user name."""
    config = _synced(tmp_path, folder)
    assert config.docs_repo == Path.home() / "agent-context" / "docs"
    for questions, answers in (("draft", "draft"), ("confirmed", "draft"), ("", "")):
        _eval(config, questions, answers)
        assert _lines(config) == [
            "NEXT: stop: the operator confirms the baseline questions (see the WAITING ON YOU line); "
            "session done",
            DRAFT_WAIT.format("~/agent-context/docs/_eval"),
        ], (questions, answers)


def test_a_small_draft_is_not_asked_to_keep_ten(tmp_path: Path, folder: Path) -> None:
    """B13 round 5 F1, F47: the skill drafts fewer than 15 for a small mirror and the operator then keeps all
    of them, so a 7-question draft never reads "keep about 10" alone; the line reads no count, since the file
    holds what is left after the operator's cuts, not what was drafted."""
    config = _synced(tmp_path, folder)
    root = config.docs_repo / "_eval"
    _write(root / "questions.md", "status: draft\n\n" + "".join(f"{n}. Question {n}?\n" for n in range(1, 8)))
    _write(root / "answers.md", "status: draft\n\n1. Finance.\n")
    [wait] = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU: the baseline questions")]
    assert "keep about 10" not in wait
    assert "keep up to about 10 in questions.md (all of them if there are fewer)" in wait


def test_rule_5_names_one_wait_line_or_more_by_their_count(tmp_path: Path) -> None:
    """B13 round 5 F10, F41: rule 5's NEXT says "line" over one wait and "lines" over two or more, with no
    place word (Q74), and the setup report's prefix finds the draft under both."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(Path.home() / "agent-context", local_source_table("work", root))
    run_cycle(config, mode=None)
    _eval(config, "draft", "draft")
    lines = _lines(config)
    assert lines[0] == (
        "NEXT: stop: the operator confirms the baseline questions (see the WAITING ON YOU lines); "
        "session done"
    )
    assert len([ln for ln in lines if ln.startswith("WAITING ON YOU: ")]) == 2
    waits = [ln for ln in lines if ln.startswith("WAITING ON YOU: ")]
    assert setup_report._stopped_wait(lines[0], waits).startswith(setup_report._WAIT_DRAFT)
    one = (
        "NEXT: stop: the operator confirms the baseline questions (see the WAITING ON YOU line); session done"
    )
    assert setup_report._stopped_wait(one, waits).startswith(setup_report._WAIT_DRAFT)


def test_the_draft_wait_names_a_docs_repo_outside_the_home_folder_by_its_full_path(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``docs_repo`` may be set to a folder outside the home folder: the wait then names it as it is. The
    file names in the line are the tool's own two, never a document's."""
    config = _synced(tmp_path, folder)
    _eval(config, "draft", "draft")
    monkeypatch.setenv("HOME", str(tmp_path / "another-home"))  # the docs repo is not under this one
    [wait] = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU: the baseline questions")]
    assert wait == DRAFT_WAIT.format(config.docs_repo / "_eval")
    assert "~" not in wait and "_eval/" not in wait


def test_rule_5_holds_curation_even_with_pages(tmp_path: Path, folder: Path) -> None:
    """The hard gate (plan, "Decision recorded"): a draft holds the curation work list."""
    config = _synced(tmp_path, folder)
    _hand_written(config, 3)
    _eval(config, "draft", "draft")
    assert loop.next_step(config).rule == 5


def test_rule_6_run_the_before_baseline(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    _eval(config, "confirmed", "Confirmed")
    assert _lines(config) == [
        "NEXT: run the 'before' baseline in a session that did not draft the questions (start a new one if "
        f"this one did): follow step 2 (Run) of {BASELINE}, then run `{BIN} sync`"
    ]


# ---- rules 7-10: curation ---------------------------------------------------------------------------------


def test_rule_7_checkpoint_blockers_uncommitted_then_held(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    _write(
        config.docs_repo / "topics" / "area" / "orders.md",
        "---\nentity: orders\npurpose: who approves orders\nsources: []\n---\nbody\n",  # UNLISTED
    )
    want = [
        f"NEXT: 1 curation error holds the checkpoint: run `{BIN} curate`, fix every ERROR it lists, then "
        f"run `{BIN} sync`"
    ]
    assert _lines(config) == want, "the session's uncommitted page"
    report = run_cycle(config, mode=None)
    assert report.checkpoint == "held"
    assert _lines(config) == want, "committed by the sync, the held checkpoint still names it"


def test_rule_7_two_curation_errors(tmp_path: Path, folder: Path) -> None:
    """B13 round 16 T86: rule 7's verb follows a count of 2 ("hold", not "holds")."""
    config = _synced(tmp_path, folder)
    for name in ("orders", "invoices"):
        _write(
            config.docs_repo / "topics" / "area" / f"{name}.md",
            f"---\nentity: {name}\npurpose: who approves {name}\nsources: []\n---\nbody\n",  # UNLISTED
        )
    assert _lines(config) == [
        f"NEXT: 2 curation errors hold the checkpoint: run `{BIN} curate`, fix every ERROR it lists, then "
        f"run `{BIN} sync`"
    ]


def test_rule_8_run_the_after_baseline(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    _eval(config, "confirmed", "confirmed", "before")
    _hand_written(config, 20)
    assert _lines(config) == [
        "NEXT: 20 curated pages exist: run the 'after' baseline in a session that did not write them (start "
        f"a new one if this one did): follow step 2 (Run) of {BASELINE}, then run `{BIN} sync`"
    ]
    _eval(config, "confirmed", "confirmed", "before", "after")
    assert loop.next_step(config).rule == 9


def test_rule_9_the_queue_is_bounded_per_session(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    _hand_written(config, 1)  # a page exists, no _eval: the baseline rules no longer apply
    assert _lines(config) == [
        f"NEXT: 1 curation row queued: run `{BIN} curate`, curate it, then run `{BIN} sync`; session done"
    ]


def test_rule_9_two_rows_are_curated_up_to_the_bound(tmp_path: Path, folder: Path) -> None:
    """B13 round 16 T86: rule 9 at a count of 2 says "curate up to 10 of them", not "curate it"."""
    (folder / "Second Note.txt").write_text("The invoice is paid.\n", encoding="utf-8")
    config = _synced(tmp_path, folder)
    _hand_written(config, 1)
    assert _lines(config) == [
        f"NEXT: 2 curation rows queued: run `{BIN} curate`, curate up to {loop.ROWS_PER_SESSION} of them, "
        f"then run `{BIN} sync`; session done"
    ]


def test_rule_9_uncounted_sends_the_agent_to_curate_without_walking_the_mirror(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """STATE.md is written by every cycle, LaunchAgent polls included: it never pays rule 9's mirror walk."""
    config = _synced(tmp_path, folder)
    _hand_written(config, 1)
    want = (
        f"NEXT: run `{BIN} curate` and follow its NEXT line (it counts the curation queue; curate up to 10 "
        f"rows, then run `{BIN} sync`; session done)"
    )

    def no_walk(*args: object) -> list[str]:
        raise AssertionError("the mirror walk ran")

    monkeypatch.setattr(loop.curate, "uncovered_mirror_pages", no_walk)
    step = loop.next_step(config, count_queue=False)
    assert (step.rule, step.lines()) == (9, [want])
    run_cycle(config, mode=CycleMode.POLL)
    state = (config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert f"## Next\n\n{want}\n\n## This run" in state


def test_rule_10_nothing_to_do(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    (page,) = (config.docs_repo / "mirror" / "work").glob("*.md")
    mirror = config.layout.rel(page)
    head = page.read_text(encoding="utf-8")
    m = re.search(r"^rendered_sha256: ([0-9a-f]{64})$", head, re.MULTILINE)
    assert m, head
    _write(
        config.docs_repo / "topics" / "area" / "orders.md",
        f"---\nentity: orders\npurpose: who approves orders\nsources:\n  - {{path: {mirror}, "
        f"at_rendered_sha256: {m.group(1)}, role: primary}}\n---\nFinance approves them.\n",
    )
    assert run_cycle(config, mode=None).checkpoint == "advanced"
    assert _lines(config) == ["NEXT: nothing to do: session done"]


# ---- status's one loop line (KISS K08a) --------------------------------------------------------------------


def test_status_line_tracks_skill_baseline_topics_and_queue(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    line = loop.status_line(config)
    assert line == (
        "loop: skill current · inbox off · baseline missing · topics 0 · checkpoint never · to curate 1 · "
        "archive off"
    )
    (path,) = skill.skill_paths()
    path.write_text("an older skill\n", encoding="utf-8")
    assert loop.skill_state(config.docs_repo) == "stale"
    path.unlink()
    assert loop.skill_state(config.docs_repo) == "missing"
    states = []
    for questions, answers, results in (
        ("draft", "draft", ()),
        ("confirmed", "confirmed", ()),
        ("confirmed", "confirmed", ("before",)),
        ("confirmed", "confirmed", ("before", "after")),
    ):
        _eval(config, questions, answers, *results)
        states.append(loop.baseline_state(config.docs_repo))
    assert states == ["draft", "confirmed", "before", "after"]
    _hand_written(config, 2)
    assert " topics 2 " in loop.status_line(config) and "skill missing" in loop.status_line(config)


def test_baseline_under_a_file_at_the_docs_path_is_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 47 C3239 (ruling 211): a file where the docs repo belongs holds no ``_eval/questions.md``,
    so its baseline is ``missing``, not ``draft``, with no draft wait and nothing logged as unreadable (the
    read raised NotADirectoryError, which fell into the logged OSError branch and read as a draft)."""
    config = _setup(tmp_path)
    shutil.rmtree(config.docs_repo)
    config.docs_repo.write_text("not a folder\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="agentsync.loop"):
        assert loop.baseline_state(config.docs_repo) == "missing"
        assert loop.docs_waits(config) == []
        line = loop.status_line(config)
    assert "baseline draft" not in line and " baseline missing " in line
    assert not [r for r in caplog.records if "cannot read" in r.getMessage()]


def test_baseline_questions_that_cannot_be_read_stay_a_draft(tmp_path: Path) -> None:
    """C3239's other half: only a path under a non-folder reads as missing; a questions.md that exists but
    cannot be opened is still no ``missing`` baseline, since that would hide a real file."""
    config = _setup(tmp_path)
    _eval(config, "draft", "draft")
    questions = config.docs_repo / "_eval" / "questions.md"
    questions.chmod(0)
    try:
        if os.access(questions, os.R_OK):
            pytest.skip("this account reads a mode-0 file")
        assert loop.baseline_state(config.docs_repo) == "draft"
    finally:
        questions.chmod(0o644)


def test_status_line_inbox_is_the_kept_inbox_not_every_inbox_source(tmp_path: Path, folder: Path) -> None:
    """2026-10-08 D2.a: the guides name one inbox, the folder ``ensure_inbox`` keeps (publish's root_guide),
    so status's ``inbox`` part is about that folder: a hand-added inbox source whose folder is gone is
    doctor's FAIL, not "inbox missing" while the kept inbox is there. With no live source on the kept folder
    the part covers every live inbox source, as the guide then lists them all."""
    gone = tmp_path / "Contoso" / "old drop"
    config = _synced(tmp_path, folder, inbox_source_table("old-drop", gone))
    assert " · inbox missing · " in loop.status_line(config)  # no source on the kept folder yet
    config, kept = ensure_inbox(config.config_path)
    assert kept is not None and kept.path is not None
    assert " · inbox on · " in loop.status_line(config)
    gone.mkdir(parents=True)
    kept.path.rmdir()
    assert " · inbox missing · " in loop.status_line(config)
    cfg = config.config_path
    head = f'id = "{kept.id}"\n'
    paused = cfg.read_text(encoding="utf-8").replace(head, head + 'state = "paused"\n')
    cfg.write_text(paused, encoding="utf-8")
    assert " · inbox on · " in loop.status_line(load_config(cfg))  # paused: the live one is the inbox
    shutil.rmtree(gone)
    assert " · inbox missing · " in loop.status_line(load_config(cfg))


def test_status_line_matches_the_kept_inbox_by_identity_c2411(tmp_path: Path, folder: Path) -> None:
    """B13 round 43 C2411 (ruling 162): inbox() matched the kept folder by spelling (``kept in boxes``), so a
    live inbox source stored as ``INBOX`` on a case-insensitive Mac, the folder ensure_inbox keeps, missed it,
    and the word covered every live inbox source: a gone hand-added one read "inbox missing". It matches by
    identity (paths.same_folder), as publish's root_guide does, so the kept folder alone decides "on"."""
    gone = tmp_path / "Contoso" / "old drop"
    config = _synced(tmp_path, folder, inbox_source_table("old-drop", gone))
    kept = canonical_source_root(config.docs_repo.parent / "inbox")
    kept.mkdir(mode=0o700, exist_ok=True)
    upper = kept.with_name("INBOX")
    if not upper.exists() or not upper.samefile(kept):
        pytest.skip("a case-sensitive volume: INBOX is another folder")
    cfg = config.config_path
    text = cfg.read_text(encoding="utf-8")
    stored = [s for s in config.sources if s.path is not None and s.path == kept]
    if stored:  # the kept source, stored as INBOX
        text = text.replace(f"path = {toml_string(str(kept))}", f"path = {toml_string(str(upper))}")
    else:
        text += inbox_source_table("contoso-inbox", upper)
    cfg.write_text(text, encoding="utf-8")
    config, added = ensure_inbox(cfg)
    assert [s.path for s in config.sources if s.path is not None and s.path == kept] == []
    assert added is None  # INBOX is the kept folder: no second source
    assert " · inbox on · " in loop.status_line(config)


@pytest.mark.parametrize(
    "entry",
    [
        "absent",
        "folder",
        "file",
        "link-to-folder",
        "link-to-file",
        "dangling-link",
        "self-link",
        "two-link-loop",
        "link-through-a-file",
        "fifo",
        "unsearchable-folder",
        "link-into-an-unsearchable-folder",
    ],
)
def test_status_line_says_a_kept_inbox_that_is_not_a_folder_never_missing_c3257(
    tmp_path: Path, folder: Path, entry: str, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 47 C3257 (ruling 210): status's loop line read ``inbox missing`` for a file, a link that does
    not lead to a folder or an entry this account cannot read at the kept inbox, so it could not tell them
    from an absent folder while inbox_state and doctor said ``is not a folder``. It reads the entry once and
    decides by the one check: ``inbox not a folder``, ``inbox ?`` (no WARNING) for an entry it cannot read,
    ``inbox missing`` only for a folder that is not there, and ``inbox on`` for a folder or a link to one."""
    config = _synced(tmp_path, folder)
    config, kept_src = ensure_inbox(config.config_path)
    assert kept_src is not None and " · inbox on · " in loop.status_line(config)
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = [] if entry == "absent" else _put_entry(kept, entry)
    try:
        if locked and os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        with _bounded(10), caplog.at_level(logging.WARNING, logger="agentsync"):
            line = loop.status_line(load_config(config.config_path))
    finally:
        for made in locked:
            made.chmod(0o700)
    kind = _READ_KINDS.get(entry, "absent")  # the shared read: a folder it cannot list is `?` (C3690)
    want = {INBOX_ENTRY_FOLDER: "on", INBOX_ENTRY_NOT_A_FOLDER: "not a folder", INBOX_ENTRY_UNREAD: "?"}
    assert f" · inbox {want.get(kind, 'missing')} · " in line, line
    assert "cannot read inbox" not in caplog.text, caplog.text


def test_status_line_says_a_denied_kept_inbox_is_unread_where_is_dir_swallows_the_denial_c3257(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """C3257's denied row where Path.is_dir swallows EACCES (Python 3.14 does; 3.11 raises, which already
    read ``?``): a link into a folder this account cannot search reads ``inbox ?``, never ``inbox missing``,
    since the part reads config.inbox_entry, not is_dir."""
    config = _synced(tmp_path, folder)
    config, kept_src = ensure_inbox(config.config_path)
    assert kept_src is not None
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = _put_entry(kept, "link-into-an-unsearchable-folder")
    is_dir = Path.is_dir

    def swallowing(path: Path, *args: Any, **kwargs: Any) -> bool:
        if not os.access(locked[0], os.X_OK) and str(path).startswith((str(kept), str(locked[0]))):
            return False  # the denial swallowed, as 3.14's is_dir does
        return is_dir(path, *args, **kwargs)

    try:
        if os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        config = load_config(config.config_path)
        monkeypatch.setattr(Path, "is_dir", swallowing)
        with _bounded(10), caplog.at_level(logging.WARNING, logger="agentsync"):
            line = loop.status_line(config)
    finally:
        monkeypatch.undo()
        for made in locked:
            made.chmod(0o700)
    assert " · inbox ? · " in line, line
    assert "cannot read inbox" not in caplog.text, caplog.text


@pytest.mark.parametrize("entry", ["link-into-an-unsearchable-folder", "file"])
def test_status_line_reads_the_kept_entry_only_when_a_live_inbox_source_is_on_it_c3415(
    tmp_path: Path, folder: Path, entry: str, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 48 C3415 (ruling 225): status_line raised ``inbox ?`` for a kept entry this account cannot
    read before it asked whether any live inbox source is on it, so with the kept source paused and a live
    inbox elsewhere the part read ``?`` for a folder no sync reads. It matches the kept folder first and reads
    the entry only when a live inbox source is on it: the live one elsewhere reads ``inbox on``."""
    drop = tmp_path / "Contoso Drop"
    drop.mkdir()
    config = _synced(tmp_path, folder, inbox_source_table("contoso-drop", drop))
    config, kept_src = ensure_inbox(config.config_path)
    assert kept_src is not None
    cfg = config.config_path
    head = f'id = "{kept_src.id}"\n'
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace(head, head + 'state = "paused"\n'), encoding="utf-8"
    )
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = _put_entry(kept, entry)
    try:
        if locked and os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        config = load_config(cfg)
        assert [s.id for s in config.live_sources() if s.kind is SourceKind.INBOX] == ["contoso-drop"]
        with _bounded(10), caplog.at_level(logging.WARNING, logger="agentsync"):
            line = loop.status_line(config)
    finally:
        for made in locked:
            made.chmod(0o700)
    assert " · inbox on · " in line, line
    assert "cannot read inbox" not in caplog.text, caplog.text


def _nothing_to_draft(config: Config, why: str, inbox: str | None = None) -> str:
    """Rule 4's NEXT over an empty mirror (B13 round 44 C2630 with C2603, ruling 181): the opening kept, the
    move the operator's, and ``or the inbox (<inbox>)`` only for an inbox that is read (C2602)."""
    if why.endswith(("download it", "download them")):
        return f"NEXT: {loop.NOTHING_TO_DRAFT}: {why}; nothing for the agent to do now; session done"
    clause = f" or the inbox ({inbox})" if inbox is not None else ""
    return (
        f"NEXT: {loop.NOTHING_TO_DRAFT}: {why}; adding a folder that holds documents (`{BIN} add-source "
        "'<folder>'`, the full path in single quotes, each ' in it written as '\\'') or putting files in a "
        f"synced folder{clause} is the operator's choice, not a step for the agent: show them this line; "
        "session done"
    )


_EMPTY_WHY = (
    "the synced folders hold no converted document yet (no file, only empty subfolders, or files not read)"
)


def test_an_empty_mirror_asks_for_no_draft_c2424(tmp_path: Path) -> None:
    """B13 round 43 C2424 (ruling 163): rule 4 counted curated topic pages, never converted mirror pages, so a
    synced folder holding only an empty subfolder was asked for a baseline draft, and the honest empty draft
    was then a wait to keep about 10 questions and confirm them. With no converted page in the mirror the
    step says ``nothing to draft yet``, why and the move, under rule 4; an empty draft is no wait either."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    why = _EMPTY_WHY
    assert not [s for s in config.sources if s.kind is SourceKind.INBOX]  # no inbox: no inbox clause (C2602)
    step = loop.next_step(config)
    assert step.rule == 4 and _lines(config)[0] == _nothing_to_draft(config, why), step
    assert "the operator's choice, not a step for the agent" in step.step, step  # C2630 with C2603
    assert "the inbox (" not in step.step and ": add a folder" not in step.step, step
    root_eval = config.docs_repo / "_eval"
    _write(root_eval / "questions.md", "status: draft\n")
    _write(root_eval / "answers.md", "status: draft\n")
    assert loop.docs_waits(config) == []
    step = loop.next_step(config)
    assert step.rule == 4 and _lines(config) == [_nothing_to_draft(config, why)], _lines(config)
    _eval(config, "draft", "draft")  # a draft that holds a question is the operator's to confirm
    assert loop.next_step(config).rule == 5


@pytest.mark.parametrize("case", ["live", "paused", "retired", "elsewhere", "not-added"])
def test_nothing_to_draft_names_only_an_inbox_that_is_read_c2602(tmp_path: Path, case: str) -> None:
    """B13 round 44 C2602 with C2649 and C2719 (ruling 181): rule 4's ``nothing to draft yet`` named
    ``~/agent-context/inbox`` whatever sat there, so a paused or retired inbox source, or none, was offered as
    a drop folder no sync reads, and a live inbox elsewhere was never named. The clause names the folder
    inbox_state answers only when a live inbox source sits on it, else a live inbox source elsewhere as the
    root guide names it (config.live_inbox, the one helper both read), else nothing."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    kept = config.docs_repo.parent / "inbox"
    want: str | None = None
    if case == "elsewhere":
        drop = tmp_path / "Contoso Drop"
        drop.mkdir()
        cfg = config.config_path
        cfg.write_text(
            cfg.read_text(encoding="utf-8") + inbox_source_table("contoso-drop", drop), encoding="utf-8"
        )
        config = load_config(cfg)
        want = publish._display_path(drop)
    elif case != "not-added":
        config, box = ensure_inbox(config.config_path)
        assert box is not None
        if case == "live":
            want = loop._shown(kept)
        else:
            cfg = config.config_path
            head = f'id = "{box.id}"\n'
            extra = 'retired_reason = "moved"\n' if case == "retired" else ""
            cfg.write_text(
                cfg.read_text(encoding="utf-8").replace(head, head + f'state = "{case}"\n{extra}'),
                encoding="utf-8",
            )
            config = load_config(cfg)
    assert run_cycle(config, mode=None).exit_code == 0  # a live inbox is listed: rule 3 passes
    step = loop.next_step(config)
    assert step.rule == 4 and step.step.startswith(f"{loop.NOTHING_TO_DRAFT}: "), step
    assert _lines(config)[0] == _nothing_to_draft(config, _EMPTY_WHY, want), _lines(config)
    if want is None:
        assert "inbox" not in step.step, step
    if case == "elsewhere":  # the root guide names the same folder
        manifest: Any = None  # root_guide reads the config alone
        assert want in publish.Publisher(config, manifest).root_guide(), want


@pytest.mark.parametrize("entry", ["file", "dangling-link", "link-to-file"])
@pytest.mark.parametrize("second", [False, True])
def test_nothing_to_draft_never_names_a_kept_inbox_that_is_not_a_folder_c2937(
    tmp_path: Path, entry: str, second: bool
) -> None:
    """B13 round 45 C2937 with C2807 (ruling 194): a file, a dangling link or a link to a file put where a
    configured live inbox was made status say ``not added (<folder> is not a folder)`` while rule 4 still
    offered that path (or the link's target) as the drop folder, since live_inbox matched the kept path
    lexically. It drops every candidate on that entry from both branches; a second live inbox is named."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None
    drop = tmp_path / "Contoso Drop"
    if second:
        drop.mkdir()
        cfg = config.config_path
        table = inbox_source_table("zz-drop", drop)
        cfg.write_text(cfg.read_text(encoding="utf-8") + table, encoding="utf-8")
    assert run_cycle(load_config(config.config_path), mode=None).exit_code == 0
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    if entry == "file":
        kept.write_text("contoso note\n", encoding="utf-8")
    elif entry == "dangling-link":
        kept.symlink_to(kept.parent / "contoso-missing")
    else:
        (kept.parent / "contoso-note.txt").write_text("x\n", encoding="utf-8")
        kept.symlink_to(kept.parent / "contoso-note.txt")
    config = load_config(config.config_path)
    assert inbox_state(config)[1] == f"not added ({kept} is not a folder)"
    clause = loop._inbox_clause(config)
    guide = publish.Publisher(config, None).root_guide()  # type: ignore[arg-type]  # reads the config alone
    for word in ("agent-context/inbox", "contoso-missing", "contoso-note.txt"):
        assert word not in clause and word not in guide, (word, clause)
    if second:
        assert clause == f" or the inbox ({publish._display_path(drop)})", clause
        assert f"into `{publish._display_path(drop)}`" in guide
    else:
        assert clause == "", clause
    assert run_cycle(config, mode=None).exit_code == 0
    step = loop.next_step(config)
    assert step.rule == 4 and step.step.startswith(f"{loop.NOTHING_TO_DRAFT}: "), step
    assert ("inbox (" in step.step) is second, step


@pytest.mark.parametrize("entry", ["file", "dangling-link", "link-to-file", "self-link"])
def test_an_inbox_that_is_not_a_folder_is_a_note_naming_it_as_typed_c2814(tmp_path: Path, entry: str) -> None:
    """B13 round 45 C2814 (ruling 194): a file (or a link that is not a folder) at the kept inbox's name gave
    the sync's ``was not fully listed: a later sync lists a file that was still being written`` note, which
    read as transient, or (a dangling link) a missing-root wait. LocalArm stores ``UNKNOWN_NOTDIR`` for its
    root and the sync prints a note of its own naming the folder as typed with step 2's remedy: a note,
    never a wait, the NEXT unchanged."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    before = loop.next_step(config)
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    if entry == "file":
        kept.write_text("contoso note\n", encoding="utf-8")
    elif entry == "dangling-link":
        kept.symlink_to(kept.parent / "contoso-missing")
    elif entry == "self-link":
        kept.symlink_to("inbox")
    else:
        (kept.parent / "contoso-note.txt").write_text("x\n", encoding="utf-8")
        kept.symlink_to(kept.parent / "contoso-note.txt")
    config = load_config(config.config_path)
    assert run_cycle(config, mode=None).exit_code == 0
    step = loop.next_step(config)
    note = (  # one phrase for every entry that is not a folder, a loop included (B13 round 47 C3213)
        f"the inbox ({box.id}) is not a folder: {loop._shown(kept)} is a file or a link that does not lead "
        "to a folder, and no later sync lists it until it is moved aside: keeping a copy, move it aside, "
        "then run step 2 again; it does not block the next step"
    )
    assert note in step.notes, step.notes
    assert not any("a later sync lists" in n for n in step.notes), step.notes
    assert not any("contoso-missing" in w or "contoso-note" in w for w in (*step.waits, *step.notes)), step
    assert (step.rule, step.waits) == (before.rule, before.waits), (step, before)
    # B13 round 47 C3212 (ruling 210): a folder back at that name before the next sync (here a link to one)
    # gives no inbox note, never the "a later sync lists" note, and the waits stay
    kept.unlink()
    kept.symlink_to(tmp_path / "inbox-moved")
    step = loop.next_step(load_config(config.config_path))
    assert not any(n.startswith("the inbox (") for n in step.notes), step.notes
    assert not any("a later sync lists" in n for n in step.notes), step.notes
    assert (step.rule, step.waits) == (before.rule, before.waits), (step, before)


def test_another_inbox_that_is_not_a_folder_gets_its_own_remedy_never_step_2_c3044(tmp_path: Path) -> None:
    """B13 round 46 C3044 (ruling 204): C2814's note told every inbox source whose root is not a folder to run
    step 2 again, which recreates only the kept inbox, so following it for a second inbox turned the note into
    a missing-root wait. That source's note says to put a folder back at that name or fix its path, keeping a
    copy; still a note, never a wait; the kept inbox's note is unchanged (the C2814 test)."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None
    drop = tmp_path / "Contoso Drop"
    drop.mkdir()
    cfg = config.config_path
    cfg.write_text(cfg.read_text(encoding="utf-8") + inbox_source_table("zz-drop", drop), encoding="utf-8")
    config = load_config(cfg)
    assert run_cycle(config, mode=None).exit_code == 0
    before = loop.next_step(config)
    drop.rename(tmp_path / "drop-moved")  # moved aside, never removed
    drop.write_text("contoso note\n", encoding="utf-8")
    assert run_cycle(config, mode=None).exit_code == 0
    step = loop.next_step(config)
    note = (  # its own "until": moving the file aside lists nothing (B13 round 47 C3261, ruling 210)
        f"the inbox (zz-drop) is not a folder: {publish._display_path(drop)} is a file or a link that does "
        "not lead to a folder, and no later sync lists it until a folder is back at that name or its path is "
        "fixed: keeping a copy, move it aside and put a folder back at that name, or fix path in [[source]] "
        f'id = "zz-drop" in {loop._shown(cfg)}; it does not block the next step'
    )
    assert note in step.notes, step.notes
    assert not any("step 2" in n for n in step.notes if n.startswith("the inbox (zz-drop)")), step.notes
    assert (step.rule, step.waits) == (before.rule, before.waits), (step, before)
    drop.unlink()
    drop.mkdir()  # a folder put back before the next sync: no note, no missing-root wait (C3212)
    step = loop.next_step(config)
    assert not any(n.startswith("the inbox (zz-drop)") for n in step.notes), step.notes
    assert not any("a later sync lists" in n for n in step.notes), step.notes
    assert (step.rule, step.waits) == (before.rule, before.waits), (step, before)


# what config.inbox_entry reads for each kind of entry at the kept inbox's name (round 47 entry-kind rule)
_ENTRY_KINDS = {
    "folder": INBOX_ENTRY_FOLDER,
    "file": INBOX_ENTRY_NOT_A_FOLDER,
    "link-to-folder": INBOX_ENTRY_FOLDER,
    "link-to-file": INBOX_ENTRY_NOT_A_FOLDER,
    "dangling-link": INBOX_ENTRY_NOT_A_FOLDER,
    "self-link": INBOX_ENTRY_NOT_A_FOLDER,
    "two-link-loop": INBOX_ENTRY_NOT_A_FOLDER,
    "link-through-a-file": INBOX_ENTRY_NOT_A_FOLDER,
    "fifo": INBOX_ENTRY_NOT_A_FOLDER,
    "unsearchable-folder": INBOX_ENTRY_FOLDER,
    "link-into-an-unsearchable-folder": INBOX_ENTRY_UNREAD,
}

# what the readers' one bounded read (config.kept_inbox_read) gives: inbox_entry's answer, and a folder this
# account cannot list is unread there, by one listing (B13 round 49 C3690, ruling 237); inbox_entry itself
# stays lstat and stat only, so _ENTRY_KINDS keeps its row
_READ_KINDS = {**_ENTRY_KINDS, "unsearchable-folder": INBOX_ENTRY_UNREAD}


def _put_entry(kept: Path, entry: str) -> list[Path]:
    """Put ``entry`` at ``kept``'s name; returns the folders made mode 0, for the caller to restore."""
    near = kept.parent
    locked: list[Path] = []
    if entry == "folder":
        kept.mkdir()
    elif entry == "file":
        kept.write_text("contoso note\n", encoding="utf-8")
    elif entry == "link-to-folder":
        (near / "contoso-drop").mkdir()
        kept.symlink_to(near / "contoso-drop")
    elif entry in ("link-to-file", "link-through-a-file"):
        (near / "contoso-note.txt").write_text("x\n", encoding="utf-8")
        kept.symlink_to(near / "contoso-note.txt" / ("sub" if entry == "link-through-a-file" else ""))
    elif entry == "dangling-link":
        kept.symlink_to(near / "contoso-missing")
    elif entry == "self-link":
        kept.symlink_to("inbox")
    elif entry == "two-link-loop":
        (near / "contoso-loop").symlink_to(kept)
        kept.symlink_to(near / "contoso-loop")
    elif entry == "fifo":
        os.mkfifo(kept)
    elif entry == "unsearchable-folder":
        kept.mkdir()
        locked.append(kept)
    else:
        (near / "contoso-locked" / "sub").mkdir(parents=True)
        kept.symlink_to(near / "contoso-locked" / "sub")
        locked.append(near / "contoso-locked")
    for folder in locked:
        folder.chmod(0)
    return locked


def test_the_kept_inbox_typed_probe_names_the_inbox_as_typed_and_nothing_else_c3690(tmp_path: Path) -> None:
    """B13 round 49 C3690 with C3692 (ruling 237): cycle._kept_inbox_typed, the lazy probe lane E's walk alarm
    reads after a failed root listing, gives the kept inbox as typed for the inbox source on it, at mode 000
    too, and None for any other source and for a read that timed out."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None
    kept = config.docs_repo.parent / "inbox"
    on = config.source(box.id)
    assert cycle_module._kept_inbox_typed(config, on) == publish._display_path(kept)
    kept.chmod(0)
    try:
        if os.access(kept, os.R_OK):
            pytest.skip("this account lists a mode-0 folder")
        assert cycle_module._kept_inbox_typed(config, on) == publish._display_path(kept)
    finally:
        kept.chmod(0o700)
    others = [s for s in config.sources if s.id != box.id]
    assert others and all(cycle_module._kept_inbox_typed(config, s) is None for s in others)
    timed_out = (kept, config_module.INBOX_ENTRY_TIMED_OUT)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cycle_module, "kept_inbox_entry", lambda c, s: timed_out)
        assert cycle_module._kept_inbox_typed(config, on) is None


@pytest.mark.parametrize("entry", sorted(_ENTRY_KINDS))
def test_every_reader_decides_the_kept_inbox_by_one_check_and_rechecks_a_stored_finding_c3260_c3212(
    tmp_path: Path, entry: str
) -> None:
    """B13 round 47 C3260 with C3212 (ruling 210): doctor, the cycle's alarm and loop's missing-root arm each
    had their own copy of "the kept inbox is not a folder", and loop's note trusted the last walk's finding,
    so a folder put back read as a file to move aside until the next sync. config.kept_inbox_not_a_folder is
    the one test (doctor's copy is gone), and a stored not-a-folder finding is checked against the entry as it
    is now: over every kind of entry each reader returns, raises nothing, and names it as the others do."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    before = loop.next_step(config)
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    kept.write_text("contoso note\n", encoding="utf-8")
    assert run_cycle(load_config(config.config_path), mode=None).exit_code == 0  # stores the finding
    kept.unlink()
    locked = _put_entry(kept, entry)
    try:
        if locked and os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        with _bounded(30):
            config = load_config(config.config_path)
            on = config.source(box.id)
            kind = inbox_entry(kept)
            want = _ENTRY_KINDS[entry]
            assert kind.startswith(want) if want == INBOX_ENTRY_UNREAD else kind == want, kind
            not_a_folder = kind == INBOX_ENTRY_NOT_A_FOLDER
            assert kept_inbox_not_a_folder(config, on) == (kept if not_a_folder else None), entry
            words = inbox_state(config)[1]
            assert (words == f"not added ({kept} is not a folder)") is not_a_folder, words
            assert words.startswith("not read (") is (_READ_KINDS[entry] == INBOX_ENTRY_UNREAD), words
            assert not hasattr(doctor, "_kept_inbox_not_a_folder")  # the one test, never a copy
            rows = doctor._check_local_source(config, on, Path(sys.executable))
            listable = next(r for r in rows if r.name.endswith(".listable"))
            if not_a_folder:
                assert listable.detail == f"{doctor.list_spelling(kept)} is not a folder", listable.detail
            step = loop.next_step(config)
        noted = [n for n in step.notes if n.startswith(f"the inbox ({box.id}) is not a folder: ")]
        # the stored finding stays until a folder is at that name again; an entry this account cannot read
        # cannot refute it (C3212's verifier)
        assert bool(noted) is (_READ_KINDS[entry] != INBOX_ENTRY_FOLDER), step.notes  # the shared read
        assert all(loop._shown(kept) in n for n in noted), noted
        assert not any("a later sync lists" in n for n in step.notes), step.notes
        shown = [*step.waits, *step.notes, *(r.detail + (r.fix or "") for r in rows if not_a_folder)]
        for text in shown:  # the folder as typed, never a link's target (a link to a folder reads live)
            assert "contoso-" not in text, text
        assert (step.rule, step.waits) == (before.rule, before.waits), (step, before)
    finally:
        for folder in locked:
            folder.chmod(0o700)


@pytest.mark.parametrize(
    "entry",
    ["file", "dangling-link", "link-to-file", "self-link", "link-through-a-file", "two-link-loop", "fifo"],
)
def test_the_walks_alarm_names_the_kept_inbox_as_typed_never_a_links_target_c3007(
    tmp_path: Path, entry: str, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 46 C3007 (ruling 204): the source on the kept inbox stores the link's target as its path, so
    the walk's alarm, its echoed warning and STATE.md read ``source root missing: <target>`` (a dangling link)
    or ``source root is not a directory: <target>``, naming a target every other reader hides. The cycle reads
    loop's test (config.kept_inbox_not_a_folder) and the alarm names the folder as typed, keeping the walk's
    safety words; the C2814 note stays."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    _put_entry(kept, entry)
    with _bounded(60), caplog.at_level(logging.WARNING, logger="agentsync"):
        config = load_config(config.config_path)
        report = run_cycle(config, mode=None)
    assert report.exit_code == 0
    alarm = (  # one phrase, a self-link included, and a pointer to the line with the remedy (C3213, C3258)
        f"source root is not a folder: {publish._display_path(kept)} is a file or a link that does not lead "
        f"to a folder (walk skipped; nothing is deleted; the note that begins the inbox ({box.id}) is not a "
        f"folder says what to do, and `{BIN} status` prints it too)"
    )
    [src] = [r for r in report.sources if r.source_id == box.id]
    assert src.alarms == (alarm,), src.alarms
    state = (config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert alarm in state and f"{box.id}: {alarm}" in caplog.text, caplog.text
    for text in (state, caplog.text, *src.alarms):
        assert "contoso-" not in text, text
    assert not any("source root missing" in a or "not a directory" in a for a in src.alarms)
    step = loop.next_step(config)
    note = (  # the kept inbox's own note in full, never the not-fully-listed one (B13 round 47 C3312)
        f"the inbox ({box.id}) is not a folder: {loop._shown(kept)} is a file or a link that does not lead "
        "to a folder, and no later sync lists it until it is moved aside: keeping a copy, move it aside, "
        "then run step 2 again; it does not block the next step"
    )
    assert note in step.notes, step.notes
    assert not any(n.startswith(f"the inbox ({box.id}) was not fully listed") for n in step.notes), step.notes
    others = [r for r in report.sources if r.source_id != box.id]
    assert others and all(not r.alarms for r in others), others
    if (
        entry == "dangling-link"
    ):  # a local source at the link's target keeps its own words (the review's find)
        on = config.source(box.id)
        assert kept_inbox_not_a_folder(config, on) == kept
        assert kept_inbox_not_a_folder(config, dataclasses.replace(on, kind=SourceKind.LOCAL)) is None


@pytest.mark.parametrize("entry", sorted(_ENTRY_KINDS))
def test_the_walk_names_every_kept_inbox_entry_as_typed_c3312_c3211(
    tmp_path: Path, entry: str, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 47 C3312 and C3211 (ruling 210): a link through a file failed the root's lstat with ENOTDIR,
    which set no root_notdir, so NEXT promised that a later sync lists it; and a link into a folder this
    account cannot search read ``source root unreadable: <the link's target>``. Over every kind of entry
    at the kept inbox the walk returns, a not-a-folder entry gives the not-a-folder alarm and loop's restore
    note, an unread one ``source root is not read: <inbox as typed>: Permission denied``, and none names a
    target. Round 49 C3692: the kept inbox itself at mode 000, which stats as a folder and so reached the
    walk, reads ``source root is not read`` too, where the walk's generic words pointed at ``ls -ld``."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = _put_entry(kept, entry)
    try:
        if locked and os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        with _bounded(60), caplog.at_level(logging.WARNING, logger="agentsync"):
            config = load_config(config.config_path)
            report = run_cycle(config, mode=None)
            step = loop.next_step(config)
        state = (config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    finally:
        for folder in locked:
            folder.chmod(0o700)
    assert report.exit_code == 0
    [src] = [r for r in report.sources if r.source_id == box.id]
    typed = publish._display_path(kept)
    # B13 round 49 C3692 (ruling 237): the kept inbox itself at mode 000 is unread to every reader (lane B's
    # C3690), and the walk now gives it C3211's alarm too
    kind = _READ_KINDS[entry]
    if kind == INBOX_ENTRY_NOT_A_FOLDER:
        assert src.alarms == (
            f"source root is not a folder: {typed} is a file or a link that does not lead to a folder "
            f"(walk skipped; nothing is deleted; the note that begins the inbox ({box.id}) is not a folder "
            f"says what to do, and `{BIN} status` prints it too)",
        ), src.alarms
        assert any(
            n.startswith(f"the inbox ({box.id}) is not a folder: ")
            and n.endswith("move it aside, then run step 2 again; it does not block the next step")
            for n in step.notes
        ), step.notes
        assert not any("a later sync lists" in n for n in step.notes), step.notes
    elif kind == INBOX_ENTRY_UNREAD:
        alarm = (
            f"source root is not read: {typed}: Permission denied (walk skipped; nothing is deleted; "
            f"`{BIN} status` says what to do)"
        )
        assert src.alarms == (alarm,), src.alarms
        assert alarm in state and f"{box.id}: {alarm}" in caplog.text, caplog.text
        for text in (state, caplog.text):  # the link's target is never named, nor the home spelled out
            assert "contoso-locked" not in text and str(Path.home()) not in text, text
    else:  # a folder, a link to one, or a folder it cannot search: no not-a-folder or unread words
        assert not any("is not a folder" in a or "is not read" in a for a in src.alarms), src.alarms
    for text in (*src.alarms, *step.notes):
        assert "contoso-" not in text, text


@pytest.mark.parametrize("entry", ["link-into-an-unsearchable-folder", "unsearchable-folder"])
def test_a_denied_inbox_root_that_lists_again_gives_no_partial_note_c3510(tmp_path: Path, entry: str) -> None:
    """B13 round 48 C3510 (ruling 225): after a sync that could not read the kept inbox's root (a link into a
    folder this account cannot search, or the inbox folder itself mode 0), a readable folder put back at that
    name still read ``the inbox (<id>) was not fully listed`` in status until the next sync, since C3212's
    folder-again check covered only the not-a-folder note. The root-unlisted inbox's note is gated by a live,
    bounded listing of the root: while it still refuses, a note stays (a stat would read the mode-0 folder as
    a folder); once it lists, no inbox note at all."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = _put_entry(kept, entry)
    try:
        if os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        with _bounded(60):
            config = load_config(config.config_path)
            assert run_cycle(config, mode=None).exit_code == 0
            denied = loop.next_step(load_config(config.config_path)).notes
            if entry == "unsearchable-folder":
                kept.chmod(0o700)  # the folder this account reads again
            else:
                kept.rename(tmp_path / "link-moved")  # the link moved aside, a folder put back
                kept.mkdir()
            again = loop.next_step(load_config(config.config_path)).notes
    finally:
        for folder in locked:
            folder.chmod(0o700)
    assert any(n.startswith(f"the inbox ({box.id}) ") for n in denied), denied
    assert not any(n.startswith(f"the inbox ({box.id}) ") for n in again), again
    assert not any("was not fully listed" in n for n in again), again


@pytest.mark.parametrize("entry", ["link-into-an-unsearchable-folder", "unsearchable-folder"])
def test_an_inbox_root_this_account_cannot_read_gets_its_own_note_c3514(
    tmp_path: Path, entry: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 48 C3514 (ruling 225): for an inbox whose root this account cannot read, sync and status gave
    the generic ``the inbox (<id>) was not fully listed: a later sync lists a file that was still being
    written ...`` note while the walk's alarm named the cause. The root gets its own note naming the inbox as
    typed and the refusal's strerror, pointing at the listable line (status prints this note too), and none
    once a folder this account reads is back."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = _put_entry(kept, entry)
    note = (
        f"note: the inbox ({box.id}) is not read: {loop._shown(kept)}: Permission denied; no later sync "
        f"lists it until this account can read it again: the fix on the source.{box.id}.listable line says "
        "what to do; it does not block the next step"
    )
    cfg = str(config.config_path)
    try:
        if os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        capsys.readouterr()
        with _bounded(120):
            cli.main(["sync", "--config", cfg])
            synced = capsys.readouterr().out.splitlines()
            cli.main(["status", "--config", cfg])
            status = capsys.readouterr().out.splitlines()
            if entry == "unsearchable-folder":
                kept.chmod(0o700)  # the folder this account reads again
            else:
                kept.rename(tmp_path / "link-moved")  # the link moved aside, a folder put back
                kept.mkdir()
            cli.main(["status", "--config", cfg])
            again = capsys.readouterr().out.splitlines()
    finally:
        for folder in locked:
            folder.chmod(0o700)
    for out in (synced, status):
        assert out.count(note) == 1, out
        assert not any("was not fully listed" in ln for ln in out), out
        assert not any("contoso-" in ln for ln in out if ln.startswith("note: ")), out
    assert any(f"source.{box.id}.listable" in ln for ln in status), status  # the line the note points at
    assert not any(ln.startswith(f"note: the inbox ({box.id}) ") for ln in again), again


def _forget_kept_inbox_reads() -> None:
    """config.forget_kept_inbox_reads once the probe threads a held run abandoned have ended: the probe's
    ``call_with_timeout`` gives up first and leaves its thread waiting out kept_inbox_read's own limit, which
    then keeps the timeout, so a forget before that thread ends is undone (B13 round 48 C3414)."""
    deadline = time.monotonic() + 15
    while any(t.name == "agentsync-root" for t in threading.enumerate()) and time.monotonic() < deadline:
        time.sleep(0.05)
    config_module.forget_kept_inbox_reads()


def test_the_kept_inbox_probe_is_bounded_and_run_only_by_a_failed_root_read_c3311(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 47 C3311: the cycle read the kept inbox's entry before every inbox walk, following a link
    with no time limit (a stat a privacy prompt may hold), and live_inbox did the same for the guide on every
    sync. The probe runs only in a root branch that fails, bounded like the root's own reads, so a held stat
    holds the walk with their words, and live_inbox's read is bounded too: ``sync`` and ``sync --dry-run``
    both return."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")
    (tmp_path / "contoso-note.txt").write_text("x\n", encoding="utf-8")
    kept.symlink_to(tmp_path / "contoso-note.txt")
    config = load_config(config.config_path)
    real = config_module.inbox_entry
    calls: list[Path] = []
    release = threading.Event()

    def held(folder: Path) -> str:
        calls.append(folder)
        release.wait(20)  # a stat held by a privacy prompt; released at the end, never left running
        return real(folder)

    monkeypatch.setattr(arm_local, "LISTING_TIMEOUT_S", 1.0)
    monkeypatch.setattr(config_module, "inbox_entry", held)
    try:
        with _bounded(90):
            began = time.monotonic()
            assert config_module.live_inbox(config) is None  # names no kept inbox
            assert time.monotonic() - began < 10  # bounded: never the held stat's 20 s
            for mode in (CycleMode.DRY_RUN, None):
                calls.clear()
                # each command is its own process: a kept timeout lasts one process (B13 round 48 C3414)
                _forget_kept_inbox_reads()
                report = run_cycle(config, mode=mode)
                [src] = [r for r in report.sources if r.source_id == box.id]
                assert any("reading the root did not return within 1s" in a for a in src.alarms), src.alarms
                assert calls, mode
            # the CLI sync: its NEXT reads the entry too (inbox_state, the not-a-folder note), bounded alike
            calls.clear()
            _forget_kept_inbox_reads()
            began = time.monotonic()
            cli.main(["sync", "--config", str(config.config_path)])
            assert calls and time.monotonic() - began < 15, (len(calls), time.monotonic() - began)
            monkeypatch.setattr(config_module, "inbox_entry", real)
            (kept.parent / "contoso-drop").mkdir()
            kept.unlink()
            kept.symlink_to(kept.parent / "contoso-drop")
            config = load_config(config.config_path)
            monkeypatch.setattr(config_module, "inbox_entry", held)
            calls.clear()
            monkeypatch.setattr(cycle_module, "kept_inbox_entry", lambda *_: pytest.fail("probe ran"))
            report = run_cycle(config, mode=CycleMode.DRY_RUN)  # a root that reads: the probe never runs
            assert all(not r.alarms for r in report.sources if r.source_id == box.id), report.sources
    finally:
        release.set()


@pytest.mark.parametrize("entry", sorted(_ENTRY_KINDS))
def test_a_second_inbox_that_is_not_a_folder_reads_not_a_folder_with_its_own_remedy_c3215(
    tmp_path: Path, entry: str
) -> None:
    """B13 round 47 C3215 (ruling 210): a second inbox source whose folder is a file read ``source root is
    not a directory`` in the walk and ``is not a directory`` in doctor, while its note said ``is not a
    folder``. Over every kind of entry at its path each reader returns and raises nothing; one the walk finds
    is not a folder (a file, a link to one, a FIFO, a path through a file) reads ``not a folder`` in the
    alarm, doctor and the note, with its own ``until`` and remedy, never step 2's, its full path kept; the
    volume row is unchanged."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None
    drop = tmp_path / "zz" / "inbox"
    drop.mkdir(parents=True)
    cfg = config.config_path
    cfg.write_text(cfg.read_text(encoding="utf-8") + inbox_source_table("zz-drop", drop), encoding="utf-8")
    assert run_cycle(load_config(cfg), mode=None).exit_code == 0
    drop.rename(tmp_path / "drop-moved")  # moved aside, never removed
    locked = _put_entry(drop, entry)
    try:
        if locked and os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        with _bounded(60):
            config = load_config(cfg)
            on = config.source("zz-drop")
            report = run_cycle(config, mode=None)
            rows = doctor._check_local_source(config, on, Path(sys.executable))
            step = loop.next_step(config)
    finally:
        for folder in locked:
            folder.chmod(0o700)
    assert on.path is not None
    [src] = [r for r in report.sources if r.source_id == "zz-drop"]
    listable = next(r for r in rows if r.name == "source.zz-drop.listable")
    texts = [*src.alarms, *(r.detail + (r.fix or "") for r in rows), *step.notes]
    assert not any("step 2" in t for t in texts if "zz-drop" in t or "zz/" in t), texts
    if entry in ("file", "link-to-file", "fifo", "link-through-a-file"):
        assert src.alarms == (
            f"source root is not a folder: {on.path} (walk skipped; nothing is deleted; no later sync lists "
            "it until a folder is back at that name or its path is fixed: the note that begins the inbox "
            f"(zz-drop) is not a folder says how, and `{BIN} status` prints it too)",
        ), src.alarms
        assert listable.detail == f"{doctor.list_spelling(on.path)} is not a folder", listable.detail
        assert listable.fix == (
            f"restore {doctor._prose_path(on.path)} as a folder: no later sync lists it until a folder is "
            "back at that name or its path is fixed; keeping a copy, move it aside and put a folder back at "
            f'that name, or fix path in [[source]] id = "zz-drop" in {doctor._shown(cfg)}'
        ), listable.fix
        assert doctor.is_persons_fix(listable.fix)  # the person's, never handed to the agent
        assert any(n.startswith("the inbox (zz-drop) is not a folder: ") for n in step.notes), step.notes
        if entry != "link-through-a-file":  # the volume row as it was: a file sits on a volume
            volume = next(r for r in rows if r.name == "source.zz-drop.volume")
            assert volume.ok and volume.detail.startswith("volume UUID "), volume
    for text in texts:
        assert "is not a directory" not in text or "zz" not in text, text


@pytest.mark.parametrize("entry", ["self-link", "two-link-loop", "dangling-link", "link-to-folder"])
def test_a_second_inbox_that_loops_reads_not_a_folder_with_the_persons_fix_c3511(
    tmp_path: Path, entry: str
) -> None:
    """B13 round 48 C3511 (ruling 226): a second inbox source that is a self-link (INBOX2L's ``gamma ->
    gamma``) read ``Too many levels of symbolic links`` with a look-in-Finder fix, the agent's, and a
    dangling one ``does not exist``. A link at a second inbox source that leads to no folder now gets the
    not-a-folder words and the person's fix (``other_inbox_not_a_folder_fix``), its sentinel and volume rows
    an [ok] pointer at that line; a link to a real folder stays listable."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None
    drop = tmp_path / "zz" / "inbox"
    drop.mkdir(parents=True)
    cfg = config.config_path
    cfg.write_text(cfg.read_text(encoding="utf-8") + inbox_source_table("zz-drop", drop), encoding="utf-8")
    assert run_cycle(load_config(cfg), mode=None).exit_code == 0
    drop.rename(tmp_path / "drop-moved")  # moved aside, never removed
    _put_entry(drop, entry)
    with _bounded(60):
        config = load_config(cfg)
        on = dataclasses.replace(config.source("zz-drop"), sentinel="README.txt")
        rows = {r.name: r for r in doctor._check_local_source(config, on, Path(sys.executable))}
    assert on.path is not None
    listable = rows["source.zz-drop.listable"]
    sentinel, volume = rows["source.zz-drop.sentinel"], rows["source.zz-drop.volume"]
    if entry == "link-to-folder":  # a link to a real folder: listable, as before (empty is its normal state)
        assert listable.ok and "is not a folder" not in listable.detail, listable
        assert volume.ok and volume.detail.startswith("volume UUID "), volume
        return
    if entry == "dangling-link":
        # config load resolves the path to the link's target, which does not exist: that path's own row,
        # the person's fix, never "Too many levels" or a look in Finder
        assert listable.detail.endswith(" does not exist") and doctor.is_persons_fix(listable.fix), listable
        assert all(
            "Too many levels" not in r.detail and "opens in Finder" not in (r.fix or "")
            for r in rows.values()
        )
        return
    shown = doctor.list_spelling(expand(on.path))
    assert listable.detail == f"{shown} is not a folder", listable.detail
    fix = doctor.other_inbox_not_a_folder_fix(config, on)
    assert listable.fix == fix and fix.startswith("restore ") and doctor.is_persons_fix(fix), listable.fix
    pointer = "is not a folder; the listable line above says what to do"
    assert (
        sentinel.ok and sentinel.fix is None and sentinel.detail.endswith(f"not checked: {shown} {pointer}")
    )
    assert volume.ok and volume.fix is None and volume.detail == f"volume UUID not checked: {shown} {pointer}"
    for row in rows.values():
        for words in ("Too many levels", "opens in Finder", "is a symlink", "does not exist", "is missing"):
            assert words not in row.detail + (row.fix or ""), row
    # the report files that FAIL as doctor does: the person's, listable alone (B13 round 49 C3651, C3658)
    r = setup_report._Run(cfg, setup_report.ReportHooks(), 12.0)
    r.facts.doctor_problems = [("FAIL", listable.name, f"{listable.detail} (fix: {listable.fix})")]
    with _bounded(60):
        assert setup_report._source_root_fails(r) == {"source.zz-drop.listable"}
        sort = setup_report._sort_doctor(r, [])
    assert sort.unexpected == [] and len(sort.from_source_root) == 1, sort


@pytest.mark.parametrize("entry", ["self-link", "two-link-loop"])
def test_a_second_inbox_that_loops_reads_not_a_folder_in_the_walk_as_its_note_does_c3511(
    tmp_path: Path, entry: str
) -> None:
    """B13 round 48 C3511 (ruling 226): a second inbox source whose path is a link loop (``gamma -> gamma``)
    is kept as the link by load_config, and the walk's symlink branch gave it ``source root is a symlink:
    ...; configure the canonical path`` while loop's note said ``is not a folder`` with the person's remedy.
    The walk follows the link under its time limit, finds no folder, and gives the same not-a-folder alarm
    and remedy as a file there, its full path kept, so the sync and the note agree."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None
    drop = tmp_path / "zz" / "inbox"
    drop.mkdir(parents=True)
    cfg = config.config_path
    cfg.write_text(cfg.read_text(encoding="utf-8") + inbox_source_table("zz-drop", drop), encoding="utf-8")
    assert run_cycle(load_config(cfg), mode=None).exit_code == 0
    drop.rename(tmp_path / "drop-moved")  # moved aside, never removed
    assert _put_entry(drop, entry) == []
    with _bounded(60):
        config = load_config(cfg)
        on = config.source("zz-drop")
        report = run_cycle(config, mode=None)
        step = loop.next_step(config)
    assert on.path == drop, "the loop is kept as the link"
    [src] = [r for r in report.sources if r.source_id == "zz-drop"]
    assert src.alarms == (
        f"source root is not a folder: {on.path} (walk skipped; nothing is deleted; no later sync lists "
        "it until a folder is back at that name or its path is fixed: the note that begins the inbox "
        f"(zz-drop) is not a folder says how, and `{BIN} status` prints it too)",
    ), src.alarms
    assert any(n.startswith("the inbox (zz-drop) is not a folder: ") for n in step.notes), step.notes
    for text in (*src.alarms, *step.notes):
        assert "is a symlink" not in text and "Too many levels" not in text, text


@pytest.mark.parametrize("entry", sorted(_ENTRY_KINDS))
def test_a_kept_inbox_linked_to_a_real_folder_is_shown_by_its_typed_path_c3217(
    tmp_path: Path, entry: str
) -> None:
    """B13 round 47 C3217 (ruling 210): with the kept inbox a link to a real folder, inbox_state said
    ``live ~/agent-context/inbox`` while doctor's listable row and AGENTS.md named the link's target (the
    stored, canonical path). Over every kind of entry each reader returns and raises nothing; a folder or a
    link to one is named as typed by doctor's row, live_inbox and the root guide, every check keeping the
    resolved root."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = _put_entry(kept, entry)
    try:
        if locked and os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        with _bounded(60):
            config = load_config(config.config_path)
            on = config.source(box.id)
            sentinel = dataclasses.replace(on, sentinel="README.txt")  # its row spelled as typed too (review)
            rows = doctor._check_local_source(config, sentinel, Path(sys.executable))
            live = live_inbox(config)
            words = inbox_state(config)[1]
            assert run_cycle(config, mode=None).exit_code == 0
        guide = (config.docs_repo / "AGENTS.md").read_text(encoding="utf-8")
    finally:
        for folder in locked:
            folder.chmod(0o700)
    listable = next(r for r in rows if r.name == f"source.{box.id}.listable")
    if _READ_KINDS[entry] == INBOX_ENTRY_FOLDER:
        assert words == f"live {kept}", words
        assert listable.detail.startswith(doctor.list_spelling(kept)), listable.detail
        assert live == kept, live
        assert f"`{publish._display_path(kept)}`" in guide, guide
        row = next(r for r in rows if r.name == f"source.{box.id}.sentinel")
        assert row.detail.startswith(doctor.list_spelling(kept / "README.txt")), row
    else:
        assert live != kept, live
    if _READ_KINDS[entry] != INBOX_ENTRY_UNREAD:  # the person's grant names the real folder (C3113)
        for text in (listable.detail, guide, str(live), *(r.detail for r in rows)):
            assert "contoso-" not in text, text
        for row in rows:  # a fix may name the real folder a grant reaches, never in a restore
            assert not (row.fix or "").startswith("restore ") or "contoso-" not in row.fix, row


@pytest.mark.parametrize("entry", sorted(_ENTRY_KINDS))
def test_doctor_checks_no_sentinel_or_volume_under_a_kept_inbox_that_is_not_a_folder_c3313(
    tmp_path: Path, entry: str
) -> None:
    """B13 round 47 C3313 with C3253 and C3256 (ruling 210): over a file or a link to a file at the kept inbox
    doctor printed a volume UUID, and a configured sentinel was probed under the link's target. Over every
    kind of entry the rows return and raise nothing; one that is not a folder gets ``<inbox>/<sentinel> not
    checked: <inbox> is not a folder`` and ``volume UUID not checked: <inbox> is not a folder``, spelled from
    the typed path; a folder or a link to one keeps both probes, and so does an ordinary source on a file."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = _put_entry(kept, entry)
    try:
        if locked and os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        with _bounded(30):
            config = load_config(config.config_path)
            on = dataclasses.replace(config.source(box.id), sentinel="README.txt")
            rows = {r.name: r for r in doctor._check_local_source(config, on, Path(sys.executable))}
            plain = doctor._check_local_source(
                config, dataclasses.replace(on, kind=SourceKind.LOCAL), Path(sys.executable)
            )
    finally:
        for folder in locked:
            folder.chmod(0o700)
    sentinel, volume = rows[f"source.{box.id}.sentinel"], rows[f"source.{box.id}.volume"]
    if _ENTRY_KINDS[entry] == INBOX_ENTRY_NOT_A_FOLDER:
        assert sentinel.ok and sentinel.detail == (
            f"{doctor.list_spelling(kept / 'README.txt')} not checked: {doctor.list_spelling(kept)} is not a "
            "folder; the listable line above says what to do"
        ), sentinel
        # an [ok] pointer at the listable line (B13 round 48 C3515, ruling 226)
        assert volume.detail == (
            f"volume UUID not checked: {doctor.list_spelling(kept)} is not a folder; the listable line above "
            "says what to do"
        ), volume.detail
        assert volume.ok and volume.fix is None, volume
        for row in rows.values():
            assert "contoso-" not in row.detail + (row.fix or ""), row
    else:
        assert "is not a folder" not in sentinel.detail + volume.detail, (sentinel, volume)
    if entry in ("folder", "link-to-folder"):  # both probes as before
        assert not sentinel.ok and "README.txt is missing" in sentinel.detail, sentinel
        assert volume.ok and volume.detail.startswith("volume UUID "), volume
    if entry == "file":  # an ordinary source on a file keeps its own rows and probes
        details = [r.detail for r in plain]
        assert any(d.endswith("is not a directory") for d in details), details
        assert not any("not checked" in d for d in details), details


@pytest.mark.parametrize("entry", sorted(_ENTRY_KINDS))
def test_the_inbox_heartbeat_warn_points_at_the_listable_row_when_not_a_folder_c3218(
    tmp_path: Path, entry: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 47 C3218 (ruling 210): with the kept inbox not a folder, every pass is incomplete, and after
    3 the heartbeat warn's fix said ``sync -v; a full pass that lists all of inbox clears this`` (install.sh's
    note, that its own sync is that walk), which no sync can do. Over every kind of entry the check returns
    and raises nothing; one that is not a folder keeps ``deletions held`` and its fix names
    ``source.<id>.listable``, on status's path and install's alike, and below 3 passes the ok line points
    there in place of ``a warn after 3``; so does an entry it cannot read, with its own ``until``."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = _put_entry(kept, entry)
    name = f"heartbeat.{box.id}"
    pointer = f"source.{box.id}.listable says what to do: no sync lists {box.id} until it is a folder again"
    try:
        if locked and os.access(locked[0], os.X_OK):
            pytest.skip("this account searches a mode-0 folder")
        with _bounded(90):
            config = load_config(config.config_path)
            assert run_cycle(config, mode=None).exit_code == 0
            first = {r.name: r for r in doctor._check_heartbeat(config)}[name]
            for _ in range(2):
                assert run_cycle(config, mode=None).exit_code == 0
            rows = [
                {r.name: r for r in doctor._check_heartbeat(config)}[name],
                {r.name: r for r in doctor._check_heartbeat(config, loop_checks=(name,))}[name],
            ]
            monkeypatch.setenv(doctor.NO_NEXT_HINT_ENV, "1")
            rows.append({r.name: r for r in doctor._check_heartbeat(config, loop_checks=())}[name])
    finally:
        for folder in locked:
            folder.chmod(0o700)
    if _READ_KINDS[entry] == INBOX_ENTRY_UNREAD:  # its own "until", never sync -v or the note (review)
        pointer = (
            f"source.{box.id}.listable says what to do: no sync lists {box.id} until this account can read it"
        )
    elif _READ_KINDS[entry] != INBOX_ENTRY_NOT_A_FOLDER:
        for row in (first, *rows):
            assert "listable says what to do" not in row.detail + (row.fix or ""), row
        return
    assert first.ok and first.detail.endswith(f"deletions held; {pointer}"), first
    assert "a warn after" not in first.detail, first
    for row in rows:
        assert not row.ok and row.severity is Severity.WARN and "deletions held" in row.detail, row
        assert row.fix == pointer and row.note is None, row
        assert "sync -v" not in row.fix and "(" not in row.fix, row


def test_live_inbox_bounds_its_canonical_walk_too_c3311(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 47 C3311 (the review's find): live_inbox bounded inbox_entry but ran canonical_source_root
    first, whose lstat of the link's target a privacy prompt may hold as well, so the guide still held the
    sync. Both reads run together under the listings' time limit; past it no inbox is named."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")
    (tmp_path / "contoso-held").mkdir()
    kept.symlink_to(tmp_path / "contoso-held")
    config = load_config(config.config_path)
    assert config_module.live_inbox(config) == kept  # a link to a real folder, named as typed (C3217)
    real = os.stat
    release = threading.Event()

    def held(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if os.fspath(path).endswith("contoso-held"):  # the target's lstat and stat, held by a prompt
            release.wait(20)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(arm_local, "LISTING_TIMEOUT_S", 1.0)
    monkeypatch.setattr(os, "stat", held)
    try:
        with _bounded(60):
            began = time.monotonic()
            assert config_module.live_inbox(config) is None
            took = time.monotonic() - began
    finally:
        release.set()
        monkeypatch.setattr(os, "stat", real)
    assert took < 10, took  # never the held stat's 20 s


def test_one_status_waits_one_limit_for_a_held_kept_inbox_read_c3414(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B13 round 48 C3414 with C3442 (ruling 225): C3311's limit reached inbox_state and live_inbox, while
    status_line and doctor's listable and heartbeat rows read the kept entry with none, one stat each per
    reader, so one ``status`` waited the held stat out again and again. Every reader takes
    config.kept_inbox_read: the entry is read under the limit, a timeout kept as unread for the process, so
    the held stat is met once, status returns in about one limit, the loop line reads ``inbox ?`` with no
    WARNING, and the listable row never says the folder is missing or not a folder."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and run_cycle(config, mode=None).exit_code == 0
    kept = config.docs_repo.parent / "inbox"
    kept.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    (tmp_path / "contoso-held").mkdir()
    kept.symlink_to(tmp_path / "contoso-held")
    config = load_config(config.config_path)
    config_module.forget_kept_inbox_reads()  # the link is new: no answer read before it is kept
    real = os.stat
    calls: list[str] = []
    release = threading.Event()

    def held(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        # the stat that follows the kept link, held by a privacy prompt; the link's own lstat is not
        if os.fspath(path) == str(kept) and kwargs.get("follow_symlinks", True):
            calls.append(os.fspath(path))
            release.wait(20)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(arm_local, "LISTING_TIMEOUT_S", 1.0)
    monkeypatch.setattr(os, "stat", held)
    capsys.readouterr()
    try:
        with _bounded(150), caplog.at_level(logging.WARNING, logger="agentsync"):
            began = time.monotonic()
            cli.main(["status", "--config", str(config.config_path)])
            took = time.monotonic() - began
    finally:
        release.set()
        monkeypatch.setattr(os, "stat", real)
    out = capsys.readouterr().out
    assert took < 8, (took, len(calls))  # about one limit, never one per reader
    assert len(calls) == 1, calls  # the kept entry is met once for every reader
    assert " · inbox ? · " in out, out
    assert "inbox state: not read (timed out)" in out, out
    assert "cannot read inbox" not in caplog.text, caplog.text
    listable = [ln for ln in out.splitlines() if f"source.{box.id}.listable" in ln]
    assert listable, out
    assert not any("not a folder" in ln or "does not exist" in ln for ln in listable), listable


def test_an_empty_draft_over_an_empty_mirror_is_rule_4_beside_topic_pages_c2707(tmp_path: Path) -> None:
    """B13 round 44 C2707 (ruling 181): with a hand-written topic page, an empty draft over a mirror with no
    converted page skipped rule 4 (``not pages``) and reached rule 5, which pointed at WAITING ON YOU lines
    docs_waits had dropped. One _draft_suppressed serves both, so rule 4 takes the empty draft whether or not
    topic pages exist, and rule 5 runs only once docs_waits returned its line."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    _hand_written(config, 1)
    root_eval = config.docs_repo / "_eval"
    _write(root_eval / "questions.md", "status: draft\n")
    _write(root_eval / "answers.md", "status: draft\n")
    assert loop.docs_waits(config) == []
    step = loop.next_step(config)
    assert step.rule == 4 and _lines(config) == [_nothing_to_draft(config, _EMPTY_WHY)], _lines(config)
    _eval(config, "draft", "draft")  # a draft holding a question: its wait, then rule 5
    step = loop.next_step(config)
    assert step.rule == 5 and len(step.waits) == 1 and step.waits[0].startswith("the baseline questions"), (
        step
    )


def test_only_online_files_say_they_wait_for_a_download_c2424(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2424's second case: every file online-only and deferred, the step says they wait for a download."""
    online = {(folder / NOTE_NAME).stat().st_ino}
    real_dataless = materialise.is_dataless

    def fake(st: os.stat_result) -> bool:  # mocked SF_DATALESS: no File Provider in a test
        return st.st_ino in online or real_dataless(st)

    monkeypatch.setattr(materialise, "is_dataless", fake)
    monkeypatch.setattr(arm_local, "is_dataless", fake)
    config = _setup(tmp_path, local_source_table("work", folder))
    assert run_cycle(config, mode=None, budget_bytes=0).exit_code == 0
    step = loop.next_step(config)
    why = "1 online-only file waits for a later sync to download it"
    assert step.rule == 4 and _lines(config)[0] == _nothing_to_draft(config, why), _lines(config)


def test_a_file_in_the_inbox_is_enough_to_draft_c2424(tmp_path: Path) -> None:
    """C2424's control: an empty synced folder and one file saved by hand to the inbox is a mirror to draft
    from, so rule 4 asks for the draft."""
    root = tmp_path / "Contoso Gamma"
    (root / "Gamma Empty").mkdir(parents=True)
    config = _synced(tmp_path, root)
    config, box = ensure_inbox(config.config_path)
    assert box is not None and box.path is not None
    (box.path / NOTE_NAME).write_text("The purchase order is approved.\n", encoding="utf-8")
    assert run_cycle(config, mode=None).exit_code == 0
    assert _lines(config)[0] == (
        f"NEXT: draft the baseline questions: follow step 1 (Draft) of {BASELINE}, then run `{BIN} sync`"
    )


# ---- the one-time re-read: a note that says "sync again" while a sync reads more --------------------------

REREAD_TAIL = (
    "still to be read again, once, for what this build's converters have gained (each sync reads about 2 "
    "minutes' worth); it does not block the next step"
)
STUCK_TAIL = (
    "wait to be read again, and the last sync read none of them (a converter or on-device OCR that cannot "
    "run, or a folder that could not be listed): another sync does not clear it; it does not block the next "
    "step"
)
CROWDED_TAIL = (
    "wait to be read again, and the last sync read none of them: new and changed files took its OCR time, "
    "more files joined, and more downloads wait. They are read once a sync has OCR time left; it does not "
    "block the next step"
)


def _reread(
    config: Config, *, done: bool, run: dict[str, int] | None, reading: str | None = None, sid: str = "work"
) -> list[str]:
    """Store a re-read record for ``sid`` as a cycle does, and a run that says what it looked for with
    the counts ``run`` (None: no later run); return the loop's note lines."""
    record: dict[str, object] = {"done": done, "for": "ab" * 32, "tried": []}
    if reading is not None:
        record["reading"] = reading
    with Manifest(config.state_paths.db) as manifest:
        manifest.set_meta(f"reread:{sid}", json.dumps([record]))
        if run is not None:
            run_id = manifest.begin_run(CycleMode.POLL, host="mac", pid=1)
            manifest.finish_run(run_id, status="ok", commit_sha=None, counts={"reread_for": 7, **run})
    step = loop.next_step(config)
    assert step.rule == 4, "a re-read that is not finished is a note: it never holds a rule"
    return [line for line in _lines(config) if line.startswith("note: ")]


def _pass_without_a_look(config: Config, sid: str, *, held: bool) -> list[str]:
    """Record a sync that did not get to the files of ``sid``, as a cycle does: macOS held its listing
    (``held``), or the source failed.  Such a run says nothing about a re-read; return the note lines."""
    with Manifest(config.state_paths.db) as manifest:
        run_id = manifest.begin_run(CycleMode.POLL, host="mac", pid=1)
        manifest.record_source_pass(
            run_id,
            sid,
            pass_kind=PassKind.FULL,
            enumeration_complete=False,
            cursor_reset=False,
            counts={},
            skipped_reason=LISTING_HELD + "click Allow on the macOS prompt" if held else None,
            error=None if held else "OSError: the folder is gone",
        )
        manifest.finish_run(
            run_id, status="ok" if held else "partial", commit_sha=None, counts={"converted": 0}
        )
    return [line for line in _lines(config) if line.startswith("note: ")]


def test_an_unfinished_re_read_is_a_sync_again_note_with_the_count_the_last_sync_left(
    tmp_path: Path, folder: Path
) -> None:
    """Files converted before something this build's converters have are read again over several syncs
    (two minutes' worth each).  While one is left and the last sync read some, the note starts "sync
    again:" and gives the count that sync left.  The setup prompt runs sync again while it does."""
    config = _synced(tmp_path, folder)
    assert not [line for line in _lines(config) if line.startswith("note: ")], "nothing to read again"
    said = f"note: {loop.SYNC_AGAIN}37 files in work are {REREAD_TAIL}"
    assert _reread(config, done=False, run={"reread": 12, "reread_left": 37}) == [said]
    assert said.startswith("note: sync again: 37 files in work are still to be read again")
    # The cycle's OCR time ran out before a file was read again: the next sync has it for them.
    assert _reread(config, done=False, run={"ocr_over": 1, "reread_left": 37}) == [said]
    assert _reread(config, done=True, run={"reread": 37}) == [], "finished: no note"


def test_a_re_read_that_downloads_keep_out_of_the_ocr_time_does_not_say_sync_again(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each sync downloads up to its budget, and new files have the OCR time first.  While they use all
    of it, no file is read again, and the ones converted past it join the count.  "Used up its OCR time"
    is then no progress: the count rises, and the next sync downloads more.  The note says so, and an
    agent that syncs while the note says "sync again" stops, instead of downloading for twelve syncs that
    read nothing.  A sync that read a file, or one that left no more than the sync before, says "sync
    again" as before; so does a count that rose with nothing left to download, which the next sync reads."""
    (folder / "small.txt").write_text("small\n", encoding="utf-8")
    online = {(folder / "small.txt").stat().st_ino}
    real = materialise.is_dataless

    def fake(st: os.stat_result) -> bool:  # mocked SF_DATALESS: no File Provider in a test
        return st.st_ino in online or real(st)

    monkeypatch.setattr(materialise, "is_dataless", fake)
    monkeypatch.setattr(arm_local, "is_dataless", fake)
    config = _setup(tmp_path, local_source_table("work", folder))
    assert run_cycle(config, mode=None, budget_bytes=0).exit_code == 0

    def said(run: dict[str, int]) -> list[str]:
        return [note for note in _reread(config, done=False, run=run) if "read again" in note]

    waits = "note: 1 online-only file in work waits for a later sync's download budget"
    assert any(line.startswith(waits) for line in _lines(config)), "a later sync has a file to download"
    again = f"note: {loop.SYNC_AGAIN}%d files in work are {REREAD_TAIL}"
    with Manifest(config.state_paths.db) as manifest:
        manifest._db.execute("UPDATE runs SET counts_json = '{}'")  # as if no run had looked before
    assert said({"ocr_over": 1, "reread_left": 5}) == [again % 5], "the first look: nothing to hold it to"
    for left in (6, 7, 8):
        crowded = f"note: {left} files in work {CROWDED_TAIL}"
        assert said({"ocr_over": 1, "reread_left": left}) == [crowded]
        assert loop.SYNC_AGAIN not in crowded and "another sync does not clear it" not in crowded
    assert said({"ocr_over": 1, "reread_left": 8}) == [again % 8], "no more joined"
    assert said({"ocr_over": 1, "reread": 2, "reread_left": 9}) == [again % 9], (
        "it read two: more joined than were read, and the next sync reads on"
    )
    assert said({"reread_left": 12}) == [f"note: 12 files in work {STUCK_TAIL}"], (
        "OCR time left and nothing read: that is not new files"
    )
    assert said({"ocr_over": 1, "reread_left": 13}) == [f"note: 13 files in work {CROWDED_TAIL}"]
    online.clear()
    assert run_cycle(config, mode=None).exit_code == 0, "the last file is downloaded"
    assert not any(line.startswith(waits) for line in _lines(config))
    assert said({"ocr_over": 1, "reread_left": 14}) == [again % 14], "the next sync brings no new file"


def test_a_re_read_the_last_sync_read_nothing_of_does_not_say_sync_again(
    tmp_path: Path, folder: Path
) -> None:
    """A sync that read none of the files left, with time to spare, was stopped by something another sync
    does not clear: pandoc cannot be run, the OCR helper stopped working, a folder is not listed.  The note
    then gives the count and does not say "sync again", so a loop on that note ends."""
    config = _synced(tmp_path, folder)
    stuck = f"note: 37 files in work {STUCK_TAIL}"
    assert _reread(config, done=False, run={"reread_left": 37}) == [stuck]
    assert _reread(config, done=False, run={"reread": 3, "reread_left": 37, "ocr_down": 1}) == [stuck]
    assert loop.SYNC_AGAIN not in stuck


@pytest.mark.parametrize("held", [True, False], ids=["listing held", "source failed"])
def test_a_sync_that_did_not_get_to_the_source_ends_the_sync_again_note(
    tmp_path: Path, folder: Path, held: bool
) -> None:
    """A sync reaches a source's re-read only after it listed the folder and did the source's own work.
    When macOS holds the listing for a privacy prompt, or the source fails, the run says nothing about a
    re-read, and the note went by the last run that did: "sync again: 37 file(s)" stood for as long as
    the prompt was unanswered, and an agent that follows the note ran every sync it was allowed.  The
    note now goes by the source's newest pass: skipped or failed, it does not say "sync again"."""
    config = _synced(tmp_path, folder)
    assert _reread(config, done=False, run={"reread": 12, "reread_left": 37}) == [
        f"note: {loop.SYNC_AGAIN}37 files in work are {REREAD_TAIL}"
    ]
    for _ in range(12):
        assert _pass_without_a_look(config, "work", held=held) == [f"note: file(s) in work {STUCK_TAIL}"], (
            "no count: no sync has counted them since"
        )
    # The prompt is answered (or the source reads again): the next sync looks, and the note is its own.
    with Manifest(config.state_paths.db) as manifest:
        run_id = manifest.begin_run(CycleMode.POLL, host="mac", pid=1)
        manifest.record_source_pass(
            run_id, "work", pass_kind=PassKind.FULL, enumeration_complete=True, cursor_reset=False, counts={}
        )
        manifest.finish_run(
            run_id, status="ok", commit_sha=None, counts={"reread_for": 7, "reread": 9, "reread_left": 28}
        )
    assert [line for line in _lines(config) if line.startswith("note: ")] == [
        f"note: {loop.SYNC_AGAIN}28 files in work are {REREAD_TAIL}"
    ]


def test_a_re_read_with_no_count_yet_says_sync_again_once(tmp_path: Path, folder: Path) -> None:
    """A record that is not finished and no count to go with it: a file joined after the last sync looked
    (converted past the OCR time by a later step), a cycle died while it read one, or no run of this build
    has looked yet.  One more sync counts them, so the note says "sync again" without a number."""
    config = _synced(tmp_path, folder)
    unknown = f"note: {loop.SYNC_AGAIN}file(s) in work are {REREAD_TAIL}"
    assert _reread(config, done=False, run={}) == [unknown]
    assert _reread(config, done=True, run={}, reading="0123") == [unknown], "a cycle died in that read"
    with Manifest(config.state_paths.db) as manifest:
        manifest._db.execute("UPDATE runs SET counts_json = '{}'")
    assert _reread(config, done=False, run=None) == [unknown], "no run says what it looked for"


def test_the_re_read_note_names_every_source_that_is_not_finished(tmp_path: Path, folder: Path) -> None:
    other = tmp_path / "Archive"
    other.mkdir()
    (other / "Old Note.txt").write_text("An older note.\n", encoding="utf-8")
    config = _synced(tmp_path, folder, local_source_table("archive", other))
    _reread(config, done=False, run=None, sid="archive")
    assert _reread(config, done=False, run={"reread": 5, "reread_left": 9}) == [
        f"note: {loop.SYNC_AGAIN}9 files in archive, work are {REREAD_TAIL}"
    ]
    # One of the two was not reached by the last sync: the count is the other's, and each has its note.
    assert _pass_without_a_look(config, "archive", held=True) == [
        f"note: {loop.SYNC_AGAIN}9 files in work are {REREAD_TAIL}",
        f"note: file(s) in archive {STUCK_TAIL}",
    ]


# ---- the operator's waits ---------------------------------------------------------------------------------


def test_waits_breaker_and_queued_purges(tmp_path: Path, folder: Path) -> None:
    config = _synced(tmp_path, folder)
    now = datetime.now(UTC)
    with Manifest(config.state_paths.db) as manifest:
        manifest.trip_breaker(
            "work",
            candidates=3,
            tripped_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            until=(now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    selector = governance.PurgeSelector(source_id="work", path_glob="*")
    assert governance.enqueue_purge(config.state_paths.root, selector, governance.PurgeReason.OPERATOR)
    assert _lines(config) == [
        f"NEXT: draft the baseline questions: follow step 1 (Draft) of {BASELINE}, then run `{BIN} sync`",
        f"WAITING ON YOU: 1 queued purge: preview with `{BIN} purge --queue --dry-run` (writes nothing) "
        f"before you run `{BIN} purge --queue` (rewrites history)",
        "WAITING ON YOU: the deletion breaker tripped on work (3 files gone): if they really were deleted, "
        f"run `{BIN} accept-deletions work`",
    ]


def test_next_lines_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller's exit status never depends on the hint: an unreadable state is a logged warning, no line."""
    config = _setup(tmp_path)

    def boom(_config: Config, **_kw: object) -> loop.NextStep:
        raise OSError("disk gone")

    monkeypatch.setattr(loop, "next_step", boom)
    assert loop.next_lines(config) == []


# ---- recordings: a wait or a note, never rule 3 (spec S0 rules 3 and 6) -----------------------------------

DRAFT_STEP = f"NEXT: draft the baseline questions: follow step 1 (Draft) of {BASELINE}, then run `{BIN} sync`"
FINDER_NOTE_TAIL = (
    "could not be downloaded by agentsync: in Finder choose Always Keep on This Device on their folder, or "
    "Download Now on a file; the next background sync reads them; they do not block the next step"
)
# B13 round 15 S65: one recording's note says "its", "it" and "it does"
FINDER_NOTE_TAIL_ONE = (
    "could not be downloaded by agentsync: in Finder choose Always Keep on This Device on its folder, or "
    "Download Now on a file; the next background sync reads it; it does not block the next step"
)


def _recordings(tmp_path: Path, folder: Path, *names: str) -> tuple[Config, dict[str, str]]:
    """A synced folder holding ``names`` (made-up bytes) beside the note; their stable ids by name."""
    for name in names:
        (folder / name).write_bytes(b"\x00\x00\x00\x18ftypmp42 not a real recording")
    config = _synced(tmp_path, folder)
    with Manifest(config.state_paths.db) as manifest:
        ids = {r.rel_path: r.stable_id for r in manifest.iter_items("work") if r.rel_path in names}
    assert sorted(ids) == sorted(names)
    return config, ids


def _waiting(config: Config, sid: str, progress: str | None) -> None:
    """Mark ``sid`` as the recording pass leaves a local recording it has not finished reading."""
    with Manifest(config.state_paths.db) as manifest:
        manifest.set_verdict("work", sid, Verdict.DEFERRED)
        manifest.set_state("work", sid, RowState.LIVE, RECORDING_WAITS)
        if progress is not None:
            manifest.set_meta(f"{loop.RECORDING_PROGRESS_META}work:{sid}", progress)


def _refused(config: Config, sid: str, size: int) -> None:
    """Mark ``sid`` as an online-only file whose download failed (errno 89, a refusal or the deadline)."""
    with Manifest(config.state_paths.db) as manifest:
        manifest.set_verdict("work", sid, Verdict.DEFERRED)
        manifest.set_state("work", sid, RowState.DATALESS, HYDRATION_REFUSED)
    conn = sqlite3.connect(config.state_paths.db)
    try:
        conn.execute("UPDATE items SET size = ? WHERE source_id = 'work' AND stable_id = ?", (size, sid))
        conn.commit()
    finally:
        conn.close()


def _install_background_job(config: Config) -> None:
    """What ``loop`` reads to know a background job is installed: the poll job's plist (never launchctl)."""
    agents = Path.home() / "Library" / "LaunchAgents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / f"{config.launchd_label_prefix}.poll.plist").write_bytes(b"<plist/>")


def _commands(line: str) -> list[str]:
    """The ``agentsync`` commands a line names in backticks, from ``agentsync`` on."""
    return [
        "agentsync " + span.split("agentsync ", 1)[1]
        for span in re.findall(r"`([^`]+)`", line)
        if "agentsync " in span
    ]


def test_the_waiting_note_says_n_of_m_minutes(tmp_path: Path, folder: Path) -> None:
    """The minutes are the waiting rows' progress, summed, then floored: 35 of 127. A row with no length yet
    makes it "of at least"; with no length at all the note has no minutes."""
    config, ids = _recordings(tmp_path, folder, "standup.mp4", "review.mov", "demo.m4v")
    _install_background_job(config)
    _waiting(config, ids["standup.mp4"], "2100000 3600000")  # 35 of 60 minutes
    _waiting(config, ids["review.mov"], "59999 4020000")  # 0 of 67 minutes
    note = (
        "note: 2 recordings in work are still being read ({}); each background sync reads more; they do "
        "not block the next step"
    )
    assert _lines(config) == [DRAFT_STEP, note.format("35 of 127 minutes")]
    _waiting(config, ids["demo.m4v"], None)
    assert _lines(config) == [DRAFT_STEP, note.format("35 of at least 127 minutes").replace("2 rec", "3 rec")]
    for sid in ids.values():
        _waiting(config, sid, "")
    assert _lines(config) == [DRAFT_STEP, note.replace(" ({})", "").replace("2 rec", "3 rec")]


def test_a_recording_that_waits_is_a_wait_or_a_note_never_rule_three(tmp_path: Path, folder: Path) -> None:
    """With no background job a waiting recording is a WAITING line naming the two runs that read one; once a
    job is installed it is a note. Either way the loop goes on to rule 4, never rule 3."""
    config, ids = _recordings(tmp_path, folder, "standup.mp4")
    _waiting(config, ids["standup.mp4"], "600000 3600000")
    step = loop.next_step(config)
    assert step.rule == 4
    (wait,) = step.waits
    assert wait == (
        "1 recording in work waits to be read (10 of 60 minutes), and no background sync is installed to "
        "read it (an interactive sync reads no recording): run "
        f"`{loop.INSTALL_SH} --confirm-install-agent`, or `{BIN} materialise <file>` for one recording; it "
        "does not block the next step"
    )
    assert step.notes == ()
    for command in _commands(wait):
        _assert_fix_parses(command)
    assert _commands(wait) == ["agentsync materialise <file>"]
    _install_background_job(config)
    step = loop.next_step(config)
    assert (step.rule, step.waits) == (4, ())
    assert step.notes == (
        "1 recording in work is still being read (10 of 60 minutes); each background sync reads more; "
        "it does not block the next step",
    )


def test_the_finder_note_counts_the_refused_recordings_and_their_size(tmp_path: Path, folder: Path) -> None:
    """Online-only recordings agentsync could not download are one counted note with their size in GB, one
    decimal: never a WAITING line and never rule 3."""
    config, ids = _recordings(tmp_path, folder, "standup.mp4", "review.mov")
    _refused(config, ids["standup.mp4"], 1_234_000_000)
    _refused(config, ids["review.mov"], 400_000_000)
    step = loop.next_step(config)
    assert (step.rule, step.waits) == (4, ())
    assert step.lines() == [
        DRAFT_STEP,
        f"note: 2 online-only recordings in work (1.6 GB) {FINDER_NOTE_TAIL}",
    ]


def test_a_document_refused_beside_a_recording_keeps_its_own_wait(tmp_path: Path, folder: Path) -> None:
    """A refused document stays the operator's wait (another sync does not fetch it); the refused recording
    beside it is the Finder note, counted apart."""
    config, ids = _recordings(tmp_path, folder, "standup.mp4")
    with Manifest(config.state_paths.db) as manifest:
        (doc,) = [r.stable_id for r in manifest.iter_items("work") if r.rel_path == NOTE_NAME]
    _refused(config, ids["standup.mp4"], 466_600_000)
    _refused(config, doc, 120)
    assert _lines(config) == [
        DRAFT_STEP,
        "WAITING ON YOU: 1 online-only file in work could not be downloaded (macOS refused): in Finder, "
        f"choose Download Now (or Always Keep on This Device) on its folder, then run `{BIN} sync`",
        f"note: 1 online-only recording in work (0.5 GB) {FINDER_NOTE_TAIL_ONE}",
    ]


def test_an_online_only_recording_is_never_over_the_document_budget(tmp_path: Path, folder: Path) -> None:
    """A recording downloads under an allowance of its own (spec S0 rule 3), so one larger than the source's
    max_materialise_bytes is no `materialise --budget` wait: it waits for a later sync, as any online file
    does."""
    config, ids = _recordings(tmp_path, folder, "standup.mp4")
    with Manifest(config.state_paths.db) as manifest:
        manifest.set_verdict("work", ids["standup.mp4"], Verdict.DEFERRED)
        manifest.set_state("work", ids["standup.mp4"], RowState.DATALESS, None)
    conn = sqlite3.connect(config.state_paths.db)
    try:
        conn.execute("UPDATE items SET size = ? WHERE stable_id = ?", (3_000_000_000, ids["standup.mp4"]))
        conn.commit()
    finally:
        conn.close()
    assert _lines(config) == [
        DRAFT_STEP,
        "note: 1 online-only file in work waits for a later sync's download budget; it does not block the "
        "next step",
    ]


def test_the_purge_wait_names_the_preview_before_the_run(tmp_path: Path) -> None:
    """Bring-back D6.h: the wait is built from the queue's length alone, and a run rewrites history. It
    names the dry run first, and both commands are ones the CLI parses."""
    config = _setup(tmp_path)
    selector = governance.PurgeSelector(source_id="work", path_glob="*")
    assert governance.enqueue_purge(config.state_paths.root, selector, governance.PurgeReason.OPERATOR)
    (wait,) = [w for w in loop.next_step(config).waits if "queued purge" in w]
    assert _commands(wait) == ["agentsync purge --queue --dry-run", "agentsync purge --queue"]
    for command in _commands(wait):
        _assert_fix_parses(command)


def test_the_breaker_wait_of_an_incomplete_source_asks_for_a_full_listing_first(
    tmp_path: Path, folder: Path
) -> None:
    config = _synced(tmp_path, folder)
    now = datetime.now(UTC)
    with Manifest(config.state_paths.db) as manifest:
        manifest.trip_breaker(
            "work",
            candidates=3,
            tripped_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            until=(now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        manifest.set_enumeration_complete("work", False, 1)
    lines = _lines(config)
    breaker = [line for line in lines if "deletion breaker" in line]
    assert breaker == [
        "WAITING ON YOU: the deletion breaker tripped on work (3 files gone): if they really were deleted, "
        f"run `{BIN} accept-deletions work` once a sync lists work in full"
    ]


def test_checks_name_the_doctor_check_each_wait_explains(tmp_path: Path, folder: Path) -> None:
    """``NextStep.checks`` (§16.39 N16): the doctor check each wait explains, for the setup report's "yours"
    group; ``lines()`` never prints it. A complete source names none; an empty cloud folder names its
    source's heartbeat, a queued purge the purge queue; an excluded folder (no wait until the next sync)
    names nothing."""
    config = _synced(tmp_path, folder)
    assert loop.next_step(config, count_queue=False).checks == ()
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(Path.home() / "agent-context", local_source_table("work", root))
    run_cycle(config, mode=None)
    step = loop.next_step(config, count_queue=False)
    assert step.checks == ("heartbeat.work",)
    assert not any("heartbeat" in ln for ln in step.lines())
    selector = governance.PurgeSelector(source_id="work", path_glob="*")
    assert governance.enqueue_purge(config.state_paths.root, selector, governance.PurgeReason.OPERATOR)
    assert loop.next_step(config, count_queue=False).checks == ("governance.purge_queue", "heartbeat.work")
    path = config.config_path
    path.write_text(path.read_text(encoding="utf-8") + 'exclude = ["/Empty/"]\n', encoding="utf-8")
    assert loop.next_step(load_config(path), count_queue=False).checks == ("governance.purge_queue",)


def test_the_baseline_next_names_the_agents_md_that_carries_the_section(tmp_path: Path, folder: Path) -> None:
    """Bring-back 2026-10-06 row 23 (B13 N34): rules 4, 6 and 8 send the agent to the skill's Baseline
    questions section, which an agent that loads no skill (Codex, Copilot) never reads. The docs repo's root
    AGENTS.md carries the same section (``publish.root_guide``), so the NEXT line names that file by its path:
    a bare "AGENTS.md" is the agent's own project's when it runs from another folder."""
    config = _synced(tmp_path, folder)
    [step] = [ln for ln in _lines(config) if ln.startswith("NEXT: ")]
    m = re.search(r"\(also in (\S+)\)", step)
    assert m, step
    guide = Path(m.group(1)).expanduser()
    assert guide == config.docs_repo / "AGENTS.md" and guide.is_file(), guide
    assert skill.BASELINE in guide.read_text(encoding="utf-8"), "the file named carries the section"


_LONG = [f"Client Projects/2026/Contoso Renewal Workstream {c}/Drafts Archive" for c in "ABCDEF"]
"""Six nested folder paths of about 65 characters each, sharing a 37-character start (B13 round 7 H48)."""


def _kept_alarms(config: Config) -> list[str]:
    state_md = config.docs_repo / "_sync" / "STATE.md"
    return [ln for ln in state_md.read_text(encoding="utf-8").splitlines() if ln.startswith("alarm: ")]


def test_state_md_keeps_the_five_long_folder_names_the_empty_folder_wait_points_at(tmp_path: Path) -> None:
    """B13 round 7 H48: the waits send the reader to STATE.md for the folder names, but STATE.md cut each
    alarm at 300 characters: of five names of about 65 characters it kept three, and lost the ``(+1 more``
    tail. An alarm line there now holds what the alarm printed."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    for rel in _LONG:
        (root / rel).mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    run_cycle(config, mode=None)
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert "STATE.md" in wait and not any(rel in wait for rel in _LONG)
    assert any(all(f"'{rel}'" in ln for rel in _LONG[:5]) and "(+1 more" in ln for ln in _kept_alarms(config))


def test_state_md_keeps_the_five_long_folder_names_the_could_not_list_wait_points_at(
    tmp_path: Path, folder: Path
) -> None:
    """B13 round 7 H48: the could-not-list wait makes the same promise as the empty-folder one. Round 10 L48,
    L67: with six folders it said "a folder in work" and that the alarm "names it", while the alarm names five
    and "+1 more"; it now says "one or more folders" and that the alarm names what could not be listed, or
    up to five, and past five how to list the rest."""
    for rel in _LONG:
        _write(folder / rel / "memo.txt", "Memo for Project Alpha.\n")
        (folder / rel).chmod(0)
    try:
        config = _setup(tmp_path, local_source_table("work", folder))
        run_cycle(config, mode=None)
        (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    finally:
        for rel in _LONG:
            (folder / rel).chmod(0o755)
    assert "could not be listed" in wait and "STATE.md" in wait
    assert any(all(f"'{rel}'" in ln for rel in _LONG[:5]) and "(+1 more" in ln for ln in _kept_alarms(config))
    assert wait.startswith("WAITING ON YOU: 6 folders in work could not be listed"), wait
    assert f"which names what could not be listed, {FIVE} (a plain" in wait, wait
    assert "names it" not in wait and "add it to" not in wait, wait


def _mixed_root(empty: int) -> Path:
    """A cloud folder holding ``empty`` empty folders, one note, and a folder ``Zz Locked`` with one file."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    for n in range(1, empty + 1):
        (root / f"Empty {n}").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    _write(root / "Zz Locked" / "memo.txt", "Memo for Project Alpha.\n")
    return root


def test_a_source_with_empty_folders_and_one_it_cannot_list_gets_both_waits(tmp_path: Path) -> None:
    """B13 round 10 L68: five empty cloud folders and one folder the walk cannot read gave only the
    exclude-empty wait; the could-not-be-listed one came only after exclude-empty and another sync. The walk
    now stores the other folders it could not list, and the first sync gives both waits, the missed count
    said once."""
    root = _mixed_root(5)
    config = _setup(tmp_path, local_source_table("work", root))
    (root / "Zz Locked").chmod(0)
    try:
        assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
        waits = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
        assert len(waits) == 2, waits
        assert waits[0].startswith("WAITING ON YOU: 5 empty cloud folders keep the listing of work"), waits
        assert waits[1].startswith("WAITING ON YOU: 1 folder in work could not be listed"), waits
        assert sum("did not list" in w for w in waits) <= 1, waits
        assert loop.next_step(config, count_queue=False).checks == ("heartbeat.work",)
        # B13 round 11 M46, M56: two waits are about work, so the alarm names the one it means by its subject
        (alarm,) = [ln for ln in _kept_alarms(config) if "unknown dir" in ln]
        assert "the WAITING ON YOU line about the empty cloud folders in work" in alarm, alarm
        assert "the WAITING ON YOU line about work" not in alarm, alarm
        # exclude-empty takes the empty folders; the could-not-be-listed wait stays
        assert cli.main(["exclude-empty", "work", "--config", str(config.config_path)]) == cli.EXIT_OK
        # B13 round 11 M58: before another sync too: the folder it could not read is not excluded, so status
        # keeps its wait and its check, and never asks for a sync that would not complete the listing
        step = loop.next_step(load_config(config.config_path), count_queue=False)
        assert step.rule != 3, step
        assert [w for w in step.waits if w.startswith("1 folder in work could not be listed")] == list(
            step.waits
        ) and len(step.waits) == 1, step.waits
        assert step.checks == ("heartbeat.work",)
        assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
        (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
        assert wait.startswith("WAITING ON YOU: 1 folder in work could not be listed"), wait
        # the stored folders are read through the exclude in force, as the empty ones are
        work = next(src for src in config.sources if src.id == "work")
        with Manifest(config.state_paths.db) as manifest:
            assert loop._unlisted_dirs(manifest, work) == ["Zz Locked"]
            gone = dataclasses.replace(work, exclude=(*work.exclude, "/Zz Locked/"))
            assert loop._unlisted_dirs(manifest, gone) == []
    finally:
        (root / "Zz Locked").chmod(0o755)


def test_a_folder_that_held_files_beside_an_empty_one_keeps_the_safe_words(tmp_path: Path) -> None:
    """B13 round 10 L68: a locked folder whose files the mirror holds, beside an empty cloud folder, gets the
    could-not-be-listed wait in its safe form (grant access; an exclude retires the pages), never the plain
    exclude offer, and the missed count is on that line only."""
    root = _mixed_root(0)
    config = _synced(tmp_path, root)
    (root / "Empty 1").mkdir()
    (root / "Zz Locked").chmod(0)
    try:
        run_cycle(config, mode=None)
        waits = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    finally:
        (root / "Zz Locked").chmod(0o755)
    assert len(waits) == 2, waits
    assert waits[0].startswith("WAITING ON YOU: 1 empty cloud folder keeps the listing of work"), waits
    assert "did not list" not in waits[0], waits
    assert "(the safe fix); the last walk of work did not list 1 file the mirror still has" in waits[1]
    assert "add each one to that source's exclude" not in waits[1], waits


def test_a_gone_folder_beside_one_it_cannot_list_puts_the_count_where_it_belongs(tmp_path: Path) -> None:
    """B13 round 11 M57: beside a gone folder (an emptied one whose file the mirror holds), the
    could-not-be-listed line carried the whole missed count with no "in all", and the gone files alone gave
    it the safe words, so a locked folder that holds no mirrored file lost the plain exclude. The line follows
    the folder: holding none, it offers the exclude and the count stays on the gone line ("in all"); holding
    some, it keeps the safe words and says the count in all, the gone files among them."""
    root = _mixed_root(0)
    _write(root / "Was Full" / "old.txt", "An old memo.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    (root / "Zz Locked").chmod(0)  # never listed: the mirror holds nothing under it
    try:
        run_cycle(config, mode=None)
        (root / "Was Full" / "old.txt").unlink()
        run_cycle(config, mode=None)
        waits = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    finally:
        (root / "Zz Locked").chmod(0o755)
    assert len(waits) == 2, waits
    assert waits[0].startswith("WAITING ON YOU: 1 empty cloud folder in work held 1 file"), waits
    assert "add it to that source's exclude" in waits[1] and "did not list" not in waits[1], waits
    # B13 round 16 T39: the one missed file is the gone folder's own, which its line counts: no "in all"
    assert sum(w.count("did not list") for w in waits) == 0, waits
    # the locked folder now holds a mirrored file: the safe words, the count in all
    run_cycle(config, mode=None)
    _write(root / "Was Full" / "old.txt", "An old memo.\n")
    run_cycle(config, mode=None)
    (root / "Was Full" / "old.txt").unlink()
    (root / "Zz Locked").chmod(0)
    try:
        run_cycle(config, mode=None)
        waits = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    finally:
        (root / "Zz Locked").chmod(0o755)
    assert len(waits) == 2, waits
    assert "did not list" not in waits[0], waits
    assert (
        # B13 round 14 Q57: one gone folder holds files: "the empty folder above"; round 15 S44: one file
        # under it, "the one"
        "(the safe fix); in all, the last walk of work did not list 2 files the mirror still has, the one "
        "under the empty folder above among them, and adding such a folder"
    ) in waits[1], waits


@pytest.mark.parametrize("state", ["both missed", "scope root", "partly listed"])
def test_the_in_all_clause_follows_the_files_under_the_gone_folder(tmp_path: Path, state: str) -> None:
    """B13 round 15 S44: the "in all" clause chose "the one under the empty folder above" by the missed count
    alone. A row last listed under an earlier root is not counted (scope root): the one file counted was the
    locked folder's, and the line put it under the gone folder. A folder the walk listed part of (an lstat
    failure on one entry) holds files it did list (partly listed): the one missed is the gone folder's. The
    words follow how many missed files lie under the gone folders."""
    root = _mixed_root(0)
    _write(root / "Was Full" / "old.txt", "An old memo.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    run_cycle(config, mode=None)
    (root / "Was Full" / "old.txt").unlink()
    (root / "Zz Locked").chmod(0)
    try:
        run_cycle(config, mode=None)
    finally:
        (root / "Zz Locked").chmod(0o755)
    db = sqlite3.connect(config.state_paths.db)
    try:
        rows = dict(
            db.execute("SELECT rel_path, last_seen_run FROM items WHERE source_id='work' AND is_dir=0")
        )
        walk = db.execute("SELECT max(run_id) FROM run_sources WHERE source_id='work'").fetchone()[0]
        if state == "scope root":
            db.execute(
                "UPDATE items SET last_seen_run=0 WHERE source_id='work' AND rel_path='Was Full/old.txt'"
            )
            db.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('scope_root:work', ?)",
                (f"{rows['Zz Locked/memo.txt']}:{root}",),
            )
        elif state == "partly listed":
            db.execute(
                "UPDATE items SET last_seen_run=? WHERE source_id='work' AND rel_path='Zz Locked/memo.txt'",
                (walk,),
            )
        db.commit()
    finally:
        db.close()
    [wait] = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU") and "could not be listed" in ln]
    listed = "the last walk of work did not list"
    tail = {
        "both missed": f"in all, {listed} 2 files the mirror still has, the one under the empty folder above "
        "among them, and ",
        "scope root": f"(the safe fix); {listed} 1 file the mirror still has, and ",
        "partly listed": f"in all, {listed} 1 file the mirror still has, the one under the empty folder "
        "above, and ",
    }[state]
    assert tail in wait, wait
    assert (state == "scope root") is ("in all" not in wait), wait


def test_state_md_points_its_waits_at_its_own_sections(tmp_path: Path) -> None:
    """B13 round 8 J33: STATE.md's ## Next printed the wait as the terminal does, "<docs>/_sync/STATE.md keeps
    the alarm line for work", inside STATE.md itself, and the alarm under ## work says its WAITING ON YOU
    line is "at the end of a sync's output", while here that line is above it. In STATE.md the wait names
    the ## work section, and one fixed line after the waits says where both are; the alarm's own stored
    text is not rewritten. The terminal and status keep the STATE.md pointer."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty A").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    config = _setup(tmp_path, local_source_table("work", root))
    assert cli.main(["sync", "--config", str(config.config_path)]) == cli.EXIT_OK
    text = (config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    block = text.split("## Next\n\n", 1)[1].split("\n\n## This run", 1)[0].splitlines()
    (wait,) = [ln for ln in block if ln.startswith(loop.WAIT_PREFIX)]
    assert "the alarm line under ## work below names the folder (a plain " in wait, wait
    assert "STATE.md" not in wait, wait
    assert block[-1] == publish._STATE_WAIT_LEGEND and "## <id> section below" in block[-1]
    # B13 round 9 K38: the legend names the alarm's own words and says which line they mean
    assert f"the WAITING ON YOU line {SYNC_OUTPUT_END} says what to do, that is the line here" in block[-1]
    (alarm,) = [ln for ln in text.split("\n## work\n", 1)[1].splitlines() if ln.startswith("alarm: ")]
    assert "at the end of a sync's output" in alarm, "the stored alarm is left as the sync printed it"
    (terminal,) = [ln for ln in _lines(config) if ln.startswith(loop.WAIT_PREFIX)]
    assert _named(config, "work", "the folder") in terminal
    two = loop._named(config, ["alpha", "beta"], "them", in_state=True)
    assert two == (
        f"the alarm lines under ## alpha and ## beta below name them (a plain `{BIN} sync` prints them too)"
    )


def test_state_md_writes_its_wait_legend_only_when_an_alarm_there_names_the_wait(tmp_path: Path) -> None:
    """B13 round 9 K42: the legend after the waits was written for any wait, so a baseline draft wait, with
    no alarm in the file, still said where alarm lines are and how to read "at the end of a sync's output".
    It is written when an alarm STATE.md holds says that, this run's or one carried from an earlier run."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    other = tmp_path / "plain"
    _write(other / "memo.txt", "A memo from Fabrikam.\n")
    config = _setup(tmp_path, local_source_table("work", root) + local_source_table("plainsrc", other))
    cfg = str(config.config_path)
    state_md = config.docs_repo / "_sync" / "STATE.md"

    def next_block() -> list[str]:
        text = state_md.read_text(encoding="utf-8")
        return text.split("## Next\n\n", 1)[1].split("\n\n## This run", 1)[0].splitlines()

    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    _write(config.docs_repo / "_eval" / "questions.md", "status: draft\n\n1. Question one?\n")
    _write(config.docs_repo / "_eval" / "answers.md", "status: draft\n\n1. Finance.\n")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    block = next_block()
    assert any(ln.startswith(loop.WAIT_PREFIX + "the baseline questions") for ln in block), block
    assert publish._STATE_WAIT_LEGEND not in block
    assert SYNC_OUTPUT_END not in state_md.read_text(encoding="utf-8")
    # an empty cloud folder's alarm, carried for work through a run of plainsrc alone, still gets the legend
    (root / "Empty A").mkdir()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert next_block()[-1] == publish._STATE_WAIT_LEGEND
    assert cli.main(["reconcile", "--source", "plainsrc", "--config", cfg]) == cli.EXIT_OK
    assert "alarm (run " in state_md.read_text(encoding="utf-8").split("\n## work\n", 1)[1]
    assert next_block()[-1] == publish._STATE_WAIT_LEGEND


def test_state_md_keeps_another_sources_alarm_after_a_one_source_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 7 H73: STATE.md is rewritten by every cycle, and a ``reconcile --source`` or
    ``accept-deletions`` of one source dropped the other's alarm, while that source's wait still said
    STATE.md keeps it. A source a run does not select keeps the lines of the last run that did, tagged with
    that run; a run of the source replaces them, and a source taken out of sources.toml loses them."""
    root = Path(os.environ["HOME"]) / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Empty A").mkdir(parents=True)
    _write(root / NOTE_NAME, "The purchase order is approved.\n")
    other = tmp_path / "plain"
    _write(other / "memo.txt", "A memo from Fabrikam.\n")
    config = _setup(tmp_path, local_source_table("work", root) + local_source_table("plainsrc", other))
    cfg = str(config.config_path)
    state_md = config.docs_repo / "_sync" / "STATE.md"

    def work_lines() -> list[str]:
        text = state_md.read_text(encoding="utf-8")
        block = text.split("\n## work\n", 1)[1].split("\n## ", 1)[0]
        return [ln for ln in block.splitlines() if ln.startswith(("alarm", "error"))]

    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    (first,) = work_lines()
    assert first.startswith("alarm: ") and "'Empty A'" in first
    found = re.search(r"^run: (\d+) ", state_md.read_text(encoding="utf-8"), re.M)
    assert found is not None
    run = int(found.group(1))
    for argv in (["reconcile", "--source", "plainsrc"], ["accept-deletions", "plainsrc"]):
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_OK
        assert work_lines() == [first.replace("alarm: ", f"alarm (run {run}): ", 1)], argv
    (wait,) = [ln for ln in _lines(config) if ln.startswith("WAITING ON YOU")]
    assert "STATE.md keeps the alarm line for work" in wait
    assert cli.main(["reconcile", "--source", "work", "--config", cfg]) == cli.EXIT_OK
    assert work_lines() == [first], "a run of the source shows its own lines, untagged"
    # a cycle that fails before it reaches a source keeps that source's stored lines (no wipe)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cycle_module, "build_arms", _raises)
        cli.main(["sync", "--config", cfg])
    assert work_lines() == [first.replace("alarm: ", f"alarm (run {run + 3}): ", 1)]
    assert cli.main(["reconcile", "--source", "plainsrc", "--config", cfg]) == cli.EXIT_OK
    assert work_lines() == [first.replace("alarm: ", f"alarm (run {run + 3}): ", 1)]
    # a source no longer configured (its stored lines, as a run of an older config left them) is dropped
    with Manifest(config.state_paths.db) as manifest:
        stored = json.loads(manifest.get_meta("state_md_lines") or "{}")
        manifest.set_meta("state_md_lines", json.dumps({**stored, "gone": [1, ["an old alarm"], []]}))
    capsys.readouterr()
    assert cli.main(["reconcile", "--source", "plainsrc", "--config", cfg]) == cli.EXIT_OK
    with Manifest(config.state_paths.db) as manifest:
        assert set(json.loads(manifest.get_meta("state_md_lines") or "{}")) == {"work", "plainsrc"}
    assert "an old alarm" not in state_md.read_text(encoding="utf-8")
    # an unreadable store carries nothing and fails no cycle
    with Manifest(config.state_paths.db) as manifest:
        manifest.set_meta("state_md_lines", "{not json")
    assert cli.main(["reconcile", "--source", "plainsrc", "--config", cfg]) == cli.EXIT_OK
    assert work_lines() == []


def test_a_purge_leaves_the_purged_files_name_in_neither_state_md_nor_its_carried_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 8 J46, J48: STATE.md and the lines it carries for a source a run did not select (H73's meta
    ``state_md_lines``) name a source's file by its rel path alone, under the source's heading. A purge cut
    neither (its paired scrubber needs the source id on the line), so the error line stayed in STATE.md and a
    later ``reconcile --source <other>`` printed the purged file's name again. STATE.md shows the name with
    its whitespace runs collapsed, which is cut too; another source's line naming the same rel path stays,
    in the meta and, under that source's heading, in STATE.md itself (round 9 K51: the bare rel path cut it
    from STATE.md under any heading)."""
    name = "Contoso  Layoffs Plan.txt"  # STATE.md shows it with one space
    work = tmp_path / "work"
    _write(work / name, "Plan text.\n")
    _write(work / "memo.txt", "A memo.\n")
    other = tmp_path / "plain"
    _write(other / "note.txt", "A note from Fabrikam.\n")
    _write(other / name, "Another plan.\n")  # the same rel path in another source, which fails too
    config = _setup(tmp_path, local_source_table("work", work) + local_source_table("plainsrc", other))
    cfg = str(config.config_path)
    state_md = config.docs_repo / "_sync" / "STATE.md"
    real = cycle_module.convert_file

    def failing(path: Path, *, name: str, **kw: object) -> object:
        res = real(path, name=name, **kw)  # type: ignore[arg-type]
        if "Layoffs" in name:
            return dataclasses.replace(
                res, status=ConversionStatus.FAILED, units=(), reason="conversion failed: x"
            )
        return res

    with monkeypatch.context() as mp:
        mp.setattr(cycle_module, "convert_file", failing)
        cli.main(["sync", "--config", cfg])
    shown = "error: `'Contoso Layoffs Plan.txt': conversion failed: x`"  # the name quoted (ruling 232)

    def section(sid: str) -> list[str]:
        return (
            state_md.read_text(encoding="utf-8")
            .split(f"\n## {sid}\n", 1)[1]
            .split("\n## ", 1)[0]
            .splitlines()
        )

    assert shown in section("work") and shown in section("plainsrc")
    own = f"{name}: a line of plainsrc's own"
    with Manifest(config.state_paths.db) as manifest:
        stored = json.loads(manifest.get_meta("state_md_lines") or "{}")
        manifest.set_meta("state_md_lines", json.dumps({**stored, "plainsrc": [1, [own], []]}))
    assert cli.main(["purge", f"path={name}", "--source", "work", "--config", cfg]) == cli.EXIT_OK
    text = state_md.read_text(encoding="utf-8")
    assert "Layoffs" not in "\n".join(section("work")), "STATE.md right after the purge"
    assert shown in section("plainsrc") and text.count("Layoffs") == 1, "another source's line stays"
    with Manifest(config.state_paths.db) as manifest:
        carried = json.loads(manifest.get_meta("state_md_lines") or "{}")
    assert carried["work"][2] == ["[purged]"] and "Layoffs" not in json.dumps(carried["work"])
    assert carried["plainsrc"] == [1, [own], []], "another source's line is not the purged file's"
    assert cli.main(["reconcile", "--source", "plainsrc", "--config", cfg]) == cli.EXIT_OK
    text = state_md.read_text(encoding="utf-8")
    assert "Layoffs" not in text and "error (run 1): `[purged]`" in text


@pytest.mark.parametrize(
    "name",
    [
        "Contoso\u00a0Layoffs Plan.txt",
        "Contoso\tLayoffs Plan.txt",
        "Contoso\\Layoffs Plan.txt",
        "Contoso\u00a0Big  Layoffs Plan.txt",
        "Contoso\u200b  Layoffs Plan.txt",
        "Contoso 'Q3' \"Layoffs\" Plan.txt",
    ],
    ids=["nbsp", "tab", "backslash", "nbsp-and-double-space", "zwsp-and-double-space", "both-quotes"],
)
def test_a_purge_cuts_every_spelling_a_run_wrote_of_the_purged_name_c3812(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """B13 round 50 C3812 with C3837 (ruling 256): since ruling 232 a per-item error or alarm line names the
    file by repr (``{rel_path!r}``), which escapes U+00A0, a tab, a backslash and a quote of repr's own kind,
    and _one_line then collapses a space run. The purge's scrubber knew only the raw name and STATE.md's shown
    form, so STATE.md, the carried ``state_md_lines`` errors and alarms and a ``%r`` log line kept the purged
    name. Every spelling goes now; another source's line naming the same file stays."""
    work = tmp_path / "work"
    _write(work / name, "Plan text.\n")
    _write(work / "memo.txt", "A memo.\n")
    other = tmp_path / "plain"
    _write(other / "note.txt", "A note from Fabrikam.\n")
    _write(other / name, "Another plan.\n")
    config = _setup(tmp_path, local_source_table("work", work) + local_source_table("plainsrc", other))
    cfg = str(config.config_path)
    state_md = config.docs_repo / "_sync" / "STATE.md"
    real = cycle_module.convert_file

    def failing(path: Path, *, name: str, **kw: object) -> object:
        res = real(path, name=name, **kw)  # type: ignore[arg-type]
        if "Layoffs" in name:
            return dataclasses.replace(
                res, status=ConversionStatus.FAILED, units=(), reason="conversion failed: x"
            )
        return res

    with monkeypatch.context() as mp:
        mp.setattr(cycle_module, "convert_file", failing)
        cli.main(["sync", "--config", cfg])

    def section(sid: str) -> str:
        return state_md.read_text(encoding="utf-8").split(f"\n## {sid}\n", 1)[1].split("\n## ", 1)[0]

    assert "Layoffs" in section("work") and "Layoffs" in section("plainsrc")
    # cycle's alarm line, its space runs collapsed as _one_line keeps it
    alarm = " ".join(f"{name!r}: hydration refused by the OS (x); deferred".split())
    with Manifest(config.state_paths.db) as manifest:
        stored = json.loads(manifest.get_meta("state_md_lines") or "{}")
        assert "Layoffs" in json.dumps(stored["work"])
        stored["work"][1] = [*stored["work"][1], alarm]
        manifest.set_meta("state_md_lines", json.dumps(stored))
    assert cli.main(["purge", f"path={name}", "--source", "work", "--config", cfg]) == cli.EXIT_OK
    assert "Layoffs" not in section("work"), "STATE.md right after the purge"
    assert "Layoffs" in section("plainsrc"), "another source's line stays"
    with Manifest(config.state_paths.db) as manifest:
        carried = json.loads(manifest.get_meta("state_md_lines") or "{}")
    assert "Layoffs" not in json.dumps(carried["work"]), carried["work"]


@pytest.mark.parametrize(
    "name",
    ["Contoso\u00a0Layoffs Plan.txt", "Contoso\\Layoffs Plan.txt", "Contoso\u200b  Layoffs Plan.txt"],
    ids=["nbsp", "backslash", "zwsp-and-double-space"],
)
def test_a_purge_cuts_a_fetch_warnings_repr_name_from_the_logs_c3812(tmp_path: Path, name: str) -> None:
    """B13 round 50 C3812 (ruling 256): cycle logs ``%s: fetch of %r failed: %s``; the log scrubber, built
    from the same spellings, cuts that line as it cuts the raw ``%s`` form an older build wrote."""
    logs = tmp_path / "logs"
    logs.mkdir()
    keep = "work: fetch of 'memo.txt' failed: timed out"
    lines = [f"work: fetch of {name!r} failed: timed out", f"work: fetch of {name} failed: timed out", keep]
    (logs / "agentsync.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    scrubber = governance._Scrubber([], [], [("work", name)], standalone_rel_paths=True)
    scrubbed, _ = governance._scrub_logs([logs], scrubber)
    assert scrubbed == [str(logs / "agentsync.log")]
    assert "Layoffs" not in (logs / "agentsync.log").read_text(encoding="utf-8")
    assert keep in (logs / "agentsync.log").read_text(encoding="utf-8")


def _raises(*_args: object, **_kwargs: object) -> object:
    raise RuntimeError("a cycle-level failure before any source")


def test_next_lines_keeps_its_warning_unless_a_caller_says_a_fail_explains_it(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 20 X16, X30: status's call is quiet (its [FAIL] line says why); every other call, a sync's
    and so a background job's err.log among them, keeps the WARNING, its only record of the failure."""

    def unreadable(*_a: object, **_k: object) -> loop.NextStep:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(loop, "next_step", unreadable)
    with caplog.at_level(logging.DEBUG, logger="agentsync.loop"):
        assert loop.next_lines(sample_config) == []
        assert loop.next_lines(sample_config, fixes=["x"], quiet=True) == []
    levels = [r.levelno for r in caplog.records if "cannot read the loop state" in r.getMessage()]
    assert levels == [logging.WARNING, logging.DEBUG], levels


@pytest.mark.parametrize("kind", ["local", "inbox"])
def test_an_empty_cloud_root_wait_explains_its_listing_warn_and_finder_comes_first_c938(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """B13 round 35 C938: an empty cloud folder chosen as a source left its root's `lists 0 entries` warn
    unexpected in the report though the empty-root wait explained it, and the warn's fix sent the person to
    Full Disk Access for a folder chosen empty. The wait names the warn's check, so the report files it as
    yours; the fix opens Finder first and makes each remedy conditional on what Finder shows, never pausing
    an inbox."""
    monkeypatch.setattr(arm_local, "file_provider_marker", lambda _p: "contoso-domain")
    home = Path(os.environ["HOME"])
    root = home / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Empty Project"
    root.mkdir(parents=True)
    table = (local_source_table if kind == "local" else inbox_source_table)("empty-project", root)
    config = _setup(tmp_path, table)
    cli.main(["sync", "--config", str(config.config_path)])
    capsys.readouterr()
    step = loop.next_step(config)
    assert step is not None
    if kind == "local":
        assert "source.empty-project.listable" in step.checks, step.checks
    checked = doctor.run_checks(config, tcc_canary=False)
    (warn,) = [r for r in checked if r.name == "source.empty-project.listable"]
    assert warn.fix is not None and warn.fix.startswith("open "), warn
    assert " in Finder once; " in warn.fix and "if Finder shows files: " in warn.fix, warn.fix
    paused = 'set state = "paused" in [[source]] id = "empty-project" in '
    assert (paused in warn.fix) == (kind == "local"), warn.fix
    assert "if still empty" not in warn.fix, warn.fix


def test_an_empty_cloud_roots_wait_and_warn_give_one_remedy_c1004(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 36 C1004 with C1120 (ruling 119): an empty cloud folder chosen as a source got the generic
    `could not be listed or is empty` wait (mount it or let the sync client fill it, or grant Files and
    Folders access, the pause offered whatever Finder shows), while doctor's warn beside it, which the report
    files as the same item, opened Finder first and named Full Disk Access. The empty root has its own
    branch, built by the helper doctor's fix uses: the same steps in the same order and conditions, the
    same grant, only its path named by the warn line; the generic wait and its EPERM words stay."""
    monkeypatch.setattr(arm_local, "file_provider_marker", lambda _p: "contoso-domain")
    home = Path(os.environ["HOME"])
    root = home / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Empty Project"
    root.mkdir(parents=True)
    config = _setup(tmp_path, local_source_table("empty-project", root))
    cli.main(["sync", "--config", str(config.config_path)])
    synced = capsys.readouterr().out
    step = loop.next_step(config)
    assert step is not None and "source.empty-project.listable" in step.checks, step
    (wait,) = [w for w in step.waits if w.startswith("the folder of empty-project itself ")]
    assert wait.startswith("the folder of empty-project itself lists 0 entries ("), wait
    assert "mount it" not in wait and "Files and Folders" not in wait, wait
    checked = doctor.run_checks(config, tcc_canary=False)
    (warn,) = [r for r in checked if r.name == "source.empty-project.listable"]
    assert warn.fix is not None
    shows = "if Finder shows files: "
    head, grant = warn.fix.split(shows)
    wait_head, wait_grant = wait.split("another sync does not clear it): ", 1)[1].split(shows)
    # the wait names the folder, never its path (a wait keeps no path: the report copies it, F43); the
    # status command it names is the only "~/" it holds (B13 round 37 C1243, C1258)
    status_cmd = f"`{loop.BIN} status`'s "
    pathless = wait.replace(status_cmd, "", 1)
    assert "~/" not in pathless and str(root) not in wait and doctor._shell_path(root) not in wait, wait
    named = head.replace(doctor._shell_path(root), "the folder of empty-project", 1)
    assert wait_head == named, (wait_head, head)
    assert head.startswith("open "), head
    assert " in Finder once; if it is empty there too and is meant to be, set state = " in head, head
    # sync's output and STATE.md print no [warn] line: the grant points at status's, which names where the
    # folder is and the Python to grant (B13 round 37 C1243, C1258)
    named = (
        "`~/.local/bin/agentsync status`'s source.empty-project.listable [warn] line names the folder and "
        "the Python"
    )
    assert grant.startswith("grant Full Disk Access to ") and wait_grant == (
        f"grant Full Disk Access to agentsync's Python ({named})"
    ), (grant, wait_grant)
    assert str(root) in warn.detail and doctor._shell_path(root) in warn.fix, warn
    assert loop.WAIT_PREFIX + wait in synced.splitlines(), synced
    assert "[warn] source." not in synced, synced  # no check line: the pointer is the only "[warn]"
    state = (config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert f"({named})" in state and "[warn] source." not in state, state
    # status prints that [warn] line below its WAITING line, so it points there, never at itself (ruling 109)
    cli.main(["status", "--config", str(config.config_path)])
    status = capsys.readouterr().out.splitlines()
    below = "the source.empty-project.listable [warn] line below names the folder and the Python"
    (waiting,) = [ln for ln in status if ln.startswith(loop.WAIT_PREFIX + "the folder of empty-project ")]
    assert waiting.endswith(f"grant Full Disk Access to agentsync's Python ({below})"), waiting
    assert not any("`~/.local/bin/agentsync status`'s" in ln for ln in status), status
    (warned,) = [i for i, ln in enumerate(status) if "[warn] source.empty-project.listable" in ln]
    assert warned > status.index(waiting), status
    # the folder filled since the sync: no [warn] prints, so status drops the pointer rather than name a
    # line that is not there
    (root / "Contoso plan.docx").write_bytes(b"x")
    cli.main(["status", "--config", str(config.config_path)])
    status = capsys.readouterr().out.splitlines()
    (waiting,) = [ln for ln in status if ln.startswith(loop.WAIT_PREFIX + "the folder of empty-project ")]
    assert waiting.endswith("grant Full Disk Access to agentsync's Python"), waiting
    assert not any("listable [warn]" in ln for ln in status), status


def test_a_missing_or_refused_root_wait_names_no_listing_warn_c938(tmp_path: Path) -> None:
    """C938's negative: only the empty-root wait names the listing warn; a missing root's does not."""
    root = tmp_path / "Gone"
    root.mkdir()
    config = _setup(tmp_path, local_source_table("gone", root))
    cli.main(["sync", "--config", str(config.config_path)])
    root.rmdir()
    step = loop.next_step(config)
    assert step is None or "source.gone.listable" not in step.checks, step


def test_land_gate_step_with_no_command_sends_the_agent_to_the_report_c3421() -> None:
    """B13 round 48 C3421, ruling 223: a blocking finding whose fix names no command in backticks (a symlink,
    a bad front matter) left the agent a sync that blocks again; it now says to show the BLOCKING lines and go
    to the report, and a finding with a command keeps the sync after it."""
    from agentsync.model import LintFinding  # noqa: PLC0415

    bare = LintFinding("SYMLINK", "topics/a/x.md", "a symlink", blocking=True)
    assert loop.land_gate_step([bare]) == (
        "the land gate blocked this sync's commit (1 blocking finding, the BLOCKING lines above): "
        "topics/a/x.md: a symlink; this finding has no fix for the agent: show the BLOCKING lines to the "
        "person and go to the report"
    )
    fix = (
        "restore it with `(umask 077 && git checkout -- 'mirror/s/a.md')` (the agent's step: x), "
        "then sync again"
    )
    command = "(umask 077 && git checkout -- 'mirror/s/a.md')"
    # B13 round 49 C3612 with C3644, ruling 239: the finding's own command, never a backtick span of its text
    assert loop.land_gate_step([LintFinding("FRONTMATTER", "mirror/s/a.md", fix)]) == (
        "the land gate blocked this sync's commit (1 blocking finding, the BLOCKING lines above): "
        "mirror/s/a.md: restore it with `(umask 077 && git checkout -- 'mirror/s/a.md')` (the agent's step: "
        "x); " + loop.LAND_GATE_NO_FIX
    )
    run = LintFinding("FRONTMATTER", "mirror/s/a.md", fix, blocking=True, command=command)
    assert loop.land_gate_step([run]) == (
        "the land gate blocked this sync's commit (1 blocking finding, the BLOCKING lines above): "
        "mirror/s/a.md: restore it with `(umask 077 && git checkout -- 'mirror/s/a.md')` (the agent's step: "
        "x); then run `~/.local/bin/agentsync sync`"
    )
    # B13 round 49 C3713, ruling 239: with a finding that has no command beside it, the step names it and
    # ends on the no-fix words, never a sync that is sure to block again
    assert loop.land_gate_step([run, bare]) == (
        "the land gate blocked this sync's commit (2 blocking findings, the BLOCKING lines above): "
        "run `(umask 077 && git checkout -- 'mirror/s/a.md')`; topics/a/x.md: " + loop.LAND_GATE_NO_FIX
    )


def _gate_findings(repo: Path, chmods: int, checkouts: int) -> list[LintFinding]:
    """``chmods`` unreadable pages and ``checkouts`` hand-edited ones, as lints words them."""
    import errno  # noqa: PLC0415

    from agentsync import lints  # noqa: PLC0415

    denied = PermissionError(errno.EACCES, "denied")
    out = [
        LintFinding(
            "FRONTMATTER",
            f"mirror/s/p{i:02}.md",
            lints._unreadable_page(repo, f"mirror/s/p{i:02}.md", denied),
            command=lints._unreadable_command(repo, f"mirror/s/p{i:02}.md", denied),
        )
        for i in range(chmods)
    ]
    out += [
        LintFinding(
            "FRONTMATTER",
            f"mirror/s/q{i:02}.md",
            f"puts back `{lints._checkout_advice(repo, f'mirror/s/q{i:02}.md')}` {lints.CHECKOUT_OWNER}",
            command=lints._checkout_advice(repo, f"mirror/s/q{i:02}.md"),
        )
        for i in range(checkouts)
    ]
    return out


def test_the_gate_step_groups_every_pages_command_and_says_how_many_more_c3713() -> None:
    """B13 round 49 C3713, ruling 239: the step names every blocking finding but CYCLE ones, one chmod 600
    of the unreadable pages and one checkout of the hand-edited ones with their owners' words, the sync only
    when each has a command, the first 20 and then how many more."""
    repo = Path("/tmp/contoso-docs")
    held = loop.land_gate_held([*_gate_findings(repo, 2, 1), LintFinding("CYCLE", "-", "cycle failed: x")])
    assert held is not None
    chmod = "chmod 600 '/tmp/contoso-docs/mirror/s/p00.md' '/tmp/contoso-docs/mirror/s/p01.md'"
    checkout = (
        "(umask 077 && git --literal-pathspecs -C '/tmp/contoso-docs' checkout HEAD -- 'mirror/s/q00.md')"
    )
    assert held == loop.HeldStep(
        "the land gate blocked this sync's commit (4 blocking findings, the BLOCKING lines above): "
        f"restore the read bit of 2 pages with `{chmod}` (the person's or the agent's step; the content is "
        f"untouched); put back 1 hand-edited page with `{checkout}` (the agent's step: it puts back "
        "agentsync's own page and discards only the hand edit); then run `~/.local/bin/agentsync sync`",
        (chmod, checkout),
        sync=True,
    )
    many = loop.land_gate_held(_gate_findings(repo, 0, 23))
    assert many is not None and many.sync and len(many.commands) == 1, many
    words = [f"'mirror/s/q{i:02}.md'" for i in range(20)]
    assert many.commands[0].endswith(" checkout HEAD -- " + " ".join(words) + ")"), many
    assert "'mirror/s/q20.md'" not in many.text
    assert many.text.endswith(
        "and 3 more: the BLOCKING lines above give each one's fix; then run `~/.local/bin/agentsync sync`"
    ), many.text


def test_status_reads_an_older_rows_block_and_a_new_one_with_every_finding_c3713(tmp_path: Path) -> None:
    """B13 round 49 C3713, ruling 239: the kept block adds an optional findings list; a row an older build
    wrote (no ``findings``, no ``command``) still reads, as its first finding, and a new one gives status
    every page's command, bounded as the step is."""
    import json  # noqa: PLC0415

    from agentsync.cycle import LandGateBlock  # noqa: PLC0415

    config = _setup(tmp_path)
    old = json.dumps({"run": 3, "count": 2, "code": "SYMLINK", "path": "topics/x", "message": "a symlink"})
    block = LandGateBlock.from_meta(old)
    assert block is not None and block.findings == () and block.command is None, block
    assert loop.last_land_gate_step(config, block).endswith("topics/x: a symlink; " + loop.LAND_GATE_NO_FIX)
    findings = _gate_findings(tmp_path, 1, 24)
    new = LandGateBlock.from_meta(LandGateBlock.of(9, findings).to_meta())
    assert new is not None and new.count == 25 and len(new.findings) == 20 and new.fixable, new
    step = loop.last_land_gate_step(config, new)
    held = loop.land_gate_held(findings)
    assert held is not None
    assert step == held.text.replace("this sync's", "the last sync's").replace(
        "lines above",
        f"lines {loop.LINT_FINDINGS_BELOW} in {loop._shown(loop.expand(config.docs_repo) / loop._STATE_MD)}",
    )


@pytest.mark.parametrize(
    "spelled",
    ["{log}  \t", " {log}\n", "\v\f", "~/setup/install.log", "  ~/setup/install.log\r", "~olga/install.log"],
    ids=["trailing-blanks", "leading-blank-and-lf", "blank-only", "home-slash", "padded-home", "other-home"],
)
def test_the_loop_and_the_report_read_one_setup_log_c3468(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch, spelled: str
) -> None:
    """B13 round 48 C3468, ruling 228: the report trimmed ``$AGENTSYNC_SETUP_LOG`` with ``str.strip()`` and
    the loop not at all, so a padded value named two logs and rule 2 missed the person's none the report read.
    Both now resolve through paths.env_log_path: CONFIG_BLANKS trimmed, a blank-only value the default, ``~/``
    the home, ``~name`` refused (no choice, never the default file)."""
    config = _setup(tmp_path, "")
    skill.write_skill(config.docs_repo)
    ensure_inbox(config.config_path)
    config = load_config(config.config_path)
    log = Path.home() / "setup" / "install.log"
    default = Path.home() / "agent-context" / "setup" / "install.log"
    want = default if spelled == "\v\f" else log
    want.parent.mkdir(parents=True, exist_ok=True)
    want.write_text(_NONE_CLEAN, encoding="utf-8")
    monkeypatch.setenv(loop.SETUP_LOG_ENV, spelled.format(log=log))
    got, refused = setup_report._env_log(setup_report.SETUP_LOG_ENV, setup_report.SETUP_LOG_DEFAULT)
    if spelled.startswith("~olga"):
        assert (got, refused) == (Path("~olga/install.log"), "~olga/install.log")
        assert loop._person_chose_no_folder(config, loop._newest_install_run(config)) is False
        return
    assert (got, refused) == (want, None)
    assert loop._person_chose_no_folder(config, loop._newest_install_run(config)) is True
    assert loop.SETUP_LOG_DEFAULT == setup_report.SETUP_LOG_DEFAULT


def test_env_log_path_trims_only_the_config_blanks_c3468(monkeypatch: pytest.MonkeyPatch) -> None:
    """B13 round 48 C3468: the one resolver trims paths.CONFIG_BLANKS, never str.strip()'s Unicode table, so a
    no-break space is part of the name, as install.sh's literal trim keeps it."""
    from agentsync import paths  # noqa: PLC0415

    monkeypatch.setenv("AGENTSYNC_FRICTION_LOG", "/x/friction.md\u00a0 ")
    assert paths.env_log_path("AGENTSYNC_FRICTION_LOG", "~/f.md") == (Path("/x/friction.md\u00a0"), None)
    monkeypatch.setenv("AGENTSYNC_FRICTION_LOG", " \t")
    assert paths.env_log_path("AGENTSYNC_FRICTION_LOG", "~/f.md") == (Path.home() / "f.md", None)
