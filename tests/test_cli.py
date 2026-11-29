"""The ``agentsync`` CLI: parsing, exit codes, and each subcommand against tmp dirs (HOME is isolated)."""

from __future__ import annotations

import argparse
import ast
import contextlib
import dataclasses
import errno
import functools
import hashlib
import inspect
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import tomllib
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml

from agentsync import (
    __version__,
    arm_local,
    cli,
    curate,
    gitops,
    governance,
    it_request,
    lints,
    loop,
    net,
    paths,
    policy,
    setup_report,
    skill,
)
from agentsync import cycle as cycle_mod
from agentsync import manifest as manifest_mod
from agentsync.config import (
    INBOX_LIVE,
    INBOX_STATE_LINE,
    RETIRE_ADVICE,
    Config,
    canonical_source_root,
    inbox_source_table,
    inbox_state,
    live_inbox,
    load_config,
    local_source_table,
    set_source_exclude,
    toml_string,
)
from agentsync.cycle import HYDRATION_REFUSED, RECORDING_WAITS, run_cycle
from agentsync.errors import (
    AccountHomeError,
    AgentSyncError,
    AuthError,
    ConfigError,
    GitError,
    LockHeldError,
    LockNotAFileError,
    ManifestLostError,
    ManifestOpenError,
    ManifestPathError,
    ManifestSchemaError,
)
from agentsync.graph import auth as graph_auth
from agentsync.graph import discover
from agentsync.graph.auth import AuthStatus
from agentsync.graph.drive import DiscoveredScope
from agentsync.graph.errors import AuthBlockedError
from agentsync.manifest import LOST_MANIFEST, MANIFEST_SCHEMA_VERSION, Manifest
from agentsync.model import (
    ChangeOp,
    CycleMode,
    CycleReport,
    LintFinding,
    MirrorChange,
    PassKind,
    RowState,
    SourceKind,
    SourceReport,
    Verdict,
)
from agentsync.ops import deadline, doctor, launchd
from agentsync.ops import lock as lock_mod
from agentsync.ops.lock import EMPTY_BODY_HOLDER, SingleWriterLock, read_heartbeat, write_heartbeat
from agentsync.paths import expand
from agentsync.text import plural
from conftest import zone


def test_a_new_file_is_counted_once_under_its_final_verdict(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 11 M48: phase 1 counted a new file as created and phase 2 as changed, so one new file read
    ``changed=1, created=1`` beside ``1 change``. A file a later phase settles counts once, under its
    final verdict; one phase 1 settles (unchanged) keeps its count."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    (local_source_dir / "projects" / "New Memo.txt").write_text("A new memo for Project Alpha.\n")
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out.splitlines()
    (line,) = [x for x in out if x.startswith("  source: ")]
    assert "changed=1 (1 new)" in line and "created=" not in line and "unchanged=" in line, line
    assert any(" · 1 change" in x for x in out), out
    # B13 round 12 N39: the count says the file is new; an edited file is changed and not new
    (local_source_dir / "projects" / "New Memo.txt").write_text("An edited memo for Project Alpha.\n")
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("  source: ")]
    assert re.search(r"\bchanged=1\b", line) and "new" not in line, line


def test_a_new_file_publish_quarantines_reads_quarantined_and_not_changed(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 12 N30, N50: a new file settled CHANGED and then quarantined by ``_publish`` (here a
    credential re-stub) read ``changed=1, quarantined=1`` beside ``1 change``: one file counted twice."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    first = [x for x in capsys.readouterr().out.splitlines() if x.startswith("  source: ")]
    (local_source_dir / "projects" / "keys.txt").write_text("aws key AKIA" + "ABCDEFGHIJKLMNOP\n")
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("  source: ")]
    assert "quarantined=1" in line and not re.search(r"\bchanged=", line), line

    def total(text: str) -> int:
        return sum(int(m) for m in re.findall(r"\b[a-z_]+=(\d+)", text.rsplit(" · ", 1)[-1]))

    assert total(line) == total(first[0]) + 1, (first, line)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def initialised(tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]) -> Config:
    cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["add-source", str(local_source_dir), "--config", str(cfg)]) == cli.EXIT_OK
    capsys.readouterr()
    return load_config(cfg)


def test_help_documents_every_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    for code in ("0 ", "1 ", "2 ", "65", "75", "77", "78", "79"):
        assert f"\n  {code}" in out
    for command in ("add-source", "sync", "status", "accept-deletions", "purge", "hold", "offboard"):
        assert command in out
    assert "install-agent" not in out and "uninstall-agent" not in out  # KISS K11a: hidden, still parse
    assert cli.main(["sync", "--help"]) == 0
    assert "75  skipped" in capsys.readouterr().out


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_curates_help_says_it_exits_1_on_a_state_file_this_account_cannot_open(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 21 Y75: curate's help said "rc 1 only on a blocking finding", while the exit-code list on the
    same screen says 1 is also a state file this account cannot open, which curate exits 1 on."""
    assert cli.main(["--help"]) == 0
    out = " ".join(capsys.readouterr().out.split())  # argparse wraps help text
    assert "only on a blocking finding" not in out
    # the words are lane D's Y76 (one defect, built once there): its test pins them
    assert "rc 1 on a blocking finding or a state file this account cannot open, never on rows" in out
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = expand(initialised.state_paths.db)
    db.chmod(0o400)
    try:
        assert cli.main(["curate", "--config", cfg]) == cli.EXIT_FAILED
    finally:
        db.chmod(0o600)


def test_help_text_names_every_command_to_run_by_its_full_path(capsys: pytest.CaptureFixture[str]) -> None:
    """B13 round 6 G79: F95 named every printed command by ~/.local/bin/agentsync, which works with that
    folder off PATH, but left the --help epilog, the hidden commands' help and the sources.toml header bare;
    a renamed alias's help said "run agentsync status" while its stderr gave the full path."""
    from agentsync.config import default_config_text  # noqa: PLC0415

    bin_ = "~/.local/bin/agentsync"
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert f"`{bin_} graph login`" in out and f"`{bin_} status`" in out
    assert "`agentsync " not in out
    for argv, said in (
        (["doctor", "--help"], f"renamed: run {bin_} status"),
        (["policy", "--help"], f"renamed: run {bin_} status"),
        (["curate-queue", "--help"], f"renamed: run {bin_} curate"),
        (["reconcile", "--help"], f"old spelling of {bin_} accept-deletions SOURCE"),
        (["reconcile", "--help"], f"(`{bin_} sync` runs one when due)"),
    ):
        assert cli.main(argv) == 0, argv
        assert said in " ".join(capsys.readouterr().out.split()), argv  # argparse wraps help text
    first = default_config_text().splitlines()[0]
    assert first.startswith("# agentsync sources.toml") and f"`{bin_} add-source <folder>`" in first


def test_graph_verbs_it_request_and_config_are_hidden_but_parse(capsys: pytest.CaptureFixture[str]) -> None:
    """KISS K18: graph, its four top-level aliases and it-request are hidden from help, as are the global
    --config and graph login --device-code; each still parses."""
    assert cli.main(["--help"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    for name in ("graph", "login", "logout", "whoami", "discover", "it-request"):
        assert not re.search(rf"(?m)^    {name}\b", out), f"{name} is hidden from help"
    assert "--config" not in out
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["graph", "login", "--help"])
    assert "--device-code" not in capsys.readouterr().out
    parser = cli.build_parser()
    args = parser.parse_args(["--config", "x.toml", "graph", "login", "--device-code"])
    assert (args.action, args.device_code, args.config) == ("login", True, Path("x.toml"))
    for name in ("login", "logout", "whoami", "discover"):
        assert parser.parse_args([name, "--config", "x.toml"]).action == name
    assert parser.parse_args(["login", "--device-code"]).device_code is True
    assert parser.parse_args(["it-request"]).out == Path(it_request.DEFAULT_OUT)


def test_sync_takes_no_visible_option_and_the_hidden_maintenance_verbs_still_parse(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K13b: sync drops --dry-run and --source and hides --once, --mode and --materialise-budget;
    materialise, migrate and compact-history are hidden, migrate is a no-op, and compact-history refuses
    --keep-days below 1."""
    cfg = str(initialised.config_path)
    assert cli.main(["--help"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    for name in ("materialise", "migrate", "compact-history"):
        assert not re.search(rf"(?m)^    {name}\b", out), f"{name} is hidden from help"
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["sync", "--help"])
    out = capsys.readouterr().out
    for flag in ("--once", "--mode", "--materialise-budget", "--dry-run", "--source"):
        assert flag not in out, flag
    for dropped in (["--dry-run"], ["--source", "source"]):
        assert cli.main(["sync", *dropped, "--config", cfg]) == cli.EXIT_USAGE, dropped
    parser = cli.build_parser()
    hidden = parser.parse_args(["sync", "--once", "--mode", "reconcile", "--materialise-budget", "0"])
    assert hidden.once and hidden.mode == "reconcile" and hidden.materialise_budget == "0"
    for argv in (["materialise", "--budget", "1MB"], ["migrate"], ["compact-history", "--keep-days", "1"]):
        assert parser.parse_args(argv).command == argv[0]
    capsys.readouterr()
    assert cli.main(["migrate", "--config", cfg]) == cli.EXIT_OK
    assert capsys.readouterr().out.startswith("migration is automatic")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    head = git(initialised.docs_repo, "rev-parse", "HEAD").strip()
    capsys.readouterr()
    for days in ("0", "-1"):
        assert cli.main(["compact-history", "--keep-days", days, "--config", cfg]) == cli.EXIT_FAILED
        assert "keep_days must be >= 1" in capsys.readouterr().err
    assert git(initialised.docs_repo, "rev-parse", "HEAD").strip() == head  # nothing squashed


def test_usage_errors_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == cli.EXIT_USAGE
    assert cli.main(["no-such-command"]) == cli.EXIT_USAGE
    assert cli.main(["sync", "--mode", "sometimes"]) == cli.EXIT_USAGE
    capsys.readouterr()


def test_parser_accepts_the_launchd_argv(initialised: Config) -> None:
    argv = launchd.program_arguments(initialised, "poll")
    assert argv[1:7] == ("-I", "-X", "utf8", "-m", "agentsync", "sync")
    args = cli.build_parser().parse_args(list(argv[6:]))
    assert args.mode == "poll" and args.config == initialised.config_path


def test_add_source_writes_a_valid_config_repo_and_scaffold(
    initialised: Config, local_source_dir: Path
) -> None:
    assert initialised.config_path.stat().st_mode & 0o777 == 0o600
    src, box = initialised.sources
    assert src.id == "source" and src.path == local_source_dir and src.is_live
    inbox = initialised.docs_repo.parent / "inbox"  # KISS K05: add-source keeps the inbox
    assert box.id == "inbox" and box.kind is SourceKind.INBOX and box.is_live and box.path == inbox.resolve()
    assert inbox.stat().st_mode & 0o777 == 0o700
    assert (initialised.docs_repo / ".git").is_dir()
    assert (initialised.docs_repo / "README.md").is_file() and (
        initialised.docs_repo / "mirror/CLAUDE.md"
    ).is_file()


@pytest.mark.parametrize("blank", ["\u3000", " ", "\u00a0"], ids=["u3000", "space", "nbsp"])
def test_add_source_on_a_folder_ending_in_a_blank_syncs_that_folder_not_its_sibling_c3333(
    tmp_path: Path, blank: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 47 C3333 (ruling 209; data integrity): add-source wrote ``Project<U+3000>`` as chosen, the
    loader stripped it to the sibling ``Project``, and the sync published the sibling's file. The stored path
    loads as written, and the sync mirrors only the chosen folder's file."""
    work = tmp_path / "w"
    (work / "Project").mkdir(parents=True)
    chosen = work / f"Project{blank}"
    chosen.mkdir()
    (work / "Project" / "only-in-sibling.txt").write_text("sibling\n", encoding="utf-8")
    (chosen / "chosen.txt").write_text("chosen\n", encoding="utf-8")
    cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["add-source", str(chosen), "--config", str(cfg)]) == cli.EXIT_OK
    config = load_config(cfg)
    source = config.sources[0]
    assert source.path == canonical_source_root(chosen)
    capsys.readouterr()
    assert cli.main(["sync", "--config", str(cfg)]) == cli.EXIT_OK, capsys.readouterr()
    mirrored = sorted(p.name for p in (config.docs_repo / "mirror" / source.id).rglob("*.md"))
    assert mirrored == ["chosen.txt.md"], mirrored


@pytest.mark.parametrize("blank", ["\u3000", " ", "\u00a0"], ids=["u3000", "space", "nbsp"])
def test_a_moved_aside_blank_ended_folder_stops_status_and_sync_naming_both_spellings_c3475(
    tmp_path: Path, blank: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 48 C3475: C3333's two-spelling ConfigError (the stored path absent, its stripped spelling
    present) was tested only at the parser. Once the chosen ``Project<blank>`` is moved aside after a sync,
    status and sync each exit 78 with a configuration error naming both spellings, and nothing of the sibling
    ``Project`` is published."""
    work = tmp_path / "w"
    (work / "Project").mkdir(parents=True)
    chosen = work / f"Project{blank}"
    chosen.mkdir()
    (work / "Project" / "only-in-sibling.txt").write_text("sibling\n", encoding="utf-8")
    (chosen / "chosen.txt").write_text("chosen\n", encoding="utf-8")
    cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["add-source", str(chosen), "--config", str(cfg)]) == cli.EXIT_OK
    config = load_config(cfg)
    mirror = config.docs_repo / "mirror" / config.sources[0].id
    assert cli.main(["sync", "--config", str(cfg)]) == cli.EXIT_OK
    before = sorted(str(p.relative_to(mirror)) for p in mirror.rglob("*"))
    chosen.rename(tmp_path / "moved-aside")
    for command in ("status", "sync"):
        capsys.readouterr()
        assert cli.main([command, "--config", str(cfg)]) == cli.EXIT_CONFIG, command
        err = capsys.readouterr().err
        assert "configuration error" in err, (command, err)
        assert f"{str(chosen)!r} does not exist but {str(work / 'Project')!r} does" in err, (command, err)
    assert sorted(str(p.relative_to(mirror)) for p in mirror.rglob("*")) == before
    assert not any("sibling" in p.name for p in config.docs_repo.rglob("*")), (
        "the sibling's file is published"
    )


def test_init_names_a_config_it_cannot_load_by_its_error_alone(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 11 M26: init printed "using existing <config>" before loading it, and in a pipe stdout is
    block-buffered, so the line landed after the configuration error, as if init went on. It loads first."""
    path = initialised.config_path
    path.chmod(0)
    try:
        assert cli.main(["init", "--config", str(path)]) == cli.EXIT_CONFIG
    finally:
        path.chmod(0o600)
    out = capsys.readouterr()
    assert "using existing" not in out.out and "cannot read" in out.err, out
    assert cli.main(["init", "--config", str(path)]) == cli.EXIT_OK
    assert capsys.readouterr().out.startswith(f"using existing {path}")


def test_init_is_hidden_idempotent_and_takes_no_options(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K14: init stays as a hidden, flagless alias of add-source's setup; it never rewrites a config."""
    cfg = str(initialised.config_path)
    before = initialised.config_path.read_text(encoding="utf-8")
    for flags in (["--source-local", str(tmp_path)], ["--docs-repo", str(tmp_path)], ["--force"]):
        assert cli.main(["init", "--config", cfg, *flags]) == cli.EXIT_USAGE, flags
    assert cli.main(["init", "--config", cfg]) == cli.EXIT_OK  # idempotent re-init
    assert initialised.config_path.read_text(encoding="utf-8") == before
    assert cli.main(["add-source", str(tmp_path), "--id", "x", "--config", cfg]) == cli.EXIT_USAGE  # no --id
    capsys.readouterr()
    assert cli.main(["--help"]) == cli.EXIT_OK
    assert not re.search(r"(?m)^    init\b", capsys.readouterr().out), "init is hidden from help"


@pytest.mark.parametrize("command", ["init", "add-source"])
def test_setup_makes_what_is_inside_its_folders_owner_only_before_status_looks(
    initialised: Config, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Field report 2026-10-07: install.sh runs this command, then status, and stops on a
    ``docs_repo.permissions`` FAIL before the sync that clears it. The command made its folders owner-only
    already; it now does what a sync does for what is inside them (an ``_eval`` folder an agent's file tool
    wrote under umask 022, a cache folder, a log), so status has no such FAIL to stop on."""
    docs, log_dir = initialised.docs_repo, initialised.log_dir
    eval_dir, old_build = docs / "_eval", initialised.cache_dir / "old-build"
    for d in (eval_dir, old_build, log_dir):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o755)
    files = [eval_dir / "questions.md", log_dir / "poll.out.log"]
    for f in files:
        f.write_text("1. What did Contoso decide?\n", encoding="utf-8")
        f.chmod(0o644)
    [found] = doctor._check_permissions(initialised)
    assert not found.ok and found.fix == "run ~/.local/bin/agentsync sync, which makes these owner-only"

    argv = ["init"] if command == "init" else ["add-source", str(initialised.sources[0].path)]
    assert cli.main([*argv, "--config", str(initialised.config_path)]) == cli.EXIT_OK
    out = capsys.readouterr().out.splitlines()
    assert f"tightened {log_dir} to 0700 (was 0755): it holds tenant data" in out
    assert "tightened 4 paths inside the docs repo, the cache or the logs: they hold tenant data" in out
    assert {f.stat().st_mode & 0o777 for f in files} == {0o600}
    assert {d.stat().st_mode & 0o777 for d in (eval_dir, old_build, log_dir)} == {0o700}
    assert doctor._check_permissions(initialised)[0].ok
    assert cli.main([*argv, "--config", str(initialised.config_path)]) == cli.EXIT_OK
    assert "tightened" not in capsys.readouterr().out, "nothing left to say on the next run"


def _a_mirror_page(config: Config) -> Path:
    return sorted(p for p in (config.docs_repo / "mirror").rglob("*.md") if p.name != "CLAUDE.md")[0]


def test_the_lints_checkout_command_puts_a_hand_edited_page_back_owner_only_c3226(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 47 C3226, ruling 212: the hand-edit finding said ``git checkout -- <page>``, and git writes a
    working-tree file under the shell's umask, so under umask 022 the page came back 644 and status failed
    docs_repo.permissions. The printed command, run as typed under umask 022, leaves it 600 and status OK."""
    assert cli.main(["sync", "--once", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    capsys.readouterr()
    repo, page = initialised.docs_repo, _a_mirror_page(initialised)
    page.write_text(page.read_text(encoding="utf-8") + "\nedited by an agent\n", encoding="utf-8")
    [finding] = [f for f in lints.lint_mirror_frontmatter(repo) if "rendered_sha256" in f.message]
    command = re.fullmatch(r".*restore it with `([^`]+)` \(the agent's step: .*\)", finding.message)
    assert command is not None, finding.message
    assert command[1].startswith("(umask 077 && git --literal-pathspecs -C "), command[1]
    old = os.umask(0o022)
    try:
        subprocess.run(command[1], shell=True, check=True, capture_output=True)
    finally:
        os.umask(old)
    assert stat.S_IMODE(page.stat().st_mode) == 0o600
    assert git(repo, "status", "--porcelain") == ""
    assert doctor._check_permissions(initialised)[0].ok


def test_a_page_chmod_644_by_hand_is_600_after_a_sync_that_does_not_write_it_c3536(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 48 C3536, ruling 224: C3226 cleared a page's group and other bits only when a sync wrote the
    page, so one chmod 644 by hand stayed 644 through every sync that left it alone and status failed
    docs_repo.permissions. Status's fix names the sync, and a sync with nothing to commit makes it 600; a
    symlink in the mirror is never followed or changed."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    repo, page = initialised.docs_repo, _a_mirror_page(initialised)
    head = git(repo, "rev-parse", "HEAD")
    page.chmod(0o644)
    [found] = doctor._check_permissions(initialised)
    assert not found.ok and found.fix == "run ~/.local/bin/agentsync sync, which makes these owner-only"
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert git(repo, "rev-parse", "HEAD") == head  # nothing to commit
    assert stat.S_IMODE(page.stat().st_mode) == 0o600
    assert doctor._check_permissions(initialised)[0].ok
    # a symlink in the mirror (the land gate blocks it) is never followed: its target keeps its mode
    outside = repo.parent / "outside.txt"
    outside.write_text("not agentsync's\n", encoding="utf-8")
    outside.chmod(0o644)
    link = page.parent / "a-link-by-hand"
    link.symlink_to(outside)
    page.chmod(0o644)
    cycle_mod._tighten_own_paths(initialised)
    assert stat.S_IMODE(page.stat().st_mode) == 0o600
    assert stat.S_IMODE(outside.stat().st_mode) == 0o644 and link.is_symlink()


@pytest.mark.parametrize(
    ("key", "spelled"),
    [("log_dir", "{home}"), ("log_dir", "{home}/x/.."), ("cache_dir", "{home}"), ("state_dir", "{home}")],
)
def test_setup_leaves_a_folder_that_is_the_home_folder(
    tmp_path: Path, key: str, spelled: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review, 2026-10-07: a config may name any folder for its cache, its logs and its state, and one that
    is the home folder is not agentsync's alone. The sync left a cache or log folder there as it was, but
    setup runs first and had no such rule: ``tightened <home> to 0700 (was 0755)``, which ends sharing from
    that home's Public folder. Written as ``~/x/..`` the folder passed the sync's rule too, and what is in
    the home folder was made owner-only as well."""
    home = Path.home()
    mine = home / "notes.txt"
    (home / "x").mkdir()
    mine.write_text("x\n", encoding="utf-8")
    loose = {home: 0o755, home / "x": 0o755, mine: 0o644}
    for path, bits in loose.items():
        path.chmod(bits)
    cfg = tmp_path / "ctx" / "sources.toml"
    cfg.parent.mkdir()
    cfg.write_text(f'[agentsync]\n{key} = "{spelled.format(home=home)}"\n', encoding="utf-8")
    assert cli.main(["init", "--config", str(cfg)]) == cli.EXIT_OK
    assert "tightened" not in capsys.readouterr().out
    assert {path: path.stat().st_mode & 0o777 for path in loose} == loose


def test_sync_twice_status_curate(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = str(initialised.config_path)
    repo = initialised.docs_repo
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    first = capsys.readouterr().out
    assert "commit " in first and "source: full_enumeration · complete" in first
    assert cli.main(["--config", cfg, "sync"]) == cli.EXIT_OK  # --config before the subcommand too
    assert "commit none" in capsys.readouterr().out
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "1"
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    status = capsys.readouterr().out
    assert "source (local, live): baseline complete" in status and "lock: free" in status
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_OK
    assert "0 blocking" in capsys.readouterr().out
    assert cli.main(["sync", "--mode", "dry_run", "--config", cfg]) == cli.EXIT_OK  # hidden, still parses
    assert "mode dry_run" in capsys.readouterr().out
    assert cli.main(["reconcile", "--config", cfg]) == cli.EXIT_OK
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "1"


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_page_the_land_gate_cannot_read_names_its_chmod_and_the_sync_says_it_was_blocked_c3227(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 47 C3227, ruling 212: a mode-000 page read ``unreadable file``, the run line ``commit none
    (no content change)`` and the NEXT the loop's baseline step, as if the sync had landed. The finding names
    the chmod, the run line the block, and the NEXT the block and that fix, in STATE.md's ``## Next`` too,
    the same words but where the BLOCKING lines are; after the chmod the next sync commits."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    repo, page = initialised.docs_repo, _a_mirror_page(initialised)
    rel = page.relative_to(repo).as_posix()
    page.write_text(page.read_text(encoding="utf-8") + "\n", encoding="utf-8")  # dirty, so the gate lints it
    page.chmod(0)
    capsys.readouterr()
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    finally:
        page.chmod(0o600)
    out = capsys.readouterr().out.splitlines()
    run_line = next(x for x in out if x.startswith("run "))
    assert " · commit none (blocked by the land gate) · " in run_line, run_line
    fix = (
        "the page cannot be read (permission denied): agentsync wrote it; restore its read bit with "
        f"`chmod 600 {doctor._shell_path(page)}` (the person's or the agent's step; the content is untouched)"
    )
    assert f"  BLOCKING FRONTMATTER {rel}: {fix}, then sync again" in out, out
    [next_line] = [x for x in out if x.startswith(loop.NEXT_PREFIX)]
    assert next_line == (
        "NEXT: the land gate blocked this sync's commit (1 blocking finding, the BLOCKING lines above): "
        f"{rel}: {fix}; then run `~/.local/bin/agentsync sync`"
    )
    state = (repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert next_line.replace("lines above", "lines under ## Lint findings") in state.splitlines()
    assert state.index("## Next") < state.index("## Lint findings")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert re.search(r" · commit [0-9a-f]{12} · ", capsys.readouterr().out)
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "2"


def test_a_sync_that_fails_after_the_land_gate_passed_never_says_the_gate_blocked_it_c3227(
    initialised: Config,
    local_source_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B13 round 47 C3227: a cycle that raises carries a blocking ``CYCLE`` finding, so keying on blocking
    findings made a commit that failed after the gate passed read ``commit none (blocked by the land gate)``
    and a NEXT naming the gate. Only the gate's own block does."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    (local_source_dir / "projects" / "sample.txt").write_text("changed before a failed commit\n")

    def locked(*_a: object, **_k: object) -> None:
        raise GitError(["commit"], 128, "fatal: database is locked")

    monkeypatch.setattr(gitops, "commit_cycle", locked)
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    run_line = next(x for x in out.splitlines() if x.startswith("run "))
    # B13 round 48 C3416, ruling 222: the run line says the cycle failed, never `no content change`
    assert " · commit none (the cycle failed) · " in run_line, run_line
    assert "no content change" not in run_line, run_line
    assert "BLOCKING CYCLE -: cycle failed: git commit failed (128): fatal: database is locked" in out, out
    assert "land gate" not in out, out
    # B13 round 48 C3409, ruling 222: the step is the failure's, on the screen and in STATE.md, never the
    # loop's (which read as if the sync had landed)
    step = (
        "this sync failed before its commit landed (the BLOCKING CYCLE line above): cycle failed: git commit "
        "failed (128): fatal: database is locked; fixing it is the person's, not a step for the agent; once "
        "that is fixed, run `~/.local/bin/agentsync sync`"
    )
    assert [x for x in out.splitlines() if x.startswith(loop.NEXT_PREFIX)] == [loop.NEXT_PREFIX + step]
    state = (initialised.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert "land gate" not in state
    assert loop.NEXT_PREFIX + step.replace("line above", "line under ## Lint findings") in state.splitlines()
    # B13 round 48 C3531, ruling 223: a cycle failure is never the land gate's block, so status keeps none;
    # B13 round 49 C3671, ruling 239: it FAILs the failure itself, last_run.cycle, its NEXT that check's
    rc, lines = _status(cfg, capsys)
    assert [ln for ln in lines if " last_run.land_gate " in ln] == [
        "[ok  ] last_run.land_gate"
        + " " * (_name_width(lines) - 18)
        + " — no sync's commit is held by the land gate"
    ], lines
    assert rc == cli.EXIT_FAILED, lines
    assert [ln.split()[1] for ln in lines if ln.startswith("[FAIL] ")] == ["last_run.cycle"], lines
    assert [ln for ln in lines if ln.startswith(loop.NEXT_PREFIX)] == [
        "NEXT: the last_run.cycle check failed: do what the fix on its [FAIL] line below says"
    ], lines
    with manifest_mod.Manifest(initialised.state_paths.db) as manifest:
        assert manifest.get_meta(cycle_mod.LAND_GATE_BLOCK_META) is None


@pytest.mark.parametrize(
    ("step", "cmd", "stderr"),
    [
        ("tag_published", "tag", "fatal: cannot lock ref 'refs/tags/published'"),
        ("head_tree_sha", "rev-parse", "fatal: unable to read tree"),
    ],
)
def test_a_commit_that_landed_before_the_cycle_failed_is_named_with_its_own_step_c3614(
    initialised: Config,
    local_source_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    cmd: str,
    stderr: str,
) -> None:
    """B13 round 49 C3614 with C3642, ruling 239: a step after ``commit_cycle`` landed the commit (the
    ``published`` tag, the tree sha) raised an ordinary GitError, and the run line read ``commit none (the
    cycle failed)``, the NEXT ``failed before its commit landed``, STATE.md ``commit: none``, the runs row a
    null sha. The cycle keeps two facts, that it raised and the sha that landed: the run line names the sha
    and that the cycle failed after it, the NEXT is that step (never the loop's, as C3409 had it), STATE.md
    says the same and the runs row holds the sha; the next sync heals the tag."""
    cfg = str(initialised.config_path)
    repo = initialised.docs_repo
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    (local_source_dir / "projects" / "sample.txt").write_text("changed before a failed tag\n")
    landed: list[str] = []
    commit_cycle = gitops.commit_cycle

    def commit_then_mark(*a: Any, **k: Any) -> str | None:
        sha = commit_cycle(*a, **k)
        landed.append(sha or "")
        return sha

    real = getattr(gitops, step)

    def fails_after_the_commit(*a: Any, **k: Any) -> Any:
        if landed:
            raise GitError([cmd], 128, stderr)
        return real(*a, **k)

    monkeypatch.setattr(gitops, "commit_cycle", commit_then_mark)
    monkeypatch.setattr(gitops, step, fails_after_the_commit)
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "2"
    head = git(repo, "rev-parse", "HEAD").strip()
    run_line = next(x for x in out.splitlines() if x.startswith("run "))
    assert f" · commit {head[:12]} (landed, then the cycle failed) · " in run_line, run_line
    assert "failed before its commit landed" not in out, out
    why = f"cycle failed: git {cmd} failed (128): {stderr}"
    assert f"BLOCKING CYCLE -: {why}" in out, out
    want = (
        f"this sync's commit {head[:12]} landed, then the sync failed (the BLOCKING CYCLE line above): "
        f"{why}; {loop.CYCLE_OWNER_CLAUSE}; once that is fixed, run `~/.local/bin/agentsync sync`"
    )
    assert [x for x in out.splitlines() if x.startswith(loop.NEXT_PREFIX)] == [loop.NEXT_PREFIX + want]
    state = (repo / "_sync" / "STATE.md").read_text(encoding="utf-8").splitlines()
    assert loop.NEXT_PREFIX + want.replace("line above", "line under ## Lint findings") in state, state
    [run] = [ln for ln in state if ln.startswith("run: ")]
    assert run.endswith(f" · commit: {head[:12]} (landed, then the cycle failed)"), run
    with manifest_mod.Manifest(initialised.state_paths.db) as manifest:
        assert manifest.last_runs(1)[0][2:] == ("failed", head)
    monkeypatch.undo()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert git(repo, "rev-parse", "published^{commit}").strip() == head


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into a mode-500 folder")
def test_a_commit_git_refuses_names_gits_own_error_never_the_cut_argv_c3705(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3705, ruling 239: with ``.git/refs/heads`` read-only the commit failed, and the CYCLE
    finding, the NEXT and STATE.md read ``cycle failed: git commit -q --no-verify ... -- :(literal)mirror
    ...``, the argv cut at 300 characters before git's own error. They read ``git commit failed (128):``
    and git's last ``fatal:`` line, the home folder as ``~/``, and never a pathspec."""
    cfg = str(initialised.config_path)
    repo = initialised.docs_repo
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    (local_source_dir / "projects" / "sample.txt").write_text("changed before a refused commit\n")
    heads = repo / ".git" / "refs" / "heads"
    capsys.readouterr()
    heads.chmod(0o500)
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    finally:
        heads.chmod(0o700)
    out = capsys.readouterr().out.splitlines()
    state = (repo / "_sync" / "STATE.md").read_text(encoding="utf-8").splitlines()
    why = "cycle failed: git commit failed (128): fatal: cannot lock ref 'HEAD': Unable to create '~/"
    [finding] = [x for x in out if x.startswith("  BLOCKING CYCLE -: ")]
    [next_line] = [x for x in out if x.startswith(loop.NEXT_PREFIX)]
    [state_next] = [x for x in state if x.startswith(loop.NEXT_PREFIX)]
    home = str(Path.home())
    for line in (finding, next_line, state_next):
        assert why in line, line
        assert "main.lock': Permission denied" in line, line
        assert ":(literal)" not in line and home not in line and os.path.realpath(home) not in line, line


def test_a_git_failure_reads_its_command_code_and_last_fatal_line_the_traceback_its_argv_c3705() -> None:
    """B13 round 49 C3705: the CYCLE finding takes ``GitError.brief``, the subcommand, the code and git's last
    ``fatal:`` or ``error:`` line (else its last line), the home folder as ``~/`` in either spelling, while
    ``str()`` keeps the whole argv for the logged traceback; any other exception keeps its text."""
    home = str(Path.home())
    stderr = (
        f"warning: x\nfatal: cannot lock ref 'HEAD': Unable to create '{home}/d/.git/refs/heads/main.lock'"
        "\nhint: retry\n"
    )
    exc = GitError(["commit", "-q", "--", ":(literal)mirror"], 128, stderr)
    want = (
        "git commit failed (128): fatal: cannot lock ref 'HEAD': Unable to create "
        "'~/d/.git/refs/heads/main.lock'"
    )
    assert cycle_mod._failure_words(exc) == exc.brief() == want
    assert str(exc).startswith("git commit -q -- :(literal)mirror failed (128): warning: x")
    real = os.path.realpath(home)
    assert (
        GitError(["add"], 1, f"error: {real}/x: denied\nfatal: done\n").brief()
        == "git add failed (1): fatal: done"
    )
    assert (
        GitError(["add"], 1, f"error: {real}/x: denied\n").brief() == "git add failed (1): error: ~/x: denied"
    )
    assert GitError(["tag"], 1, "just words\n\n").brief() == "git tag failed (1): just words"
    assert GitError(["tag"], 124, "").brief() == "git tag failed (124)"
    assert cycle_mod._failure_words(ValueError("plain")) == "plain"
    assert cycle_mod._failure_words(ValueError()) == "ValueError()"


_LOCKED = "cycle failed: git commit failed (128): fatal: database is locked"
_SYNC = "run `~/.local/bin/agentsync sync`"


@pytest.mark.parametrize("end", ["blocked", "failed", "committed", "unchanged", "landed"])
def test_every_output_names_one_cause_for_each_way_a_sync_ends_c3671(
    initialised: Config,
    local_source_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    end: str,
) -> None:
    """B13 round 49 C3671, ruling 239: after a sync whose cycle raised before its commit landed, status
    exited 0 with the loop's step, so the failure was named by the sync, its JSON and STATE.md only. One
    cause in every output, for each way a sync ends: the run line, the text NEXT, sync --json's outcome and
    next, STATE.md's Next, status's NEXT and exit code, and its ``last_run.cycle`` row, which FAILs only
    while a failure that committed nothing stands (``landed``: the commit landed, then the cycle raised,
    C3614, so nothing is kept)."""
    cfg = str(initialised.config_path)
    repo = initialised.docs_repo
    sample = local_source_dir / "projects" / "sample.txt"
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    before, _ = _status(cfg, capsys)
    tagged = "fatal: cannot lock ref 'refs/tags/published'"

    def locked(*_a: object, **_k: object) -> None:
        raise GitError(["commit"], 128, "fatal: database is locked")

    def tag_locked(*_a: object, **_k: object) -> None:
        raise GitError(["tag"], 128, tagged)

    page = _a_mirror_page(initialised)
    edits = iter(range(2))

    def setup() -> None:
        if end == "blocked":
            page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
        elif end in ("failed", "committed", "landed"):
            sample.write_text(f"changed {next(edits)}\n")

    if end == "failed":
        monkeypatch.setattr(gitops, "commit_cycle", locked)
    elif end == "landed":
        monkeypatch.setattr(gitops, "tag_published", tag_locked)
    setup()
    rc = cli.main(["sync", "--config", cfg])
    out = capsys.readouterr().out.splitlines()
    head = git(repo, "rev-parse", "HEAD").strip()[:12]
    commit = {
        "blocked": "none (blocked by the land gate)",
        "failed": "none (the cycle failed)",
        "committed": head,
        "unchanged": "none (no content change)",
        "landed": f"{head} (landed, then the cycle failed)",
    }[end]
    held = {
        "blocked": "the land gate blocked this sync's commit (1 blocking finding, the BLOCKING lines "
        "above): ",
        "failed": f"this sync failed before its commit landed (the BLOCKING CYCLE line above): {_LOCKED}; "
        f"{loop.CYCLE_OWNER_CLAUSE}; once that is fixed, {_SYNC}",
        "landed": f"this sync's commit {head} landed, then the sync failed (the BLOCKING CYCLE line above): "
        f"cycle failed: git tag failed (128): {tagged}; {loop.CYCLE_OWNER_CLAUSE}; once that is fixed, "
        f"{_SYNC}",
    }.get(end)
    assert rc == (cli.EXIT_OK if held is None else cli.EXIT_FAILED), out
    run_line = next(x for x in out if x.startswith("run "))
    assert f" · commit {commit} · " in run_line, run_line
    [sync_next] = [x for x in out if x.startswith(loop.NEXT_PREFIX)]
    state = (repo / "_sync" / "STATE.md").read_text(encoding="utf-8").splitlines()
    state_next = state[state.index("## Next") + 2]
    if held is None:
        for said in (sync_next, state_next):
            assert "failed" not in said and "land gate" not in said, said
    else:
        assert sync_next.startswith(loop.NEXT_PREFIX + held), sync_next
        assert state_next.startswith(loop.NEXT_PREFIX + held.replace(" above", " under ## Lint findings")), (
            state_next
        )
    rc, lines = _status(cfg, capsys)
    fails = [ln for ln in lines if ln.startswith("[FAIL] ")]
    [status_next] = [ln for ln in lines if ln.startswith(loop.NEXT_PREFIX)]
    [row] = [ln for ln in lines if ln.startswith("[") and " last_run.cycle " in ln]
    shown = "~/" + (repo / "_sync" / "STATE.md").relative_to(Path.home()).as_posix()
    if end in ("blocked", "failed"):
        check = "last_run.land_gate" if end == "blocked" else "last_run.cycle"
        assert rc == cli.EXIT_FAILED and [f.split()[1] for f in fails] == [check], lines
        assert status_next == f"NEXT: the {check} check failed: do what the fix on its [FAIL] line below says"
    else:
        assert rc == before and not fails, lines
        assert status_next == sync_next or held is not None, (status_next, sync_next)
    if end == "failed":
        run = re.match(r"run (\d+) · ", run_line)
        assert run is not None
        assert row == (
            "[FAIL] last_run.cycle"
            + " " * (_name_width(lines) - 14)
            + f" — run {run[1]} failed before its commit landed; no sync has ended without failing since"
            + f" (fix: the last sync failed before its commit landed (the BLOCKING CYCLE line under ## Lint "
            f"findings in {shown}): {_LOCKED}; {loop.CYCLE_OWNER_CLAUSE}; once that is fixed, {_SYNC})"
        ), row
    else:
        assert row == (
            "[ok  ] last_run.cycle" + " " * (_name_width(lines) - 14) + " — no sync's cycle failure stands"
        ), row
    setup()
    cli.main(["sync", "--config", cfg, "--json"])
    doc = json.loads(capsys.readouterr().out)
    outcome = {"landed": "failed"}.get(end, end)
    assert doc["outcome"] == outcome, doc
    assert (doc["run"]["commit"] is None) == (end in ("blocked", "failed", "unchanged")), doc
    first = doc["next"][0]["when"]
    if held is None:
        assert "failed" not in first and "land gate" not in first, doc["next"]
    else:
        head = git(repo, "rev-parse", "HEAD").strip()[:12]
        if end == "landed":
            held = held.replace(held.split(" landed")[0], f"this sync's commit {head}")
        assert first.startswith(held.replace(" above", " in this document's findings")), first


def test_a_failure_that_changed_nothing_is_cleared_by_a_healthy_sync_with_no_commit_c3671(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 49 C3671 (makes worse True for clearing only on a commit): a cycle that raised on a run with
    no change leaves a clean tree, _sync/STATE.md being gitignored, so the next healthy sync commits nothing.
    It clears the kept failure all the same: status's last_run.cycle reads [ok] and status exits as before.
    The FAIL is not install-blocking: its fix ends in a sync, install.sh's first sync."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    before, _ = _status(cfg, capsys)

    def refused(*_a: object, **_k: object) -> None:
        raise OSError("the quarantine could not be written")

    monkeypatch.setattr(cycle_mod.Publisher, "write_quarantine", refused)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert " · commit none (the cycle failed) · 0 changes" in capsys.readouterr().out
    rc, lines = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED and [ln.split()[1] for ln in lines if ln.startswith("[FAIL] ")] == [
        "last_run.cycle"
    ], lines
    [result] = doctor._check_last_run_cycle(initialised)
    assert result.severity is doctor.Severity.ERROR and not result.ok
    assert cli._blocks_install(result) is False
    monkeypatch.undo()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert " · commit none (no content change) · " in capsys.readouterr().out
    rc, lines = _status(cfg, capsys)
    assert rc == before and not [ln for ln in lines if ln.startswith("[FAIL] ")], lines
    assert doctor._check_last_run_cycle(initialised) == [doctor._ok("last_run.cycle", doctor.CYCLE_CLEAR)]
    with manifest_mod.Manifest(initialised.state_paths.db) as manifest:
        assert manifest.get_meta(cycle_mod.CYCLE_FAILURE_META) is None


def test_after_a_block_and_then_a_failure_before_the_gate_status_names_the_failure_first_c3671(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 49 C3671, ruling 239: last_run.cycle is checked before last_run.land_gate, so after a blocked
    sync and then one that raised before its gate status's NEXT names the newer run's cause, as that sync
    did; both FAIL, since the block still stands (C3640)."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    page = _a_mirror_page(initialised)
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED

    def refused(*_a: object, **_k: object) -> None:
        raise OSError("the quarantine could not be written")

    monkeypatch.setattr(cycle_mod.Publisher, "write_quarantine", refused)
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    [sync_next] = [x for x in capsys.readouterr().out.splitlines() if x.startswith(loop.NEXT_PREFIX)]
    assert sync_next.startswith("NEXT: this sync failed before its commit landed"), sync_next
    rc, lines = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED
    assert [ln.split()[1] for ln in lines if ln.startswith("[FAIL] ")] == [
        "last_run.cycle",
        "last_run.land_gate",
    ], lines
    assert [ln for ln in lines if ln.startswith(loop.NEXT_PREFIX)] == [
        "NEXT: the last_run.cycle check failed: do what the fix on its [FAIL] line below says"
    ], lines


def test_a_kept_cycle_failure_reads_back_only_a_run_and_a_message_c3671() -> None:
    """``cycle.CycleFailure`` round-trips its meta value and refuses any other shape."""
    kept = cycle_mod.CycleFailure(3, "cycle failed: x")
    assert cycle_mod.CycleFailure.from_meta(kept.to_meta()) == kept
    for raw in (
        None,
        "",
        "{",
        "[]",
        '{"run": true, "message": "m"}',
        '{"run": 3}',
        '{"run": 3, "message": ""}',
    ):
        assert cycle_mod.CycleFailure.from_meta(raw) is None, raw


def _name_width(lines: Sequence[str]) -> int:
    """The width status pads its check names to, read from its ``[tag] name — detail`` lines."""
    return max(len(m[1]) for ln in lines if (m := re.match(r"\[(?:ok  |FAIL|warn|info)\] (\S+ *) — ", ln)))


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_status_after_a_sync_the_land_gate_blocked_fails_with_the_syncs_step_c3531(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 48 C3531 with C3457, ruling 223: after a sync the land gate blocked, status printed the
    loop's step (a baseline question) and exited 0, so it and the setup report's Loop line hid the block. The
    block is kept in the manifest; while it stands status FAILs ``last_run.land_gate`` (exit 1, not
    install-blocking), its fix the sync's own step for the last sync, pointing at STATE.md's ``## Lint
    findings``; the next sync that commits clears it and status reads as before."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    before, _ = _status(cfg, capsys)
    repo, page = initialised.docs_repo, _a_mirror_page(initialised)
    page.write_text(page.read_text(encoding="utf-8") + "\n", encoding="utf-8")  # dirty, so the gate lints it
    page.chmod(0)
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    finally:
        page.chmod(0o600)
    out = capsys.readouterr().out.splitlines()
    run = re.match(r"run (\d+) · ", next(x for x in out if x.startswith("run ")))
    assert run is not None, out
    [sync_next] = [x for x in out if x.startswith(loop.NEXT_PREFIX)]
    assert sync_next.startswith(
        "NEXT: the land gate blocked this sync's commit (1 blocking finding, the BLOCKING"
    )
    rc, lines = _status(cfg, capsys)
    text = "\n".join(lines)
    assert rc == cli.EXIT_FAILED, text
    [fail] = [ln for ln in lines if ln.startswith("[FAIL] ")]
    head, fix = fail.split(" (fix: ", 1)
    assert re.fullmatch(r"\[FAIL\] last_run\.land_gate +— (.*)", head) is not None, fail
    assert head.endswith(
        f"— run {run[1]}'s commit was blocked by the land gate (1 blocking finding); no sync has passed the "
        "gate since"
    ), head
    state = "~/" + (repo / "_sync" / "STATE.md").relative_to(Path.home()).as_posix()
    assert (
        fix
        == sync_next.removeprefix(loop.NEXT_PREFIX)
        .replace("this sync's commit", "the last sync's commit")
        .replace("the BLOCKING lines above", f"the BLOCKING lines under ## Lint findings in {state}")
        + ")"
    ), fix
    assert [ln for ln in lines if ln.startswith(loop.NEXT_PREFIX)] == [
        "NEXT: the last_run.land_gate check failed: do what the fix on its [FAIL] line below says"
    ], text
    [result] = doctor._check_last_run_land_gate(initialised)
    assert result.severity is doctor.Severity.ERROR and not result.ok
    assert cli._blocks_install(result) is False
    # the chmod is done: the next sync commits, and status reads as it did before the block
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert re.search(r" · commit [0-9a-f]{12} · ", capsys.readouterr().out)
    rc, lines = _status(cfg, capsys)
    assert rc == before, lines
    assert [ln for ln in lines if " last_run.land_gate " in ln] == [
        "[ok  ] last_run.land_gate"
        + " " * (_name_width(lines) - 18)
        + " — no sync's commit is held by the land gate"
    ], lines
    assert not [ln for ln in lines if ln.startswith("[FAIL] ")], lines


def test_status_names_the_finding_the_blocked_syncs_next_named_c3643(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3643, ruling 239: the report sorts its findings blocking first, then by code and path,
    and the sync's NEXT names the first, but the kept block took the first in collection order, where the
    symlink lint runs first: a sync blocked by a symlink at ``topics/escape`` and a hand-edited page gave a
    NEXT naming the page and a status naming the symlink. Both read one order, so the record names the page
    and status's fix is the sync's NEXT for the last sync."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    repo, page = initialised.docs_repo, _a_mirror_page(initialised)
    rel = page.relative_to(repo).as_posix()
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    (repo / "topics").mkdir(exist_ok=True)
    (repo / "topics" / "escape").symlink_to(Path.home())
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out.splitlines()
    assert any(x.startswith("  BLOCKING SYMLINK topics/escape: ") for x in out), out
    [sync_next] = [x for x in out if x.startswith(loop.NEXT_PREFIX)]
    # B13 round 49 C3713: the step names both, the page's checkout first, then the symlink's no-fix words
    assert "lines above): put back 1 hand-edited page with " in sync_next, sync_next
    assert f"checkout HEAD -- '{rel}')" in sync_next and "; topics/escape: " in sync_next, sync_next
    with manifest_mod.Manifest(initialised.state_paths.db) as manifest:
        block = cycle_mod.LandGateBlock.from_meta(manifest.get_meta(cycle_mod.LAND_GATE_BLOCK_META))
    assert block is not None and (block.code, block.path, block.count) == ("FRONTMATTER", rel, 2), block
    _, lines = _status(cfg, capsys)
    [fail] = [ln for ln in lines if ln.startswith("[FAIL] last_run.land_gate ")]
    state = "~/" + (repo / "_sync" / "STATE.md").relative_to(Path.home()).as_posix()
    assert fail.split(" (fix: ", 1)[1] == (
        sync_next.removeprefix(loop.NEXT_PREFIX)
        .replace("this sync's commit", "the last sync's commit")
        .replace("the BLOCKING lines above", f"the BLOCKING lines under ## Lint findings in {state}")
        + ")"
    ), fail


def _pages(config: Config) -> list[Path]:
    return sorted(p for p in (config.docs_repo / "mirror").rglob("*.md") if p.name != "CLAUDE.md")


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_blocked_run_names_every_page_and_command_in_every_output_c3713(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3713, ruling 239 (and its regressions rule): with two blocking pages the sync's NEXT,
    sync --json's ``next``, STATE.md's Next and status's fix gave the first page's command only, so the agent
    fixed one page a run. One page this account cannot read and one hand-edited page give one step naming
    both, a chmod 600 group and a checkout group with their owners' words, then the sync, alike in every
    output; the JSON's commands, run through ``sh -c``, let the next sync land."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    repo = initialised.docs_repo
    locked, edited = _pages(initialised)[:2]
    locked.write_text(locked.read_text(encoding="utf-8") + "\n", encoding="utf-8")  # dirty, so it is linted
    edited.write_text(edited.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    locked.chmod(0)
    capsys.readouterr()
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        out = capsys.readouterr().out.splitlines()
        rc, lines = _status(cfg, capsys)
        assert cli.main(["sync", "--config", cfg, "--json"]) == cli.EXIT_FAILED
        doc = json.loads(capsys.readouterr().out)
    finally:
        locked.chmod(0o600)
    rel = edited.relative_to(repo).as_posix()
    chmod = f"chmod 600 {doctor._shell_path(locked)}"
    checkout = (
        f"(umask 077 && git --literal-pathspecs -C {doctor._shell_path(repo)} checkout HEAD -- '{rel}')"
    )
    step = (
        "the land gate blocked this sync's commit (2 blocking findings, the BLOCKING lines above): "
        f"restore the read bit of 1 page with `{chmod}` (the person's or the agent's step; the content is "
        f"untouched); put back 1 hand-edited page with `{checkout}` (the agent's step: it puts back "
        "agentsync's own page and discards only the hand edit); then run `~/.local/bin/agentsync sync`"
    )
    assert [x for x in out if x.startswith(loop.NEXT_PREFIX)] == [loop.NEXT_PREFIX + step], out
    state_md = repo / "_sync" / "STATE.md"
    state = "~/" + state_md.relative_to(Path.home()).as_posix()
    assert rc == cli.EXIT_FAILED
    [fail] = [ln for ln in lines if ln.startswith("[FAIL] last_run.land_gate ")]
    assert fail.split(" (fix: ", 1)[1] == (
        step.replace("this sync's commit", "the last sync's commit").replace(
            "the BLOCKING lines above", f"the BLOCKING lines under ## Lint findings in {state}"
        )
        + ")"
    ), fail
    # the JSON's run is blocked too, so STATE.md's Next is that run's: the same step, where its lines are
    assert loop.NEXT_PREFIX + step.replace("lines above", "lines under ## Lint findings") in (
        state_md.read_text(encoding="utf-8").splitlines()
    )
    assert [(s["command"], s["argv"]) for s in doc["next"]] == [
        (chmod, ["/bin/sh", "-c", chmod]),
        (checkout, ["/bin/sh", "-c", checkout]),
        ("~/.local/bin/agentsync sync", cli._argv("~/.local/bin/agentsync sync")),
    ], doc["next"]
    assert doc["next"][0]["when"] == step.replace("lines above", f"lines {cli.IN_THIS_DOCUMENT}")
    for s in doc["next"][:2]:
        subprocess.run(s["argv"], check=True)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert re.search(r" · commit [0-9a-f]{12} · ", capsys.readouterr().out)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_under_install_sh_a_held_sync_prints_its_step_alone_on_a_held_step_line_c3824(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 50 C3824 with C3911, ruling 249: install.sh runs the first sync under
    AGENTSYNC_NO_NEXT_HINT=1, which drops the NEXT line that carried the land gate's step, so step 2 never
    named the gate. The real sync, under that env, prints the step alone on one ``held step: `` line (none of
    the prefixes the prompt hands out), with no NEXT, WAITING ON YOU or note line; with the hint on it prints
    no such line, and a cycle failure under the env stays silent."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    repo = initialised.docs_repo
    locked, edited = _pages(initialised)[:2]
    locked.write_text(locked.read_text(encoding="utf-8") + "\n", encoding="utf-8")  # dirty, so it is linted
    edited.write_text(edited.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    locked.chmod(0)
    capsys.readouterr()
    monkeypatch.setenv(cli.NO_NEXT_HINT_ENV, "1")
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        out = capsys.readouterr().out.splitlines()
        monkeypatch.delenv(cli.NO_NEXT_HINT_ENV)
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        hinted = capsys.readouterr().out.splitlines()
    finally:
        locked.chmod(0o600)
    rel = edited.relative_to(repo).as_posix()
    chmod = f"chmod 600 {doctor._shell_path(locked)}"
    checkout = (
        f"(umask 077 && git --literal-pathspecs -C {doctor._shell_path(repo)} checkout HEAD -- '{rel}')"
    )
    step = (
        "the land gate blocked this sync's commit (2 blocking findings, the BLOCKING lines above): "
        f"restore the read bit of 1 page with `{chmod}` (the person's or the agent's step; the content is "
        f"untouched); put back 1 hand-edited page with `{checkout}` (the agent's step: it puts back "
        "agentsync's own page and discards only the hand edit); then run `~/.local/bin/agentsync sync`"
    )
    assert loop.HELD_STEP_PREFIX == "held step: "
    assert [x for x in out if x.startswith(loop.HELD_STEP_PREFIX)] == [loop.HELD_STEP_PREFIX + step], out
    prefixes = (loop.NEXT_PREFIX, loop.WAIT_PREFIX, loop.NOTE_PREFIX, "[warn]")
    assert not [x for x in out if x.startswith(prefixes)], out
    assert sum(x.startswith("  BLOCKING FRONTMATTER ") for x in out) == 2, out
    assert not [x for x in hinted if x.startswith(loop.HELD_STEP_PREFIX)], hinted
    assert [x for x in hinted if x.startswith(loop.NEXT_PREFIX)] == [loop.NEXT_PREFIX + step], hinted
    subprocess.run(["/bin/sh", "-c", checkout], check=True)

    def refuse(*_a: object, **_k: object) -> None:
        raise OSError("the commit could not be made")

    monkeypatch.setenv(cli.NO_NEXT_HINT_ENV, "1")
    monkeypatch.setattr(cycle_mod.gitops, "commit_cycle", refuse)
    assert cli.main(["sync", "--config", cfg]) != cli.EXIT_OK
    failed = capsys.readouterr().out.splitlines()
    assert any("commit none (the cycle failed)" in x for x in failed), failed
    assert not [x for x in failed if x.startswith((loop.HELD_STEP_PREFIX, *prefixes))], failed


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_two_unreadable_pages_take_one_chmod_and_the_next_sync_lands_c3713(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3713, ruling 239: two mode-000 pages gave a NEXT with the first page's chmod alone, so
    a second blocked run followed. Both pages are one ``chmod 600``, and running it lets the next sync
    land."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    pages = _pages(initialised)[:2]
    for page in pages:
        page.write_text(page.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        page.chmod(0)
    capsys.readouterr()
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    finally:
        for page in pages:
            page.chmod(0o600)
    [next_line] = [x for x in capsys.readouterr().out.splitlines() if x.startswith(loop.NEXT_PREFIX)]
    chmod = "chmod 600 " + " ".join(doctor._shell_path(p) for p in pages)
    assert f"read bit of 2 pages with `{chmod}` (the person's" in next_line, next_line
    for page in pages:
        page.chmod(0)
    subprocess.run(["/bin/sh", "-c", chmod], check=True)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert re.search(r" · commit [0-9a-f]{12} · ", capsys.readouterr().out)


def test_a_run_that_fails_before_the_gate_keeps_the_blocked_runs_lines_and_says_so_c3640(
    initialised: Config,
    local_source_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B13 round 49 C3640, ruling 239 (makes worse True for clearing the record later): after a blocked run, a
    run that raised before its gate left the record, and status's fix still said ``the last sync's commit``
    with its BLOCKING lines under ``## Lint findings``, which by then held only the new run's CYCLE line. The
    record stays; STATE.md shows the blocked run's lines under ``## Land gate block (run N)``, and status's
    fix says first that a later sync failed before the gate, then ``run N's`` commit and that section. A run
    whose gate passes still clears it, even when its commit then fails."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    repo = initialised.docs_repo
    pages = _pages(initialised)[:2]
    for page in pages:
        page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out.splitlines()
    blocked = re.match(r"run (\d+) · ", next(x for x in out if x.startswith("run ")))
    assert blocked is not None, out
    run = blocked[1]
    [first_next] = [x for x in out if x.startswith(loop.NEXT_PREFIX)]
    state_md = repo / "_sync" / "STATE.md"
    blocking = [
        ln for ln in state_md.read_text(encoding="utf-8").splitlines() if ln.startswith("- BLOCKING ")
    ]
    assert len(blocking) == 2, blocking

    def broken(_self: object) -> None:
        raise RuntimeError("the Contoso share went away")

    with monkeypatch.context() as mp:
        mp.setattr(cycle_mod._Cycle, "_put_back_deleted_pages", broken)
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()
    text = state_md.read_text(encoding="utf-8").splitlines()
    heading = f"## Land gate block (run {run})"
    at = text.index(heading)
    assert text[at + 2 : at + 4] == blocking, text
    assert "- BLOCKING CYCLE `-`: `cycle failed: the Contoso share went away`" in text, text
    rc, lines = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED
    [fail] = [ln for ln in lines if ln.startswith("[FAIL] last_run.land_gate ")]
    shown = "~/" + state_md.relative_to(Path.home()).as_posix()
    assert fail.split(" (fix: ", 1)[1] == (
        "a later sync failed before the gate (its BLOCKING CYCLE line is under ## Lint findings in "
        f"{shown}); "
        + first_next.removeprefix(loop.NEXT_PREFIX)
        .replace("this sync's commit", f"run {run}'s commit")
        .replace("the BLOCKING lines above", f"the BLOCKING lines under {heading} in {shown}")
        + ")"
    ), fail
    # the gate passes on the next run and its commit fails: the record is gone, and so is the section
    subprocess.run(["git", "-C", str(repo), "checkout", "--", *(str(p) for p in pages)], check=True)
    (local_source_dir / "projects" / "sample.txt").write_text("changed before a failed commit\n")

    def locked(*_a: object, **_k: object) -> None:
        raise GitError(["commit"], 128, "fatal: database is locked")

    monkeypatch.setattr(gitops, "commit_cycle", locked)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()
    with manifest_mod.Manifest(initialised.state_paths.db) as manifest:
        assert manifest.get_meta(cycle_mod.LAND_GATE_BLOCK_META) is None
    assert "## Land gate block" not in state_md.read_text(encoding="utf-8")
    _, lines = _status(cfg, capsys)
    assert not [ln for ln in lines if ln.startswith("[FAIL] last_run.land_gate ")], lines


def test_a_newer_run_that_never_ended_keeps_status_on_the_blocked_runs_plain_step_c3640(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3640 review: any newer runs row read as "a later sync failed before the gate", but a run
    still running, or one the next run marked aborted after a kill, wrote no STATE.md and named no failure.
    Only a newer run that ended failed takes that wording; a running or aborted row keeps the plain form."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    page = _a_mirror_page(initialised)
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()
    [plain] = doctor._check_last_run_land_gate(initialised)
    assert plain.fix is not None and plain.fix.startswith("the land gate blocked the last sync's commit"), (
        plain
    )
    with manifest_mod.Manifest(initialised.state_paths.db) as manifest:
        aborted = manifest.begin_run(CycleMode.POLL, host="h", pid=1)
        manifest.finish_run(aborted, status="aborted", commit_sha=None, counts={})
        manifest.begin_run(CycleMode.POLL, host="h", pid=2)  # still running
    assert doctor._check_last_run_land_gate(initialised) == [plain]
    with manifest_mod.Manifest(initialised.state_paths.db) as manifest:
        manifest.finish_run(aborted + 1, status="aborted", commit_sha=None, counts={})
    assert doctor._check_last_run_land_gate(initialised) == [plain]


@pytest.mark.parametrize("kind", ["hand-edited", "unreadable", "other"])
def test_a_block_row_an_older_build_wrote_gives_the_findings_rebuilt_command_c3612(
    initialised: Config, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    """B13 round 49 C3612 review: a land gate block row an older build wrote has no ``command``, so status's
    fix for a hand-edited or unreadable page ended in "nothing to run" though the finding is fixable. The
    command is rebuilt from the finding's code, page and the words lints opens it with, the checkout or the
    chmod 600 lints builds, then the sync; any other finding keeps LAND_GATE_NO_FIX."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    repo = initialised.docs_repo
    rel = _a_mirror_page(initialised).relative_to(repo).as_posix()
    command = {
        "hand-edited": lints._checkout_advice(repo, rel),
        "unreadable": f"chmod 600 {doctor._shell_path(repo / rel)}",
        "other": None,
    }[kind]
    message = {
        "hand-edited": "body does not match rendered_sha256: mirror/ is written only by agentsync (hand "
        f"edit?); restore it with `{command}` {lints.CHECKOUT_OWNER}",
        "unreadable": "the page cannot be read (permission denied): agentsync wrote it; restore its read bit "
        f"with `{command}` {lints._CHMOD_OWNER}, then sync again",
        "other": "status deleted but the body is not a tombstone stub",
    }[kind]
    old = {"run": 1, "count": 1, "code": "FRONTMATTER", "path": rel, "message": message}
    with manifest_mod.Manifest(initialised.state_paths.db) as manifest:
        manifest.set_meta(cycle_mod.LAND_GATE_BLOCK_META, json.dumps(old))
    [result] = doctor._check_last_run_land_gate(initialised)
    shown = "~/" + (repo / "_sync" / "STATE.md").relative_to(Path.home()).as_posix()
    then = loop.LAND_GATE_NO_FIX if command is None else "then run `~/.local/bin/agentsync sync`"
    assert result.fix == (
        "the land gate blocked the last sync's commit (1 blocking finding, the BLOCKING lines under ## Lint "
        f"findings in {shown}): {rel}: {message.removesuffix(', then sync again')}; {then}"
    ), result.fix
    assert lints.rebuilt_command(repo, "FRONTMATTER", rel, message) == command
    assert lints.rebuilt_command(repo, "SYMLINK", rel, message) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_page_both_unreadable_and_hand_edited_takes_its_chmod_then_its_checkout_c3656(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3656, ruling 245 (lane D's prompt keys its repairs on the command): one page with a hand
    edit and mode 000 gives the chmod 600 first, since the gate cannot read it; after it, the next sync's NEXT
    gives the checkout of the same page, a new command; after that the sync exits 0. Each NEXT is the step's
    one command, never one already run."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    repo, page = initialised.docs_repo, _a_mirror_page(initialised)
    rel = page.relative_to(repo).as_posix()
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    page.chmod(0)
    capsys.readouterr()

    def held() -> tuple[str, list[dict[str, Any]]]:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        [line] = [x for x in capsys.readouterr().out.splitlines() if x.startswith(loop.NEXT_PREFIX)]
        assert cli.main(["sync", "--config", cfg, "--json"]) == cli.EXIT_FAILED
        steps: list[dict[str, Any]] = json.loads(capsys.readouterr().out)["next"]
        return line, steps

    first, steps = held()
    chmod = f"chmod 600 {doctor._shell_path(page)}"
    assert f"`{chmod}`" in first and "checkout" not in first, first
    assert [s["command"] for s in steps] == [chmod, "~/.local/bin/agentsync sync"], steps
    subprocess.run(steps[0]["argv"], check=True)
    second, steps = held()
    checkout = (
        f"(umask 077 && git --literal-pathspecs -C {doctor._shell_path(repo)} checkout HEAD -- '{rel}')"
    )
    assert f"`{checkout}`" in second and chmod not in second, second
    assert [s["command"] for s in steps] == [checkout, "~/.local/bin/agentsync sync"], steps
    subprocess.run(steps[0]["argv"], check=True)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert page.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_status_after_a_blocked_sync_with_a_stale_skill_leads_with_the_skill_and_keeps_the_fail_c3659(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3659 (lane D's guide, setup-feedback.md): status's order is the skill first, then the
    sign-in, then the fixes, the design the setup report and ruling 227 depend on, so with a land gate block
    and a stale skill copy status's NEXT is the skill's step, while Doctor's ``last_run.land_gate`` [FAIL]
    line still prints. No code change: this pins the order the guide's qualifier names."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    page = _a_mirror_page(initialised)
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    (path,) = skill.skill_paths()
    path.write_text("an older skill\n", encoding="utf-8")
    capsys.readouterr()
    rc, lines = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED, lines
    [next_line] = [ln for ln in lines if ln.startswith(loop.NEXT_PREFIX)]
    assert next_line.startswith(
        "NEXT: the agentsync-docs skill is missing or out of date: run `~/.local/bin/agentsync sync`"
    ), lines
    [fail] = [ln for ln in lines if ln.startswith("[FAIL] last_run.land_gate ")]
    assert "commit was blocked by the land gate (1 blocking finding)" in fail, fail
    assert "(fix: the land gate blocked the last sync's commit (1 blocking finding, " in fail, fail


def test_a_commit_with_no_mirror_change_says_what_its_zero_counts(capsys: pytest.CaptureFixture[str]) -> None:
    """``N change(s)`` counts the mirror pages sources changed. A commit beside 0 holds other docs-repo files
    (a baseline flip in INDEX.md, the agent's _eval drafts), and the header says so; with no commit it reads
    as before."""
    committed = CycleReport(
        run_id=6, mode=CycleMode.POLL, sources=(), changes=(), commit_sha="0efe0129bbe4" * 3
    )
    cli._print_report(committed)
    assert capsys.readouterr().out.splitlines()[0] == (
        "run 6 · mode poll · commit 0efe0129bbe4 · 0 changes (no source changed a mirror page; the commit "
        "holds other docs-repo files)"
    )
    cli._print_report(dataclasses.replace(committed, commit_sha=None))
    assert (
        capsys.readouterr().out.splitlines()[0]
        == "run 6 · mode poll · commit none (no content change) · 0 changes"
    )


def test_a_commit_that_holds_a_mirror_page_never_says_no_source_changed_one_c3228(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 47 C3228, ruling 212: the ``(no source changed a mirror page; ...)`` note was decided by this
    run's change count alone, so a commit that removes a mirror page no source change named said no mirror
    page changed. It is printed only when the commit holds no mirror/ path. A page deleted by hand is put back
    now (B13 round 48 C3534), so the page removed here is one no output row owns, committed by hand, which
    recovery's repair removes."""
    cfg = str(initialised.config_path)
    repo = initialised.docs_repo
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    page = _a_mirror_page(initialised).with_name("stray-by-hand.md")
    page.write_text("# stray\n", encoding="utf-8")
    rel = page.relative_to(repo).as_posix()
    git(repo, "add", rel)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "by hand")
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    (run_line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("run ")]
    assert f"D\t{rel}" in git(initialised.docs_repo, "show", "--name-status", "--format=", "HEAD")
    assert run_line.endswith(" · 0 changes"), run_line


def test_a_commit_that_lands_blocked_runs_pages_says_so_not_that_no_source_changed_one_c3228(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 47 C3228, ruling 212: a commit holding the pages of runs the land gate blocked read ``0
    changes (no source changed a mirror page; ...)``. That note is only for a commit with no mirror page."""
    page = MirrorChange(ChangeOp.MODIFIED, "mirror/contoso/a.md", "contoso", "id-a")
    carried = (page, dataclasses.replace(page, path="mirror/contoso/b.md", stable_id="id-b"))
    committed = CycleReport(
        run_id=6,
        mode=CycleMode.POLL,
        sources=(),
        changes=(),
        commit_sha="0efe0129bbe4" * 3,
        carried=carried,
        carried_runs=(4, 5),
    )
    cli._print_report(committed)
    assert capsys.readouterr().out.splitlines()[0] == (
        "run 6 · mode poll · commit 0efe0129bbe4 · 0 changes this run; 2 mirror pages from blocked runs 4-5 "
        "land in this commit"
    )
    cli._print_report(dataclasses.replace(committed, carried=carried[:1], carried_runs=(2, 4, 5)))
    assert (
        capsys.readouterr()
        .out.splitlines()[0]
        .endswith("0 changes this run; 1 mirror page from blocked runs 2, 4-5 lands in this commit")
    )


def test_the_summary_line_counts_the_files_read_again_apart_from_those_converted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A re-read of the same bytes for what its converter has gained is never in ``converted``; the summary
    line says ``, read again R`` after it when R > 0, and nothing when no file was read again."""
    report = CycleReport(run_id=3, mode=CycleMode.POLL, sources=(), changes=(), commit_sha=None, read_again=2)
    cli._print_report(report)
    assert capsys.readouterr().out.splitlines()[-1] == "converted 0, deferred 0 online-only, read again 2"
    cli._print_report(dataclasses.replace(report, read_again=0))
    assert capsys.readouterr().out.splitlines()[-1] == "converted 0, deferred 0 online-only"
    # B13 round 4 Q28: a no-converter stub's re-read is the first read of its bytes, so it is in N as well
    # as in R; the line says so, keeps R right after "read again" and adds no bare "converted" token.
    cli._print_report(dataclasses.replace(report, read_first=1))
    line = capsys.readouterr().out.splitlines()[-1]
    assert line == (
        "converted 0, deferred 0 online-only, read again 2 (1 of them a first read: a stub whose bytes had "
        "never been read, so also counted as converted)"
    )  # B13 round 10 L16: it names the count it is in ("now in the count above" named none)
    # one bare "converted" field, as install.sh's awk splits the line; "converted)" is none
    assert line.split().count("converted") == 1 and len(re.findall(r"\bconverted \d", line)) == 1
    # B13 round 5 F34: with the split as well, one parenthesis per subject: "; of the converted" follows
    # the Q28 clause, never a second parenthesis beside it; no other field is a bare "converted".
    unread = SourceReport("work", SourceKind.LOCAL, PassKind.FULL, True, converted=3, unreadable=1)
    cli._print_report(dataclasses.replace(report, sources=(unread,), read_first=1))
    line = capsys.readouterr().out.splitlines()[-1]
    assert line == (
        "converted 3, deferred 0 online-only, read again 2 (1 of them a first read: a stub whose bytes had "
        "never been read, so also counted as converted); of the converted: 1 unreadable, 0 failed, 0 refused"
    )
    assert ") (" not in line and line.split().count("converted") == 1
    # B13 round 10 L34: when every one was a first read, "read again 2 (2 of them a first read ...)" said
    # both things of the same files: the head says "first read" instead, R right after it, and the split
    # still follows with "; "
    cli._print_report(dataclasses.replace(report, sources=(unread,), read_first=2))
    line = capsys.readouterr().out.splitlines()[-1]
    assert line == (
        "converted 3, deferred 0 online-only, first read 2 (stubs whose bytes had never been read, so also "
        "counted as converted); of the converted: 1 unreadable, 0 failed, 0 refused"
    )
    assert "again" not in line and ") (" not in line and line.split().count("converted") == 1
    # B13 round 11 M11: one stub is "a stub", not "stubs"
    cli._print_report(dataclasses.replace(report, read_again=1, read_first=1))
    assert capsys.readouterr().out.splitlines()[-1] == (
        "converted 0, deferred 0 online-only, first read 1 (a stub whose bytes had never been read, so also "
        "counted as converted)"
    )
    cli._print_report(dataclasses.replace(report, sources=(unread,), read_again=0))
    assert capsys.readouterr().out.splitlines()[-1] == (
        "converted 3, deferred 0 online-only (of the converted: 1 unreadable, 0 failed, 0 refused)"
    )
    # B13 round 6 G35: failed conversions alone print the split too (it was built only for unreadable
    # ones), and files refused after their read are named in it, after "failed" for an older parser.
    failed = SourceReport("work", SourceKind.LOCAL, PassKind.FULL, True, converted=4, conversion_failed=1)
    cli._print_report(dataclasses.replace(report, sources=(failed,), read_again=0))
    assert capsys.readouterr().out.splitlines()[-1] == (
        "converted 4, deferred 0 online-only (of the converted: 0 unreadable, 1 failed, 0 refused)"
    )
    refused = SourceReport("work", SourceKind.LOCAL, PassKind.FULL, True, converted=4, refused=3)
    cli._print_report(dataclasses.replace(report, sources=(refused,), read_again=0))
    line = capsys.readouterr().out.splitlines()[-1]
    assert line == "converted 4, deferred 0 online-only (of the converted: 0 unreadable, 0 failed, 3 refused)"
    assert line.split().count("converted") == 1


def test_the_run_lines_docstring_gives_each_count_its_own_letter() -> None:
    """B13 round 19 W47: round 18's V13 named the converter-waiting count W in ``_print_report``'s docstring,
    whose next sentences use W for the withheld-unread count ("with R and W the line's refusals add up"), a
    false sum for the converter-waiting files, which are never refused. It is C."""
    doc = " ".join((cli._print_report.__doc__ or "").split())
    assert (
        "``; C waiting for its converter (it could not start; read once it does)`` when the converter of C"
        in doc
    )
    assert "W waiting for its converter" not in doc and "converter of W files" not in doc


def test_the_sync_line_counts_the_files_refused_without_a_read(capsys: pytest.CaptureFixture[str]) -> None:
    """B13 round 7 H32: a source line's ``refused=`` counts every refused stub, the closing split only those
    refused after a read, so a file a rule withheld by its name (refused=1) was in neither the split nor N:
    the line said 4 refused against 1 + 4. It now adds the files refused without a read, after the split or
    alone, so its refusals add up to the sources'; with none it is as before."""
    alpha = SourceReport(
        "project-alpha", SourceKind.LOCAL, PassKind.FULL, True, counts={Verdict.REFUSED: 1}, refused_unread=1
    )
    beta = SourceReport(
        "project-beta",
        SourceKind.LOCAL,
        PassKind.FULL,
        True,
        counts={Verdict.CHANGED: 10, Verdict.REFUSED: 4},
        converted=14,
        refused=4,
    )
    report = CycleReport(run_id=9, mode=CycleMode.POLL, sources=(alpha, beta), changes=(), commit_sha=None)
    cli._print_report(report)
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == (
        "converted 14, deferred 0 online-only (of the converted: 0 unreadable, 0 failed, 4 refused); 1 "
        "refused without a read (no converter for the type, or a rule that needs no bytes)"
    )
    said = sum(int(n) for n in re.findall(r"(\d+) refused\b", out[-1]))
    assert said == sum(int(n) for ln in out for n in re.findall(r"\brefused=(\d+)", ln)) == 5
    assert out[-1].split().count("converted") == 1 and "read again" not in out[-1]
    cli._print_report(dataclasses.replace(report, sources=(alpha,)))
    assert capsys.readouterr().out.splitlines()[-1] == (
        "converted 0, deferred 0 online-only; 1 refused without a read (no converter for the type, or a rule "
        "that needs no bytes)"
    )
    cli._print_report(dataclasses.replace(report, sources=(beta,)))
    assert "without a read" not in capsys.readouterr().out.splitlines()[-1], "nothing when there are none"


def test_the_sync_line_names_the_label_rule_for_a_file_it_withheld_unread(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 8 J29: an image a label rule withheld (its page says "withheld by label rule") was counted
    under "refused without a read (no converter for the type, or a rule that needs no bytes)", whose one
    cause a reader knows is false for it: OCR converts a .png. Those files are counted apart and their
    clause names the rule; each clause is printed only when its count is above 0, and the refusals still add
    up to the sources'."""
    alpha = SourceReport(
        "project-alpha",
        SourceKind.LOCAL,
        PassKind.FULL,
        True,
        counts={Verdict.REFUSED: 3},
        refused_unread=1,
        withheld_unread=2,
    )
    report = CycleReport(run_id=9, mode=CycleMode.POLL, sources=(alpha,), changes=(), commit_sha=None)
    cli._print_report(report)
    out = capsys.readouterr().out.splitlines()
    assert out[-1] == (
        "converted 0, deferred 0 online-only; 2 withheld unread by the label rule (a file whose label cannot "
        "be read: an image, or a .msg not on this Mac); 1 refused without a read (no converter "
        "for the type, or a rule that needs no bytes)"
    )
    said = sum(int(n) for n in re.findall(r"(\d+) (?:refused|withheld)\b", out[-1]))
    assert said == sum(int(n) for ln in out for n in re.findall(r"\brefused=(\d+)", ln)) == 3
    assert out[-1].split().count("converted") == 1 and "deferred" not in out[-1].split("online-only", 1)[1]
    cli._print_report(dataclasses.replace(report, sources=(dataclasses.replace(alpha, refused_unread=0),)))
    assert capsys.readouterr().out.splitlines()[-1] == (
        "converted 0, deferred 0 online-only; 2 withheld unread by the label rule (a file whose label cannot "
        "be read: an image, or a .msg not on this Mac)"
    )


def test_a_type_with_no_converter_is_counted_refused_without_a_read_and_no_rule_is_named(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 7 H32: with no label rule set, a type no converter takes is refused by its name; the sync
    line counts it as refused without a read and names no label rule as its cause."""
    (local_source_dir / "archive.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    capsys.readouterr()
    assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    out = capsys.readouterr().out.splitlines()
    (summary,) = [ln for ln in out if ln.startswith("converted ")]
    assert "; 1 refused without a read (" in summary and "label" not in summary, summary
    assert any("refused=1" in ln for ln in out if ln.startswith("  source: ")), out


def test_status_counts_the_files_held_between_the_marking_pass_and_the_removing_pass(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A local file must be absent from two complete passes before it is removed. Between the two, status
    ends the source's line with how many files wait; after the removal (the tombstone keeps its mark) it
    does not."""
    cfg = str(initialised.config_path)
    # B13 round 4 Q16: words that hold for any count, one file included
    # B13 round 5 F64: N counts files, and a file of several pages becomes several notices
    held = (
        " · absent 1 file (its page(s) become deletion notice(s) on a later complete pass if still missing)"
    )
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    (local_source_dir / "projects" / "acme" / "Kickoff Notes.docx").unlink()
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("  source (local, live): ")]
    assert line.endswith(held), line
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert (
        "    alarm: 1 file still absent from this complete pass: its page(s) are now deletion notice(s) "
        "(deleted upstream; purge queued)\n"
    ) in out
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    status = capsys.readouterr().out
    assert "source (local, live): baseline complete" in status and " · absent " not in status


def test_the_sync_line_tells_the_marking_pass_from_the_removing_pass(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``deletion_candidate=1`` is on the source's line of both passes (the classifier counts the absence
    before its outcome is known). The line says which pass it is: the first marks the file absent and keeps
    it, the second removes it."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    (local_source_dir / "projects" / "acme" / "Kickoff Notes.docx").unlink()
    capsys.readouterr()
    lines = []
    for _ in range(3):
        assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
        (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("  source: ")]
        lines.append(line)
    marking, removing, after = lines
    assert "deletion_candidate=1" in marking and "deletion_candidate=1" in removing
    assert " · 1 file marked absent · " in marking and "deletion notice" not in marking, marking
    removed = " · 1 file removed upstream (its page(s) are now deletion notice(s)) · "
    assert removed in removing and "marked absent" not in removing, removing
    assert "absent" not in after and "removed" not in after, after


def test_the_sync_line_counts_a_removed_file_of_several_pages_as_one_file(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """F64 (B13 round 5): the removing pass's count is of files (stable ids), but the line called it
    "page(s) turned into deletion notice(s)": a workbook of three pages read "1 page(s)" beside "3 changes".
    The line names files, so a removed file of several pages reads one file."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    (local_source_dir / "projects" / "sample.xlsx").unlink()
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out.splitlines()
    changes = int(re.search(r" · (\d+) changes?\b", out[0]).group(1))  # type: ignore[union-attr]
    (line,) = [x for x in out if x.startswith("  source: ")]
    assert changes > 1, out[0]
    assert " · 1 file removed upstream (its page(s) are now deletion notice(s)) · " in line, line
    assert "page(s) turned into" not in line, line


def test_the_sync_line_prints_marked_absent_and_removed_only_when_there_are_any(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The two counts sit after the breaker bit and before the cursor bit, each only when nonzero, so a pass
    with no absent file prints the line it always did."""
    src = SourceReport(
        source_id="src",
        kind=SourceKind.LOCAL,
        pass_kind=PassKind.FULL,
        enumeration_complete=True,
        counts={Verdict.DELETION_CANDIDATE: 2, Verdict.UNCHANGED: 1},
        absent_marked=2,
    )
    report = CycleReport(run_id=4, mode=CycleMode.POLL, sources=(src,), changes=(), commit_sha=None)
    cli._print_report(report)
    assert capsys.readouterr().out.splitlines()[1] == (
        "  src: full_enumeration · complete · 2 files marked absent · cursor held · "
        "deletion_candidate=2, unchanged=1"
    )
    both = dataclasses.replace(src, absent_marked=1, absent_removed=3)
    cli._print_report(dataclasses.replace(report, sources=(both,)))
    assert capsys.readouterr().out.splitlines()[1] == (
        "  src: full_enumeration · complete · 1 file marked absent · 3 files removed upstream (their "
        "page(s) are now deletion notice(s)) · cursor held · deletion_candidate=2, unchanged=1"
    )
    neither = dataclasses.replace(src, absent_marked=0)
    cli._print_report(dataclasses.replace(report, sources=(neither,)))
    assert capsys.readouterr().out.splitlines()[1] == (
        "  src: full_enumeration · complete · cursor held · deletion_candidate=2, unchanged=1"
    )


def test_status_names_no_marked_file_while_the_deletion_breaker_holds_the_source(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tripped breaker removes nothing until accept-deletions, so the marked file is not "removed by a
    later complete pass": status leaves the count to the breaker's own field."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    (local_source_dir / "projects" / "acme" / "Kickoff Notes.docx").unlink()
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    now = datetime.now(UTC)
    with Manifest(initialised.state_paths.db) as manifest:
        assert manifest.absent_counts() == {"source": 1}
        manifest.trip_breaker(
            "source", candidates=31, tripped_at=now.isoformat(), until=(now + timedelta(days=7)).isoformat()
        )
    capsys.readouterr()
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("  source (local, live): ")]
    assert "breaker TRIPPED until " in line and "(31 candidates)" in line and " · absent " not in line, line


def test_lint_fails_on_a_hand_edited_mirror_page(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = str(initialised.config_path)
    cli.main(["sync", "--config", cfg])
    page = initialised.docs_repo / "mirror" / "source" / "projects" / "sample.txt.md"
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert "FRONTMATTER" in out
    # The land gate is invisible to the loop's rules: NEXT names the ERROR, not the baseline step.
    assert (
        out.splitlines()[-1] == f"NEXT: 1 blocking finding above: fix every ERROR, then run `{loop.BIN} sync`"
    )
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED  # the land gate blocks the commit


def test_curate_exits_1_on_a_wrong_pin_or_a_typoed_source(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K10: a well-formed but wrong pin (STALE) and a missing source are checkpoint blockers, so curate
    (was lint) fails on them; before, both passed with exit 0."""
    cfg = str(initialised.config_path)
    cli.main(["sync", "--config", cfg])
    topics = initialised.docs_repo / "topics"
    page = (
        "---\nentity: acme\npurpose: Terms.\nsources:\n  - path: {src}\n    at_rendered_sha256: {pin}\n"
        "    role: primary\n---\n# A\n"
    )
    (topics / "a.md").write_text(
        page.format(src="mirror/source/projects/sample.txt.md", pin="ab" * 32), encoding="utf-8"
    )
    (topics / "b.md").write_text(
        page.format(src="mirror/source/projects/typo.md", pin="ab" * 32), encoding="utf-8"
    )
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert "ERROR STALE topics/a.md" in out and "ERROR SOURCE-MISSING topics/b.md" in out
    assert "hand-written" not in out


def _before(config: Config) -> None:
    """A 'before' baseline result: the baseline hold is over, so curate lists rows."""
    results = config.docs_repo / "_eval" / "results-2026-10-04-before.md"
    results.parent.mkdir(parents=True, exist_ok=True)
    results.write_text("1. Finance. (1 search, 1 file)\n", encoding="utf-8")


def _mirror_sha(config: Config, rel: str) -> str:
    text = (config.docs_repo / rel).read_text(encoding="utf-8")
    found = re.search(r"\nrendered_sha256: ([0-9a-f]{64})\n", text)
    assert found is not None
    return found.group(1)


def _row_entry(out: str, word: str, rel: str) -> dict[str, str]:
    """The ready-made sources: entry on ``word``'s row for ``rel``, parsed as YAML."""
    (line,) = [ln for ln in out.splitlines() if ln.startswith(f"{word}\t{rel}\t")]
    entry = yaml.safe_load(line.split("\t")[2])
    assert isinstance(entry, dict)
    return entry


def test_curate_rows_exit_0_and_carry_a_ready_sources_entry(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K09: work is not failure.  UNCOVERED, ADDED and STALE rows exit 0; each ADDED and UNCOVERED row
    carries a sources: entry that, pasted into a page, is lint-clean; the output ends with NEXT."""
    cfg = str(initialised.config_path)
    sample, new = "mirror/source/projects/sample.txt.md", "mirror/source/projects/new.txt.md"
    _before(initialised)
    cli.main(["sync", "--config", cfg])
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    entry = _row_entry(out, "UNCOVERED", sample)
    pin = _mirror_sha(initialised, sample)
    assert entry == {"path": sample, "at_rendered_sha256": pin, "role": "primary"}
    assert "0 findings, 0 blocking" in out
    assert out.splitlines()[-1] == loop.next_step(initialised).lines()[0]

    line = next(ln for ln in out.splitlines() if ln.startswith(f"UNCOVERED\t{sample}\t"))
    page = initialised.docs_repo / "topics" / "a.md"
    page.write_text(
        f"---\nentity: acme\npurpose: Terms; not pricing.\nsources:\n  - {line.split(chr(9))[2]}\n---\n# A\n",
        encoding="utf-8",
    )
    (local_source_dir / "projects" / "new.txt").write_text("new\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert "checkpoint advanced" in capsys.readouterr().out
    (local_source_dir / "projects" / "sample.txt").write_text("edited\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # a.md gets a STALE banner, no blocker
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert _row_entry(out, "ADDED", new)["at_rendered_sha256"] == _mirror_sha(initialised, new)
    assert f"CHANGED\t{sample}\n" in out
    assert f"STALE\ttopics/a.md\t{sample}" in out and "ERROR" not in out
    assert out.index("ADDED\t") < out.index("STALE\t") < out.index("UNCOVERED\t")
    assert out.splitlines()[-1].startswith("NEXT: ")


def test_curate_runs_every_whole_repo_lint_and_exits_1_only_on_a_blocking_finding(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _synced(initialised)
    _before(initialised)
    ran: list[str] = []
    names = (
        "lint_no_symlinks", "lint_mirror_frontmatter", "lint_paths", "lint_no_cache_in_git", "lint_no_tokens",
        "lint_index_budget",
    )  # fmt: skip
    for name in names:
        real = getattr(lints, name)
        monkeypatch.setattr(lints, name, lambda repo, _n=name, _f=real: (ran.append(_n), _f(repo))[1])
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_OK  # an UNCOVERED row only
    assert ran == list(names)
    assert "UNCOVERED\t" in capsys.readouterr().out
    (initialised.docs_repo / "topics" / "orders.md").write_text(
        "---\nentity: orders\npurpose: who approves orders\nsources: []\n---\nbody\n", encoding="utf-8"
    )
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert "ERROR UNLISTED topics/orders.md" in out and "1 blocking" in out
    fix = f"NEXT: 1 blocking finding above: fix every ERROR, then run `{loop.BIN} sync`"
    assert out.splitlines()[-1] == fix
    # Committed by hand, nothing is pending or dirty, so rule 7 counts 0: NEXT still names the ERROR, never
    # the queued rows or "session done".
    git(initialised.docs_repo, "add", "topics/orders.md")
    git(initialised.docs_repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "by hand")
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert "ERROR UNLISTED topics/orders.md" in out and out.splitlines()[-1] == fix
    assert "queued" not in out and "session done" not in out


def _meeting_with_a_cite_finding(initialised: Config) -> str:
    """A synced repo past the baseline hold and one uncommitted ``kind: meeting`` page, pinned to a real
    mirror page, whose one tag resolves to no recording: a CITE-UNRESOLVED and nothing that blocks."""
    cfg = _synced(initialised)
    _before(initialised)
    sample = "mirror/source/projects/sample.txt.md"
    pin = _mirror_sha(initialised, sample)
    (initialised.docs_repo / "topics" / "meetings").mkdir(parents=True)
    (initialised.docs_repo / "topics" / "meetings" / "m.md").write_text(
        f"---\nkind: meeting\nentity: contoso-review\npurpose: what the review decided\nsources:\n"
        f"  - {{path: {sample}, at_rendered_sha256: {pin}, role: primary}}\n---\n"
        '# Review\n\n- Opening: `heard 00:01:10` "let us start".\n',
        encoding="utf-8",
    )
    return cfg


def test_a_cite_finding_is_a_warn_line_and_never_holds_the_checkpoint(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _meeting_with_a_cite_finding(initialised)
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "warn  CITE-UNRESOLVED topics/meetings/m.md: `heard 00:01:10`" in out
    assert "1 finding, 0 blocking" in out and "ERROR" not in out
    assert curate.checkpoint_blockers(initialised.docs_repo) == []


def test_next_is_not_rule_7_for_a_cite_finding(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """The page is uncommitted, so rule 7 counts checkpoint blockers: a CITE finding is not one."""
    cfg = _meeting_with_a_cite_finding(initialised)
    assert not [f for f in loop.checkpoint_findings(initialised) if f.code.startswith("CITE-")]
    step = loop.next_step(initialised)
    assert step.rule != 7 and "CITE" not in step.step
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_OK
    assert step.lines()[0] in capsys.readouterr().out.splitlines()


def test_curate_baseline_hold_lists_no_rows(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    """No curated page and no 'before' results: no rows, the baseline NEXT, exit 0."""
    cfg = _synced(initialised)
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "UNCOVERED" not in out and "refresh-queue row(s)" not in out and "checkpoint" not in out
    assert "no curation rows yet" in out
    step = loop.next_step(initialised)
    assert step.rule == 4 and out.splitlines()[-1] == step.lines()[0]


def test_curate_old_names_are_hidden_aliases(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    """One synced repo serves all three names: ``curate`` only reads, so each alias sees the same state."""
    cfg = _synced(initialised)
    _before(initialised)
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_OK
    want = capsys.readouterr()
    assert cli.main(["--help"]) == cli.EXIT_OK
    usage = capsys.readouterr().out
    for old in ("curate-queue", "lint", "refresh-queue"):
        assert cli.main([old, "--config", cfg]) == cli.EXIT_OK, old
        got = capsys.readouterr()
        assert got.out == want.out and "UNCOVERED\t" in got.out, old
        assert got.err == want.err + "renamed: run ~/.local/bin/agentsync curate\n", old
        assert f"    {old} " not in usage, old


def _topic(
    config: Config, rel: str, mirror: str = "mirror/source/projects/sample.txt.md", pin: str | None = None
) -> None:
    """Write a lint-clean topic page citing ``mirror`` at its current rendered_sha256, or at ``pin``."""
    if pin is None:
        text = (config.docs_repo / mirror).read_text(encoding="utf-8")
        found = re.search(r"\nrendered_sha256: ([0-9a-f]{64})\n", text)
        assert found is not None
        pin = found.group(1)
    page = config.docs_repo / rel
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(
        f"---\nentity: acme\npurpose: Terms; not pricing.\nsources:\n  - path: {mirror}\n"
        f"    at_rendered_sha256: {pin}\n    role: primary\n---\n# A\n\nclaim.\n",
        encoding="utf-8",
    )


def _curated(repo: Path) -> str | None:
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "-q", "curated^{commit}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout.strip() or None


def test_sync_records_the_checkpoint_once_the_session_pages_are_clean(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K06: no manual checkpoint.  A sync that commits session topic pages with no checkpoint blocker
    moves ``curated`` to the pre-run HEAD, so what that same sync brought in is still listed ADDED."""
    cfg = str(initialised.config_path)
    repo = initialised.docs_repo
    _before(initialised)  # past the baseline hold, so curate lists rows
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert "checkpoint" not in capsys.readouterr().out
    assert _curated(repo) is None  # the first-ever sync creates no tag
    cli.main(["curate", "--config", cfg])
    assert "no build-session checkpoint yet" in capsys.readouterr().out
    first = git(repo, "rev-parse", "HEAD").strip()

    _topic(initialised, "topics/a.md")
    (local_source_dir / "projects" / "new.txt").write_text("new\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert f"checkpoint advanced: curated at {first[:12]}" in capsys.readouterr().out
    assert _curated(repo) == first  # the pre-run HEAD, not the new commit
    assert git(repo, "cat-file", "-t", "curated").strip() == "tag"  # annotated: dated when the session ended
    assert git(repo, "ls-files", "--", "topics/a.md").strip() == "topics/a.md"
    cli.main(["curate", "--config", cfg])
    out = capsys.readouterr().out
    assert "ADDED\tmirror/source/projects/new.txt.md\t{path: " in out
    assert "since the last build session (" in out and first[:12] in out

    (local_source_dir / "projects" / "sample.txt").write_text("edited\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # only a STALE banner lands on topics/a.md
    assert "checkpoint" not in capsys.readouterr().out
    assert "STALE" in (repo / "topics" / "a.md").read_text(encoding="utf-8")
    assert _curated(repo) == first

    # a.md's committed STALE banner is its only change since `curated`: its verdict holds nothing.
    banner_head = git(repo, "rev-parse", "HEAD").strip()
    _topic(initialised, "topics/d.md", "mirror/source/projects/new.txt.md")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert f"checkpoint advanced: curated at {banner_head[:12]}" in capsys.readouterr().out
    assert _curated(repo) == banner_head
    assert "STALE" in (repo / "topics" / "a.md").read_text(encoding="utf-8")

    _topic(initialised, "topics/c.md", "mirror/source/projects/new.txt.md", pin="ab" * 32)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # a held checkpoint never fails the sync
    out, err = capsys.readouterr()
    assert "checkpoint held: 1 curation error; fix it" in out and "(every sync retries it)" in out
    # B13 round 16 T56: its WARNING is not said again on stderr beside that line (the job's err.log keeps it)
    assert "WARNING agentsync.cycle: checkpoint held" not in err, err
    assert "ERROR STALE topics/c.md" in out and "topics/a.md" not in out
    assert _curated(repo) == banner_head
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # c.md is committed now; still retried
    assert "checkpoint held: 1 curation error" in capsys.readouterr().out

    held_head = git(repo, "rev-parse", "HEAD").strip()
    _topic(initialised, "topics/a.md")
    _topic(initialised, "topics/c.md", "mirror/source/projects/new.txt.md")
    assert cli.main(["checkpoint", "--config", cfg]) == cli.EXIT_OK  # the hidden alias runs sync
    assert f"checkpoint advanced: curated at {held_head[:12]}" in capsys.readouterr().out
    assert _curated(repo) == held_head
    cli.main(["curate", "--config", cfg])
    assert "0 added, 0 changed, 0 removed" in capsys.readouterr().out

    # The same run banners an existing page and commits a clean new one: the banner alone holds nothing.
    pre = git(repo, "rev-parse", "HEAD").strip()
    (local_source_dir / "projects" / "sample.txt").write_text("edited again\n", encoding="utf-8")
    _topic(initialised, "topics/e.md", "mirror/source/projects/new.txt.md")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert f"checkpoint advanced: curated at {pre[:12]}" in capsys.readouterr().out
    assert "STALE" in (repo / "topics" / "a.md").read_text(encoding="utf-8")


def test_a_checkpoint_tagging_failure_never_fails_the_landed_sync(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _synced(initialised)
    _topic(initialised, "topics/a.md")

    def boom(repo: Path, sha: str) -> None:
        raise GitError(["tag"], 128, "fatal: cannot lock ref")

    repo = initialised.docs_repo
    first = git(repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(gitops, "tag_curated", boom)
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "checkpoint not recorded (the sync itself landed; the next sync retries it): " in out
    assert git(repo, "ls-files", "--", "topics/a.md").strip() == "topics/a.md"
    assert _curated(repo) is None

    # The failed sync committed the session's page, so nothing is dirty now: the pending marker retries it.
    monkeypatch.undo()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert f"checkpoint advanced: curated at {first[:12]}" in capsys.readouterr().out
    assert _curated(repo) == first
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # advanced: nothing pending any more
    assert "checkpoint" not in capsys.readouterr().out


def test_the_first_ever_sync_records_no_checkpoint(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K06: a topic page already on disk at the first sync is committed, but there is no pre-run HEAD
    to tag: no ``curated`` tag, no snapshot tag, no checkpoint line, and nothing left pending."""
    cfg = _archive_on(initialised)
    repo = initialised.docs_repo
    (repo / "topics" / "a.md").write_text(
        "---\nentity: acme\npurpose: Notes; not pricing.\nprovenance: hand-written\n---\n# A\n\nclaim.\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert "checkpoint" not in capsys.readouterr().out
    assert git(repo, "ls-files", "--", "topics/a.md").strip() == "topics/a.md"
    assert _curated(repo) is None
    assert git(repo, "tag", "--list", "snapshot/*").strip() == ""
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert "checkpoint" not in capsys.readouterr().out
    assert _curated(repo) is None


def test_config_errors_exit_78(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["sync", "--config", str(tmp_path / "missing.toml")]) == cli.EXIT_CONFIG
    bad = tmp_path / "bad.toml"
    bad.write_text("[agentsync]\nnope = 1\n", encoding="utf-8")
    assert (
        "run `~/.local/bin/agentsync add-source <folder>` to create it" in capsys.readouterr().err
    )  # KISS K14
    assert cli.main(["status", "--config", str(bad)]) == cli.EXIT_CONFIG
    assert "configuration error" in capsys.readouterr().err


def test_unknown_source_and_graph_without_client_id_exit_78(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = str(initialised.config_path)
    assert cli.main(["reconcile", "--config", cfg, "--source", "nope"]) == cli.EXIT_CONFIG
    capsys.readouterr()
    assert cli.main(["graph", "whoami", "--config", cfg]) == cli.EXIT_CONFIG
    assert cli.main(["whoami", "--config", cfg]) == cli.EXIT_CONFIG
    # field N11: the message says first that local sources need nothing from IT
    lead = (
        "configuration error: Graph not configured ([graph] client_id unset): local sources work without IT"
    )
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2 and all(line.startswith(lead) for line in err), err


def test_lock_held_exits_75(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    lock = SingleWriterLock(initialised.state_paths.lock, "reconcile")
    lock.acquire()
    try:
        cfg = str(initialised.config_path)
        assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_LOCK_HELD
        assert "skipped: lock held" in capsys.readouterr().err
        assert cli.main(["status", "--config", str(initialised.config_path)]) == cli.EXIT_OK
        assert "reconcile" in capsys.readouterr().out
    finally:
        lock.release()


def test_lock_held_warning_names_the_holder_and_repeats_verbatim(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """N24 (field 2026-10-08 D10.d): the report's Recent errors keeps only lines with a level word, so the
    holder goes in the WARNING itself, by its label alone (no pid, start, beat, age or stage), so that the
    skips behind every run of one kind read the same and the report merges them. B13 round 19 W13, W30: only
    the background job's run logs it (its err.log is what Recent errors reads); the next test pins the
    foreground run's one line."""
    monkeypatch.setenv("XPC_SERVICE_NAME", f"{initialised.launchd_label_prefix}.poll")
    lock = SingleWriterLock(initialised.state_paths.lock, "reconcile")
    lock.acquire()
    cfg = str(initialised.config_path)
    texts: list[str] = []
    try:
        for stage in ("source:contoso-docs", "commit"):
            lock.beat(stage)
            assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_LOCK_HELD
            err = capsys.readouterr().err.splitlines()
            texts += [ln.split(" WARNING ", 1)[1] for ln in err if " WARNING agentsync.cli: skipped" in ln]
            # the detail that changes from skip to skip stays on the stderr line, which has no level word
            (skip,) = [ln for ln in err if ln.startswith("skipped: lock held")]
            assert skip.startswith("skipped: lock held by pid ") and f"stage {stage!r}" in skip, err
            # B13 round 8 J11, J25: the line says "lock held" once, not "lock held (lock held: pid ...)"
            assert skip.count("lock held") == 1, skip
    finally:
        lock.release()
    # B13 round 7 H33: a cycle's label is its pass, not who started it (a sync typed in a terminal holds the
    # lock as poll or reconcile too); any other holder is named as it is
    assert texts == ["agentsync.cli: skipped: lock held by another sync (its pass: reconcile)"] * 2
    assert cli._lock_holder("poll") == "another sync (its pass: poll)"
    for other in (EMPTY_BODY_HOLDER, "an unidentified holder (unparseable lock body)", "governance"):
        assert cli._lock_holder(other) == other


@pytest.mark.parametrize("holder", ["reconcile", "no body"])
def test_a_foreground_skip_is_said_once_in_the_wait_lines_words(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    holder: str,
) -> None:
    """B13 round 19 W13, W30: a sync typed in a terminal that gave up on the lock said its skip twice, the
    second time as a timestamped ``WARNING agentsync.cli:`` line, which reaches no store from a terminal: only
    the background job's run logs it (its err.log feeds the report's Recent errors), with the same words. W14:
    a lock held with an empty body was waited for as ``the lock is held by install.sh while ...`` and skipped
    as ``an unrecorded holder (install.sh while ...)``; the skip now uses the wait line's words, and the
    WARNING keeps ``EMPTY_BODY_HOLDER``, so Recent errors still merges the old and new skips."""
    import fcntl  # noqa: PLC0415

    monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
    monkeypatch.setattr(cli, "run_cycle", functools.partial(run_cycle, lock_wait_s=0.3))
    path = initialised.state_paths.lock
    lock = SingleWriterLock(path, "reconcile")
    fd: int | None = None
    if holder == "no body":
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        os.ftruncate(fd, 0)
        fcntl.flock(fd, fcntl.LOCK_EX)  # held, no body: what install.sh's lockf does
    else:
        lock.acquire()
    cfg = str(initialised.config_path)
    try:
        for argv, waited in ((["sync", "--mode", "poll"], False), (["sync"], True)):
            capsys.readouterr()
            assert cli.main([*argv, "--config", cfg]) == cli.EXIT_LOCK_HELD
            err = capsys.readouterr().err.splitlines()
            (skip,) = [ln for ln in err if "skipped: lock held" in ln]
            assert skip.startswith("skipped: lock held by "), err
            assert not [ln for ln in err if " WARNING " in ln], err
            if holder == "no body":
                tail = r"; waited \d+s" if waited else ""
                words = re.escape(cycle_mod.UNRECORDED_LOCK_HOLDER)
                assert re.fullmatch(rf"skipped: lock held by {words}{tail}", skip), err
                assert "unrecorded holder" not in "\n".join(err) and "((" not in "\n".join(err), err
        monkeypatch.setenv("XPC_SERVICE_NAME", f"{initialised.launchd_label_prefix}.poll")
        assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_LOCK_HELD
        err = capsys.readouterr().err.splitlines()
    finally:
        if fd is not None:
            os.close(fd)
        lock.release()
    named = EMPTY_BODY_HOLDER if holder == "no body" else "another sync (its pass: reconcile)"
    warned = [ln.split(" WARNING ", 1)[1] for ln in err if " WARNING " in ln]
    assert warned == [f"agentsync.cli: skipped: lock held by {named}"], err


def test_log_lines_carry_their_time_in_utc(capsys: pytest.CaptureFixture[str]) -> None:
    """B13 round 8 J26: the stderr handler (the background job's err.log, and the terminal) wrote local time
    with no zone, while the lock holder's "since" inside the same line, and the launcher's lines beside it,
    are UTC: one line showed two clocks, a day apart. It writes UTC with a Z, in the shape the setup report
    already gave older lines, with the milliseconds kept."""
    # B13 round 9 K55: the old TZ is put back before tzset runs, not after the test with none behind it
    with zone("America/Chicago"):
        before = datetime.now(UTC).replace(microsecond=0)
        cli._setup_logging(0)
        logging.getLogger("agentsync.cycle").warning(
            "another sync is running (lock held: pid 4242 (a sync, its pass: poll))"
        )
        after = datetime.now(UTC)
    (line,) = [ln for ln in capsys.readouterr().err.splitlines() if "another sync is running" in ln]
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.\d{3}Z WARNING agentsync\.cycle: another .*", line)
    assert m is not None, line
    assert before <= datetime.fromisoformat(m[1]).replace(tzinfo=UTC) <= after, (line, before, after)
    # the report's own reader takes the line as it is: already UTC, nothing to convert
    assert setup_report._utc_log_times([line]) == [line]
    assert setup_report._LOG_TIME_RE.fullmatch(line) is not None


def test_a_zone_puts_the_old_tz_back_before_its_tzset() -> None:
    """B13 round 9 K55: the UTC log test above set TZ with monkeypatch and, on the way out, deleted it and ran
    ``tzset``; monkeypatch put the old TZ back after the test, with no ``tzset`` behind it, so ``time``'s
    cached zone stayed the system's under the restored value. ``conftest.zone`` restores, then runs it."""
    with zone("UTC"):
        with zone("America/Chicago"):
            assert time.tzname == ("CST", "CDT")
        assert os.environ["TZ"] == "UTC" and time.tzname == ("UTC", "UTC") and time.timezone == 0


def test_sync_without_mode_waits_for_a_running_sync(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = SingleWriterLock(initialised.state_paths.lock, "poll")
    lock.acquire()
    timer = threading.Timer(2.0, lock.release)
    timer.start()
    try:
        assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    finally:
        timer.join()
        lock.release()
    assert "waiting for it to finish" in capsys.readouterr().err


def test_interactive_lock_wait_is_injectable_and_ends_in_lock_held(initialised: Config) -> None:
    lock = SingleWriterLock(initialised.state_paths.lock, "poll")
    lock.acquire()
    try:
        with pytest.raises(LockHeldError, match="waited") as ei:
            run_cycle(initialised, mode=None, lock_wait_s=0.3)
    finally:
        lock.release()
    # §16.39 N24: the re-raise keeps the holder's label for the WARNING and does not double the prefix
    assert ei.value.who == "poll"
    assert str(ei.value).count("lock held: ") == 1, str(ei.value)


def test_the_quiet_lock_wait_logs_once_and_leaves_the_skip_to_its_stderr_line(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 7 H31: install.sh's first sync prints its own wait line and a ticker, and agentsync's lock
    wait added a WARNING every 30 s and two skip lines more. Under AGENTSYNC_QUIET_LOCK_WAIT=1 (install.sh's
    first sync only) the wait sends every beat to DEBUG (round 16 T33: the first too, a timestamped WARNING
    under install.sh's own wait line), and the skip is said once, on the stderr line that names the holder. A
    run without it keeps a beat every interval: it has no ticker. A library caller (no ``say``) logs them at
    WARNING; the CLI's plain lines are pinned in the next test (B13 round 17 U105). Round 17 U68: a quiet wait
    install.sh did not announce logs its first beat once."""
    monkeypatch.setattr(cycle_mod, "_LOCK_PROGRESS_S", 0.2)
    lock = SingleWriterLock(initialised.state_paths.lock, "poll")
    lock.acquire()

    beat = re.compile(r"another sync is (still )?running")

    def beats() -> list[int]:
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=cycle_mod.__name__), pytest.raises(LockHeldError):
            run_cycle(initialised, mode=None, lock_wait_s=2.0)  # a retry every 0.5 s
        return [r.levelno for r in caplog.records if beat.match(r.getMessage())]

    def debug_beats() -> list[str]:
        said = [r for r in caplog.records if r.levelno == logging.DEBUG]
        return [r.getMessage() for r in said if beat.match(r.getMessage())]

    try:
        default = beats()
        assert len(default) >= 3 and set(default) == {logging.WARNING}, default
        monkeypatch.setenv(cycle_mod.QUIET_LOCK_WAIT_ENV, "1")
        monkeypatch.setenv(cycle_mod.LOCK_WAIT_ANNOUNCED_ENV, "1")
        quiet = beats()
        # B13 round 16 T33: the first beat too, since install.sh's own line already says it waits
        assert len(quiet) >= 3 and set(quiet) == {logging.DEBUG}, quiet
        # B13 round 19 W46: each DEBUG record keeps its elapsed time; the quiet words have none
        assert all(m.endswith("s of at most 2s)") for m in debug_beats()), debug_beats()
        monkeypatch.setenv(cycle_mod.LOCK_WAIT_ANNOUNCED_ENV, "0")
        raced = beats()  # install.sh's probe saw the lock free: the first beat is said, once (U68)
        assert len(raced) >= 3 and raced[0] == logging.WARNING and set(raced[1:]) == {logging.DEBUG}, raced
        assert all(m.endswith("s of at most 2s)") for m in debug_beats()), debug_beats()
        capsys.readouterr()
        assert cli.main(["sync", "--mode", "poll", "--config", str(initialised.config_path)]) == 75
        err = capsys.readouterr().err.splitlines()
        assert [ln for ln in err if ln.startswith("skipped: lock held by ")] and not [
            ln for ln in err if "WARNING agentsync.cli: skipped" in ln
        ], err
    finally:
        lock.release()


@pytest.mark.parametrize("env", ["plain", "quiet-announced", "quiet-unannounced"])
def test_the_clis_lock_wait_says_plain_lines_and_marks_a_wait_install_sh_did_not_announce(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: str,
) -> None:
    """B13 round 17 U105: a foreground ``agentsync sync`` that waits for the lock says each beat as a plain
    stderr line (``_lock_say``), never as a timestamped ``WARNING agentsync.cycle:`` logger line. Round 17
    U68: under install.sh's quiet wait every beat is DEBUG while install.sh announced the wait (its probe
    found the lock busy); a wait its probe missed says its first beat once, in plain words, and marks stdout
    with ``LOCK_WAITED_MARK``, which install.sh reads to book the wait in install.log."""
    monkeypatch.setattr(cycle_mod, "_LOCK_PROGRESS_S", 0.2)
    if env != "plain":
        monkeypatch.setenv(cycle_mod.QUIET_LOCK_WAIT_ENV, "1")
        monkeypatch.setenv(cycle_mod.LOCK_WAIT_ANNOUNCED_ENV, "1" if env == "quiet-announced" else "0")
    lock = SingleWriterLock(initialised.state_paths.lock, "poll")
    lock.acquire()
    timer = threading.Timer(1.2, lock.release)
    timer.start()
    try:
        capsys.readouterr()
        assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    finally:
        timer.join()
        lock.release()
    cap = capsys.readouterr()
    err, out = cap.err.splitlines(), cap.out.splitlines()
    said = [ln for ln in err if re.match(r"another sync is (still )?running \(", ln)]
    assert not [ln for ln in err if "agentsync.cycle:" in ln], err
    assert not [ln for ln in said if "lock held: " in ln or "((" in ln], err  # B13 round 18 V40
    # B13 round 19 W29: the holder in one bracket level, with no stage: ``pid N (a sync, its pass: poll) since
    # ..., last beat ... (0s ago), stage 'acquired'`` nested its brackets inside the line's
    for ln in said:
        holder = ln.split("running (", 1)[1].split(")", 1)[0]
        assert "(" not in holder and "stage" not in holder and "last beat" not in holder, ln
        # ``active`` needs the holder's sidecar (``lock._wait_words``), and release unlinks it before it
        # empties the body, so a line read in between says only ``since`` (CI 39809607845, a slow runner)
        assert re.fullmatch(r"a sync, pass poll, pid \d+(, since \S+Z)?(, active \d+s ago)?", holder), ln
        assert "since" in holder or "active" in holder, ln
    if env == "plain":
        assert len(said) >= 2 and all(ln.endswith("s of at most 600s)") for ln in said), err
        assert all(ln.startswith("another sync is running (a sync, pass poll, pid ") for ln in said), err
        assert cli.LOCK_WAITED_MARK not in out
    elif env == "quiet-announced":
        assert not said and cli.LOCK_WAITED_MARK not in out, (err, out)
    else:
        # install.sh's own words, which the setup prompt quotes as an expected wait
        assert [ln.split(" (", 1)[0] for ln in said] == ["another sync is still running"], err
        assert [ln.split("); ", 1)[1] for ln in said] == ["waiting for it to end, at most 10 minutes"], err
        assert out.count(cli.LOCK_WAITED_MARK) == 1, out
        assert cli.LOCK_WAITED_UNRECORDED_MARK not in out, out  # a recorded holder: the old mark alone


@pytest.mark.parametrize("env", ["plain", "quiet-unannounced"])
def test_a_lock_held_with_no_body_is_waited_for_in_one_bracket_never_as_another_sync(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: str,
) -> None:
    """B13 round 18 V40: the foreground wait's line put ``str(exc)`` in its bracket, so it read
    ``another sync is running (lock held: an unrecorded holder (install.sh ..., a status or doctor check, or a
    cycle starting))``: brackets nested two deep, and a status check called a sync. A lock held with an empty
    body (install.sh's lockf, a status probe) now gets its own line, one bracket deep; the quiet wait keeps
    the opening the setup prompt quotes and says what else holds the lock."""
    import fcntl  # noqa: PLC0415

    monkeypatch.setattr(cycle_mod, "_LOCK_PROGRESS_S", 0.2)
    if env != "plain":
        monkeypatch.setenv(cycle_mod.QUIET_LOCK_WAIT_ENV, "1")
        monkeypatch.setenv(cycle_mod.LOCK_WAIT_ANNOUNCED_ENV, "0")
    path = initialised.state_paths.lock
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    os.ftruncate(fd, 0)
    fcntl.flock(fd, fcntl.LOCK_EX)  # held, no body: what install.sh's lockf does

    def release() -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

    timer = threading.Timer(1.2, release)
    timer.start()
    try:
        capsys.readouterr()
        assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    finally:
        timer.join()
        os.close(fd)
    cap = capsys.readouterr()
    err, out = cap.err.splitlines(), cap.out.splitlines()
    said = [ln for ln in err if "waiting for it" in ln]
    assert said, err
    for ln in said:
        assert "((" not in ln and "))" not in ln and "lock held: " not in ln, ln
    if env == "plain":
        assert all(ln.startswith(f"{cycle_mod.UNRECORDED_LOCK_WAIT} (") for ln in said), said
        assert not [ln for ln in said if ln.startswith("another sync")], said
        assert cli.LOCK_WAITED_UNRECORDED_MARK not in out and cli.LOCK_WAITED_MARK not in out, out
    else:
        assert said == [
            "another sync is still running (or install.sh or a check holds the lock); waiting for it to end, "
            "at most 10 minutes"
        ], said
        # B13 round 43 C2540 with C2502: the empty body's own mark, once, so install.sh books an unrecorded
        # holder, never "another sync's lock"
        assert out.count(cli.LOCK_WAITED_UNRECORDED_MARK) == 1 and cli.LOCK_WAITED_MARK not in out, out
        assert (
            cli.LOCK_WAITED_UNRECORDED_MARK
            == "lock wait: this sync waited for the sync lock (no holder recorded)"
        )


def test_a_missing_bundled_pandocs_error_keeps_its_action_whatever_the_home_folders_length(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 18 V41: a sync's per-file error line for a missing bundled pandoc put the path first, so
    under a long home folder the 200-character reason was cut in the middle of "(is pypandoc_binary
    installed?); set [convert] pandoc_path". The action now comes before the path, so a cut falls inside the
    path, and the second run publishes nothing new (each stub stands: its cut reason is the same)."""
    from agentsync.convert import pandoc as pandoc_mod  # noqa: PLC0415

    deep = Path.home() / ("h" * 45) / ".local/share/uv/tools/agentsync/lib/python3.13/site-packages/pypandoc"
    monkeypatch.setattr(pandoc_mod, "_wheel_pandoc", lambda: deep / "files" / "pandoc")
    cfg = str(initialised.config_path)
    capsys.readouterr()
    cli.main(["sync", "--config", cfg])
    errors = [ln.strip() for ln in capsys.readouterr().out.splitlines() if ln.strip().startswith("error: ")]
    pandoc = [ln for ln in errors if "bundled pandoc not found" in ln]
    assert pandoc, errors
    for ln in pandoc:
        # B13 round 19 W33: the action is the agent's re-run, as doctor's [FAIL] line says first; the
        # [convert] pandoc_path edit is the person's, which that line gives them after it
        assert f"run {skill.INSTALL_SH} again" in ln and "pandoc_path" not in ln, ln
    cli.main(["sync", "--config", cfg])
    out = capsys.readouterr().out
    assert " · commit none (no content change) · 0 changes" in out.splitlines()[0], out


def test_a_missing_bundled_pandocs_reason_names_the_re_run_and_not_the_persons_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """B13 round 19 W33: the reason named only "set [convert] pandoc_path", the person's step, while doctor's
    [FAIL] line for the same state names the agent's install.sh re-run first."""
    from agentsync.convert import pandoc as pandoc_mod  # noqa: PLC0415
    from agentsync.errors import ConversionError  # noqa: PLC0415

    monkeypatch.setattr(pandoc_mod, "_wheel_pandoc", lambda: tmp_path / "pypandoc" / "files" / "pandoc")
    with pytest.raises(ConversionError) as exc:
        pandoc_mod.resolved_pandoc(None)
    action, _, looked = str(exc.value).partition("; looked at ")
    assert action == (
        f"bundled pandoc not found; run {skill.INSTALL_SH} again (it reinstalls agentsync with its pandoc)"
    )
    assert "pandoc_path" not in action and looked.endswith("pypandoc/files/pandoc")


def test_interactive_sync_behind_a_launchd_reconcile_runs_a_poll(initialised: Config) -> None:
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    _age_runs(initialised)  # a reconcile is due, but the one holding the lock is it, still 'running'
    lock = SingleWriterLock(initialised.state_paths.lock, "reconcile")
    lock.acquire()
    timer = threading.Timer(1.0, lock.release)
    timer.start()
    try:
        report = run_cycle(initialised, mode=None, lock_wait_s=30.0)
    finally:
        timer.join()
        lock.release()
    assert report.mode is CycleMode.POLL
    assert _last_mode(initialised) == "poll"


def _last_mode(config: Config) -> str:
    with Manifest(config.state_paths.db) as manifest:
        return manifest.last_runs(1)[0][1]


def _sql(db: Path, statement: str, *params: str) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _age_runs(config: Config) -> None:
    _sql(config.state_paths.db, "UPDATE runs SET started_at = ?", "2020-01-01T00:00:00Z")


def _assert_fix_parses(fix: str | None) -> None:
    """A fix naming an agentsync command names one the CLI still parses (KISS K13b; the twin of
    test_ops_doctor.assert_fix_parses). The text after ``;`` and any parenthetical are prose. The command may
    be named by its full path, as ``loop.BIN`` names it (B13 round 2 R12)."""
    assert fix is not None and fix.startswith(("agentsync ", f"{loop.BIN} ")), fix
    command = (
        re.sub(r"\([^)]*\)", "", fix.split(";")[0]).removeprefix(f"{loop.BIN} ").removeprefix("agentsync ")
    )
    try:
        cli.build_parser().parse_args(shlex.split(command))
    except SystemExit:
        pytest.fail(f"the fix names a command the CLI rejects: {fix}")


def test_sync_without_mode_runs_a_due_reconcile(initialised: Config) -> None:
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert _last_mode(initialised) == "poll"  # the first run is a full pass anyway
    _age_runs(initialised)
    assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_OK
    assert _last_mode(initialised) == "poll"  # an explicit --mode is never overridden
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert _last_mode(initialised) == "reconcile"
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert _last_mode(initialised) == "poll"  # the reconcile just ran


def test_due_reconcile_follows_reconcile_interval_with_a_frozen_clock(initialised: Config) -> None:
    later = datetime.now(UTC) + timedelta(seconds=initialised.reconcile_interval_s + 60)
    assert run_cycle(initialised, mode=None).mode is CycleMode.POLL
    assert run_cycle(initialised, mode=CycleMode.POLL, now=lambda: later).mode is CycleMode.POLL
    assert run_cycle(initialised, mode=None, now=lambda: later).mode is CycleMode.RECONCILE
    sooner = datetime.now(UTC) + timedelta(seconds=initialised.reconcile_interval_s - 60)
    assert run_cycle(initialised, mode=None, now=lambda: sooner).mode is CycleMode.POLL


def test_the_time_machine_fix_names_agentsync_by_its_full_path(
    initialised: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """~/.local/bin may not be on PATH: doctor's runnable fixes name agentsync by its full path, as the loop's
    waits do (B13 round 2 R12)."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("AGENTSYNC_TM_EXCLUDE", "1")
    state = initialised.state_paths.root
    monkeypatch.setattr(governance, "time_machine_status", lambda c: [(state, False)])
    (tm,) = [c for c in cli._governance_checks(initialised) if c.name == "governance.time_machine"]
    assert tm.fix == f"~/.local/bin/agentsync sync (or: tmutil addexclusion {state})"


@pytest.mark.skipif(sys.platform != "darwin" or os.geteuid() == 0, reason="getxattr(2) and file modes")
def test_a_state_file_this_account_cannot_open_is_not_checked_never_not_excluded(
    initialised: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 20 X12, X27: getxattr on an excluded manifest at mode 0000 fails with EACCES, which read as
    "no exclusion", so doctor warned "not excluded from Time Machine" with a sync as the fix: the exclusion
    was there, and the sync exits 1 on that file. Such a path is not checked, an [info] line pointing at the
    state_dir lines, never a warn or a sync; each cycle no longer re-excludes it; and a path with no
    exclusion still warns."""
    from agentsync import tm_exclude  # noqa: PLC0415

    monkeypatch.setenv("AGENTSYNC_TM_EXCLUDE", "1")
    assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    paths = [p for p in governance.time_machine_exclusions(initialised) if p.exists()]
    for p in paths:
        assert tm_exclude.set_exclusion(p), p
    db = expand(initialised.state_paths.db)
    db.chmod(0)
    calls: list[object] = []
    monkeypatch.setattr(governance, "_set_tm_exclusion", lambda p: calls.append(p) or True)
    monkeypatch.setattr(governance, "_run", lambda argv, **kw: calls.append(argv))
    try:
        assert tm_exclude.xattr_state(db, tm_exclude.TM_EXCLUDE_XATTR) == "Permission denied"
        assert not tm_exclude.has_xattr(db, tm_exclude.TM_EXCLUDE_XATTR)
        assert dict(governance.time_machine_status(initialised))[db] == "Permission denied"
        checks = cli._time_machine_checks(initialised)
        assert governance.ensure_time_machine_exclusions(initialised) == []
    finally:
        db.chmod(0o600)
    assert calls == [], "a path this account cannot read was excluded again"
    (tm,) = checks
    assert not tm.ok and tm.severity is doctor.Severity.INFO and tm.fix is None, tm
    assert tm.detail == (
        f"not checked: this account cannot read its exclusion: {db} (Permission denied); "
        "the state_dir lines say why"
    ), tm.detail
    assert "not excluded" not in tm.detail and "agentsync sync" not in tm.detail
    plain = initialised.config_path.parent / "plain.txt"
    plain.write_text("Contoso\n", encoding="utf-8")
    assert tm_exclude.xattr_state(plain, tm_exclude.TM_EXCLUDE_XATTR) is False
    monkeypatch.setattr(governance, "time_machine_status", lambda c: [(plain, False), (db, True)])
    (warn,) = cli._time_machine_checks(initialised)
    assert warn.severity is doctor.Severity.WARN and warn.detail == f"not excluded from Time Machine: {plain}"


@pytest.mark.skipif(sys.platform != "darwin", reason="setxattr(2)")
@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
def test_the_time_machine_line_over_a_shut_state_folder_says_not_checked_once(
    initialised: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 21 Y51: over a state folder this account cannot search, governance.time_machine listed every
    state path as "Permission denied", a teams/ that does not exist included, while governance.hold and
    purge_queue said STATE_FOLDER_UNCHECKED. The state folder's paths get that one line; the paths outside it
    are still judged, and "tenant-data paths excluded" never prints over a folder nobody checked."""
    from agentsync import tm_exclude  # noqa: PLC0415

    monkeypatch.setenv("AGENTSYNC_TM_EXCLUDE", "1")
    assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    root = expand(initialised.state_paths.root)
    outside = [
        p
        for p in governance.time_machine_exclusions(initialised)
        if p.exists() and not (p == root or p.is_relative_to(root))
    ]
    assert outside, "the docs paths are outside the state folder"
    for p in governance.time_machine_exclusions(initialised):
        if p.exists():
            assert tm_exclude.set_exclusion(p), p
    root.chmod(0o600)
    try:
        checks = cli._time_machine_checks(initialised)
    finally:
        root.chmod(0o700)
    assert [(c.ok, c.severity, c.detail) for c in checks] == [
        (False, doctor.Severity.INFO, doctor.STATE_FOLDER_UNCHECKED)
    ], checks
    assert not any("teams" in c.detail or "Permission denied" in c.detail for c in checks), checks
    # a path outside the folder with no exclusion still warns beside the line
    plain = initialised.config_path.parent / "plain.txt"
    plain.write_text("Contoso\n", encoding="utf-8")
    monkeypatch.setattr(governance, "time_machine_status", lambda c: [(plain, False), (root / "teams", "x")])
    monkeypatch.setattr(doctor, "state_folder_shut", lambda c: True)
    info, warn = sorted(
        cli._time_machine_checks(initialised), key=lambda c: c.severity is doctor.Severity.WARN
    )
    # a 0700 folder of this account's that still refuses: its one FAIL is state_dir.files (B13 round 27 P122)
    files_words = doctor.STATE_FOLDER_UNCHECKED.replace("state_dir [FAIL]", "state_dir.files [FAIL]")
    assert info.detail == files_words, info
    assert warn.severity is doctor.Severity.WARN and warn.detail == f"not excluded from Time Machine: {plain}"


@pytest.mark.skipif(sys.platform != "darwin", reason="setxattr(2)")
def test_staging_keeps_its_time_machine_exclusion_through_a_sync_that_stops_on_the_state_file(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 20 X4, X13: every cycle emptied staging by rmtree and mkdir, so the folder lost its Time
    Machine exclusion until the end of a run that exited 0 or 1; a sync that stopped on the state file (65)
    left tenant downloads' folder unexcluded and doctor warned with a sync as the fix, which exits 65 again.
    Staging is emptied in place and excluded at once."""
    from agentsync import tm_exclude  # noqa: PLC0415

    monkeypatch.setenv("AGENTSYNC_TM_EXCLUDE", "1")
    staging = expand(initialised.state_paths.staging)
    cycle_mod._clear_staging(staging)  # a new folder: excluded at once
    assert tm_exclude.has_xattr(staging, tm_exclude.TM_EXCLUDE_XATTR)
    (staging / "left").mkdir()
    (staging / "left" / "page.pdf").write_bytes(b"x")
    (staging / "loose.txt").write_text("x\n", encoding="utf-8")
    cycle_mod._clear_staging(staging)
    assert list(staging.iterdir()) == [] and tm_exclude.has_xattr(staging, tm_exclude.TM_EXCLUDE_XATTR)
    cfg = str(initialised.config_path)
    [src] = [s for s in initialised.sources if s.kind is SourceKind.LOCAL]
    assert src.path is not None
    bulk = expand(src.path) / "bulk"
    bulk.mkdir()
    for i in range(160):
        (bulk / f"note-{i:03d}.txt").write_text(f"Contoso note {i}.\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    _damage_table_leaf(db, "outputs", last=True)
    for i in range(160):
        (bulk / f"note-{i:03d}.txt").write_text(f"Contoso {i} v2.\n", encoding="utf-8")
    monkeypatch.setattr(governance, "ensure_time_machine_exclusions", lambda *a, **k: [])  # no backstop
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_STATE
    assert tm_exclude.has_xattr(staging, tm_exclude.TM_EXCLUDE_XATTR)
    assert dict(governance.time_machine_status(initialised))[staging] is True


def test_interactive_syncs_keep_compaction_ok_without_a_launch_agent(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "ctx" / "sources.toml"
    for var in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(var, "2026-07-01T00:00:00Z")
    assert cli.main(["add-source", str(local_source_dir), "--config", str(cfg)]) == cli.EXIT_OK
    assert cli.main(["sync", "--config", str(cfg)]) == cli.EXIT_OK
    (local_source_dir / "projects" / "old.txt").write_text("ancient\n", encoding="utf-8")
    for var in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.setenv(var, "2026-07-02T00:00:00Z")
    assert cli.main(["sync", "--config", str(cfg)]) == cli.EXIT_OK
    for var in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        monkeypatch.delenv(var)
    config = load_config(cfg)
    gov = governance.load_governance(config.config_path)
    assert governance.compaction_state(config.docs_repo, gov)[0] == "overdue"
    compaction = {c.name: c for c in cli._governance_checks(config)}["governance.compaction"]
    assert compaction.fix == "~/.local/bin/agentsync sync (its next full pass compacts); release any hold"
    _assert_fix_parses(compaction.fix)
    (local_source_dir / "projects" / "fresh.txt").write_text("fresh\n", encoding="utf-8")
    _age_runs(config)
    assert cli.main(["sync", "--config", str(cfg)]) == cli.EXIT_OK
    assert _last_mode(config) == "reconcile"
    assert governance.compaction_state(config.docs_repo, gov)[0] == "ok"


def test_old_manifest_migrates_through_status_and_sync(initialised: Config) -> None:
    cfg = str(initialised.config_path)
    db = initialised.state_paths.db
    backup = db.with_name(f"manifest.sqlite.pre-v{MANIFEST_SCHEMA_VERSION}")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    _sql(db, "UPDATE meta SET value = '0' WHERE key = 'key_schema_version'")
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    assert backup.is_file()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # the next committed cycle drops the copy
    assert not backup.exists()
    _sql(db, "UPDATE meta SET value = '0' WHERE key = 'key_schema_version'")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert backup.is_file()  # the migrating cycle keeps its own copy for one more cycle
    with Manifest(db) as manifest:
        assert manifest.get_meta("key_schema_version") != "0"
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert not backup.exists()


@pytest.mark.parametrize(
    "argv", [["status"], ["sync", "--mode", "dry_run"], ["purge", "--queue", "--dry-run"]], ids=" ".join
)
def test_status_migration_is_announced(
    initialised: Config, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    """A read-only command or dry run still migrates an older manifest (KISS K12), and one stderr line says so
    and names the copy; nothing is said once the manifest is current, and stdout never holds it."""
    cfg = str(initialised.config_path)
    db = initialised.state_paths.db
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    _sql(db, "UPDATE meta SET value = '0' WHERE key = 'key_schema_version'")
    capsys.readouterr()
    cli.main([*argv, "--config", cfg])
    out, err = capsys.readouterr()
    copy = f"manifest.sqlite.pre-v{MANIFEST_SCHEMA_VERSION}"
    assert db.with_name(copy).is_file()
    said = [ln for ln in err.splitlines() if "migrated manifest" in ln]
    assert len(said) == 1 and copy in said[0], err
    assert "migrated manifest" not in out, out
    cli.main([*argv, "--config", cfg])
    assert "migrated manifest" not in capsys.readouterr().err


def test_migrate_is_a_no_op_and_the_next_sync_migrates(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """The hidden `migrate` (install.sh ran it before KISS K14) is a no-op since KISS K13b: it opens nothing,
    and the next sync migrates the manifest with its pre-v<N> copy."""
    cfg = str(initialised.config_path)
    db = initialised.state_paths.db
    backup = db.with_name(f"manifest.sqlite.pre-v{MANIFEST_SCHEMA_VERSION}")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    _sql(db, "UPDATE meta SET value = '0' WHERE key = 'key_schema_version'")
    capsys.readouterr()
    assert cli.main(["migrate", "--config", cfg]) == cli.EXIT_OK
    assert "migration is automatic" in capsys.readouterr().out
    assert not backup.exists()
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key = 'key_schema_version'").fetchone()[0] == "0"
    finally:
        conn.close()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert backup.is_file()


def test_materialise_paths(initialised: Config, local_source_dir: Path, tmp_path: Path) -> None:
    cfg = str(initialised.config_path)
    new = local_source_dir / "projects" / "late.txt"
    new.write_text("arrived late\n", encoding="utf-8")
    assert cli.main(["materialise", "--config", cfg, "--budget", "1MB", str(new)]) == cli.EXIT_OK
    assert (initialised.docs_repo / "mirror/source/projects/late.txt.md").is_file()
    # only the named file was processed: the rest of the tree is still pending work
    assert not (initialised.docs_repo / "mirror/source/projects/sample.docx.md").exists()
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("x", encoding="utf-8")
    assert cli.main(["materialise", "--config", cfg, str(outside)]) == cli.EXIT_CONFIG
    assert cli.main(["materialise", "--config", cfg, "--budget", "lots"]) == cli.EXIT_CONFIG


def test_reconcile_accept_deletions_needs_a_source(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["reconcile", "--accept-deletions", "--config", str(initialised.config_path)]) == 2
    # B13 round 5 F95: by the binary's full path (~/.local/bin is not on PATH)
    assert "run ~/.local/bin/agentsync accept-deletions <SOURCE>" in capsys.readouterr().err


def test_accept_deletions_clears_a_tripped_breaker(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K13a: the breaker alarm names ``accept-deletions SOURCE``, which clears the breaker and applies
    the held removals; ``reconcile`` is a hidden alias that still parses."""
    cfg_path = initialised.config_path
    text = cfg_path.read_text(encoding="utf-8")
    if "\n[breaker]" in text:  # the init template carries the defaults: lower the floor so 5 deletions trip
        assert "\nfloor = 25\n" in text
        text = text.replace("\nfloor = 25\n", "\nfloor = 2\n", 1)
    else:
        text += "\n[breaker]\nfraction = 0.2\nfloor = 2\nhold_days = 7\n"
    cfg_path.write_text(text, encoding="utf-8")
    cfg = str(cfg_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    victims = ["sample.csv", "sample.txt", "sample.html", "sample.md", "sample.pdf"]
    for name in victims:
        (local_source_dir / "projects" / name).unlink()
    capsys.readouterr()
    assert cli.main(["sync", "--mode", "reconcile", "--config", cfg]) == cli.EXIT_OK
    tripped = capsys.readouterr().out
    assert "BREAKER TRIPPED" in tripped and "run `~/.local/bin/agentsync accept-deletions source`" in tripped
    assert "--accept-deletions" not in tripped
    repo = initialised.docs_repo
    assert (repo / "mirror/source/projects/sample.csv.md").is_file()
    with Manifest(initialised.state_paths.db) as m:
        assert m.breaker_active("source", datetime.now(UTC).isoformat())
    assert cli.main(["accept-deletions", "source", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "mode reconcile" in out and plural(len(victims), "change") in out and "BREAKER" not in out
    with Manifest(initialised.state_paths.db) as m:
        assert not m.breaker_active("source", datetime.now(UTC).isoformat())
        row = m.get_source("source")
        assert row is not None and row.breaker_tripped_at is None
    assert cli.main(["accept-deletions", "no-such-source", "--config", cfg]) == cli.EXIT_CONFIG
    assert cli.main(["accept-deletions", "--config", cfg]) == cli.EXIT_USAGE
    capsys.readouterr()
    assert cli.main(["--help"]) == cli.EXIT_OK
    listing = capsys.readouterr().out
    assert "accept-deletions" in listing and "\n    reconcile " not in listing


def test_accept_deletions_waits_for_a_running_sync(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """launchd never re-runs an operator's accept-deletions, so it waits for the lock like interactive sync
    instead of exiting 75 'skipped: lock held'."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    lock = SingleWriterLock(initialised.state_paths.lock, "poll")
    lock.acquire()
    timer = threading.Timer(2.0, lock.release)
    timer.start()
    try:
        assert cli.main(["accept-deletions", "source", "--config", cfg]) == cli.EXIT_OK
    finally:
        timer.join()
        lock.release()
    assert "waiting for it to finish" in capsys.readouterr().err


def test_adopt_and_migrate(initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = str(initialised.config_path)
    notes = tmp_path / "old-notes"
    notes.mkdir()
    (notes / "Plan.md").write_text("# Plan\n\nWritten by hand.\n", encoding="utf-8")
    assert cli.main(["adopt", str(notes), "--config", cfg]) == cli.EXIT_OK
    assert "adopted topics/Plan.md" in capsys.readouterr().out
    assert "provenance: hand-written" in (initialised.docs_repo / "topics" / "Plan.md").read_text(
        encoding="utf-8"
    )
    assert cli.main(["migrate", "--config", cfg]) == cli.EXIT_OK
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert "topics/Plan.md" in git(initialised.docs_repo, "ls-files")


def test_install_and_uninstall_agent_call_launchd(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    installed: list[launchd.AgentSpec] = []
    removed: list[str] = []

    def fake_install(spec: launchd.AgentSpec, **_k: Any) -> Path:
        installed.append(spec)
        return Path("/nonexistent") / f"{spec.label}.plist"

    def fake_uninstall(label: str, **_k: Any) -> bool:
        removed.append(label)
        return True

    excluded: list[Config] = []
    monkeypatch.setattr(launchd, "install", fake_install)
    monkeypatch.setattr(launchd, "uninstall", fake_uninstall)
    monkeypatch.setattr(
        governance, "apply_time_machine_exclusions", lambda c, **_k: excluded.append(c) or ["excluded x"]
    )
    cfg = str(initialised.config_path)
    for flag in (["--interval", "120"], ["--reconcile-interval", "60"], ["--no-backup-exclusions"]):
        assert cli.main(["install-agent", *flag, "--config", cfg]) == cli.EXIT_USAGE  # KISS K11a: deleted
    assert installed == [] and excluded == []
    capsys.readouterr()
    assert cli.main(["install-agent", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "time machine: excluded x" in out and len(excluded) == 1  # C15 req 42, always, once at install
    assert f"launchd runs: {installed[0].program_arguments[0]}" in out
    assert [(s.label, s.start_interval_s) for s in installed] == [  # the intervals come from sources.toml
        ("com.agentsync.poll", 300),
        ("com.agentsync.reconcile", 3600),
    ]
    assert installed[0].materialize_dataless_files is False
    assert installed[0].program_arguments[-4:] == ("--mode", "poll", "--config", cfg)
    assert cli.main(["uninstall-agent", "--config", cfg]) == cli.EXIT_OK
    assert removed == ["com.agentsync.poll", "com.agentsync.reconcile"]


def test_doctor_runs(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    """``doctor`` is a hidden alias of ``status`` (install.sh still calls it until W5)."""
    rc = cli.main(["doctor", "--config", str(initialised.config_path)])
    cap = capsys.readouterr()
    assert "[ok  ] git" in cap.out and "launchd.poll" in cap.out
    assert cap.out.startswith("NEXT: ") and "renamed: run ~/.local/bin/agentsync status" in cap.err
    assert rc in (cli.EXIT_OK, cli.EXIT_FAILED)


def test_python_dash_m_entry_point(initialised: Config) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "agentsync",
            "sync",
            "--mode",
            "poll",
            "--config",
            str(initialised.config_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    assert proc.returncode == 0, proc.stderr
    assert "run 1 · mode poll · commit " in proc.stdout


# ---------------------------------------------------------------------------------------------------------
# hardening wiring (C15 section 9): trust store, sign-in ladder, discovery, governance, policy, doctor
# ---------------------------------------------------------------------------------------------------------

_IMPORT_SPY = """
import importlib.abc, json, ssl, sys
seen = {}
class Spy(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name in ("msal", "requests", "urllib3", "httpx") and name not in seen:
            seen[name] = ssl.SSLContext.__module__
        return None
sys.meta_path.insert(0, Spy())
import %s
print(json.dumps(seen, sort_keys=True))
"""


def _import_order(module: str) -> dict[str, str]:
    proc = subprocess.run(
        [sys.executable, "-c", _IMPORT_SPY % module], capture_output=True, text=True, check=True, timeout=120
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_trust_store_is_injected_before_msal_and_requests_are_imported() -> None:
    """C15 req 32: the CLI entry point injects truststore before msal/requests/urllib3/httpx load."""
    seen = _import_order("agentsync.cli")
    assert {"msal", "requests", "urllib3", "httpx"} <= set(seen)
    assert all(v.startswith("truststore") for v in seen.values()), seen
    # control: without the CLI entry point the same libraries load against the stdlib SSLContext
    control = _import_order("agentsync.cycle")
    assert control["msal"] == "ssl" and control["requests"] == "ssl"


def _graph_config(initialised: Config) -> str:
    path = initialised.config_path
    text = path.read_text(encoding="utf-8")  # the template has no [graph] since KISS K15: append one
    text += (
        '\n[graph]\nclient_id = "00000000-0000-0000-0000-000000000001"\ntenant = "contoso.onmicrosoft.com"\n'
    )
    path.write_text(text, encoding="utf-8")
    return str(path)


class FakeAuth:
    """MsalAuth stand-in: never touches MSAL, the broker, a browser or the Keychain."""

    calls: ClassVar[list[str]] = []
    blocked: ClassVar[bool] = False

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.last_token_source: str | None = None

    def _status(self) -> AuthStatus:
        return AuthStatus(True, "ada@contoso.com", "tid-1", "keychain", ("User.Read",), "broker")

    def login(self, emit: Callable[[str], None]) -> AuthStatus:
        FakeAuth.calls.append("ladder")
        if FakeAuth.blocked:
            raise AuthBlockedError(
                "blocked: consent",
                "AADSTS65001",
                "REAUTH_REQUIRED (blocked: consent): ask IT to grant consent",
            )
        emit("signing in through the macOS broker")
        self.last_token_source = "broker"
        return self._status()

    def login_device_code(self, emit: Callable[[str], None]) -> AuthStatus:
        FakeAuth.calls.append("device-code")
        raise AuthError("device-code sign-in is off: set [graph] allow_device_code = true")

    def status(self) -> AuthStatus:
        return self._status()

    def logout(self) -> None:
        FakeAuth.calls.append("logout")

    def get_token(self) -> str:
        return "token"


@pytest.fixture
def fake_auth(monkeypatch: pytest.MonkeyPatch) -> type[FakeAuth]:
    monkeypatch.setattr(graph_auth, "MsalAuth", FakeAuth)
    FakeAuth.calls = []
    FakeAuth.blocked = False
    return FakeAuth


def test_login_runs_the_sign_in_ladder_and_reports_the_method(
    initialised: Config, fake_auth: type[FakeAuth], capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _graph_config(initialised)
    assert cli.main(["graph", "login", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert fake_auth.calls == ["ladder"]  # broker -> loopback -> device code lives in MsalAuth.login
    assert "signed in as ada@contoso.com" in out and "method broker" in out and "token source broker" in out
    assert cli.main(["whoami", "--config", cfg]) == cli.EXIT_OK
    assert "method broker" in capsys.readouterr().out
    # --device-code goes straight to the last rung, which MsalAuth refuses unless allowed
    assert cli.main(["login", "--device-code", "--config", cfg]) == cli.EXIT_FAILED
    assert fake_auth.calls[-1] == "device-code"
    assert "allow_device_code" in capsys.readouterr().err


def test_blocked_sign_in_exits_77_naming_the_state(
    initialised: Config, fake_auth: type[FakeAuth], capsys: pytest.CaptureFixture[str]
) -> None:
    fake_auth.blocked = True
    assert cli.main(["login", "--config", _graph_config(initialised)]) == cli.EXIT_REAUTH
    err = capsys.readouterr().err
    assert (
        "sign-in blocked (blocked: consent, AADSTS65001)" in err and "run `agentsync graph login`" not in err
    )


def test_multi_tenant_authority_is_a_config_error(initialised: Config, fake_auth: type[FakeAuth]) -> None:
    cfg = _graph_config(initialised)
    path = Path(cfg)
    path.write_text(
        path.read_text(encoding="utf-8").replace("contoso.onmicrosoft.com", "common"), encoding="utf-8"
    )
    assert cli.main(["login", "--config", cfg]) == cli.EXIT_CONFIG  # AADSTS50194, never tried
    assert fake_auth.calls == []


def test_discover_prints_the_snippet_and_fails_when_incomplete(
    initialised: Config,
    fake_auth: type[FakeAuth],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = _graph_config(initialised)
    scope = DiscoveredScope(SourceKind.GRAPH_DRIVE, "OneDrive", "b!abc", None, None, "your OneDrive")
    denied = discover.DiscoveryFailure("/me/joinedTeams", 403, "Forbidden", "ask IT for Team.ReadBasic.All")
    seen: list[str] = []

    def fake_discover(client: Any, *, known: Any = ()) -> discover.DiscoveryReport:
        seen.append("all")
        return discover.DiscoveryReport((scope,), (denied,))

    def fake_resolve(client: Any, url: str, *, known: Any = ()) -> discover.DiscoveryReport:
        seen.append(url)
        return discover.DiscoveryReport((scope,))

    monkeypatch.setattr(discover, "discover_sources", fake_discover)
    monkeypatch.setattr(discover, "resolve_url", fake_resolve)
    assert cli.main(["discover", "--config", cfg]) == cli.EXIT_FAILED
    captured = capsys.readouterr()
    assert "[[source]]" in captured.out and 'drive_id = "b!abc"' in captured.out
    assert "DISCOVERY INCOMPLETE" in captured.out
    assert "discovery incomplete: /me/joinedTeams -> HTTP 403" in captured.err
    url = "https://contoso.sharepoint.com/sites/finance"
    assert cli.main(["graph", "discover", "--toml", "--url", url, "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.startswith("# agentsync discover") and seen == ["all", url]


def test_graph_company_is_ignored_and_status_names_its_line(
    initialised: Config,
    fake_auth: type[FakeAuth],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """KISS K15: an old config's ``[graph] company`` still loads, never reaches the User-Agent, and status
    prints one WARN naming the line to delete."""
    cfg = _graph_config(initialised)
    path = Path(cfg)
    path.write_text(path.read_text(encoding="utf-8") + 'company = "Acme Corp"\n', encoding="utf-8")
    line = path.read_text(encoding="utf-8").splitlines().index('company = "Acme Corp"') + 1
    agents: list[str] = []

    def fake_discover(client: Any, *, known: Any = ()) -> discover.DiscoveryReport:
        agents.append(client._http.headers["User-Agent"])
        return discover.DiscoveryReport(())

    monkeypatch.setattr(discover, "discover_sources", fake_discover)
    cli.main(["discover", "--config", cfg])
    assert agents == [f"NONISV|agentsync|agentsync/{__version__}"]
    capsys.readouterr()
    cli.main(["status", "--config", cfg])
    warns = [ln for ln in capsys.readouterr().out.splitlines() if "config.graph_company" in ln]
    assert len(warns) == 1 and warns[0].startswith("[warn]")
    assert f"(fix: delete line {line} of {path})" in warns[0]
    path.write_text(path.read_text(encoding="utf-8").replace('company = "Acme Corp"\n', ""), encoding="utf-8")
    cli.main(["status", "--config", cfg])
    assert "config.graph_company" not in capsys.readouterr().out


def _synced(initialised: Config) -> str:
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    return cfg


def _stable_id(config: Config, rel_path: str) -> str:
    with Manifest(config.state_paths.db) as m:
        return next(r.stable_id for r in m.iter_items("source") if r.rel_path == rel_path)


@pytest.mark.parametrize(
    ("dry_run", "count", "tail"),
    [
        (True, 0, "0 cache entries would be removed"),
        (True, 1, "1 cache entry would be removed"),
        (True, 2, "2 cache entries would be removed"),
        (False, 1, "1 cache entry removed"),
        (False, 3, "3 cache entries removed"),
    ],
)
def test_purge_headline_spells_the_cache_count(
    dry_run: bool, count: int, tail: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The purge headline's cache count is "1 cache entry" or "N cache entries", never "entr(ies)" (rehearsal
    v10, finding 4); the dry run still names no commit count, the real run still does."""
    rep = governance.PurgeReport(
        selector="stable-id",
        reason=governance.PurgeReason.UPSTREAM_DELETED,
        dry_run=dry_run,
        items=(("contoso", "x"),),
        docs_paths=("mirror/contoso/plan.md",),
        commits_rewritten=0 if dry_run else 3,
        blobs_targeted=2,
        cache_entries_removed=count,
    )
    cli._print_purge(rep)
    (head,) = [line for line in capsys.readouterr().out.splitlines() if line.startswith("purge ")]
    assert head.endswith(f"2 blobs targeted · {tail}"), head
    assert "entr(ies)" not in head
    assert ("rewritten" in head) is not dry_run


@pytest.mark.parametrize("dry_run", [True, False])
def test_purge_marks_a_taken_path_after_its_path_line(
    dry_run: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 R94: a path another file's live page holds now is printed as a ``taken:`` line right after its
    ``path:`` line, in the preview as in the run, so the operator reads it as a page that stays."""
    rep = governance.PurgeReport(
        selector="stable-id",
        reason=governance.PurgeReason.UPSTREAM_DELETED,
        dry_run=dry_run,
        items=(("contoso", "x"),),
        docs_paths=("mirror/contoso/plan.md",),
        taken_paths=("mirror/contoso/plan.md",),
        blobs_targeted=1,
        cache_entries_removed=0,
    )
    cli._print_purge(rep)
    lines = capsys.readouterr().out.splitlines()
    taken = (
        "  taken: mirror/contoso/plan.md (another file's live page is there now: its manifest row and index "
        "lines stay)"
    )
    assert lines.count(taken) == 1
    assert lines.index(taken) > lines.index("  path: mirror/contoso/plan.md")


def test_accept_deletions_help_says_an_incomplete_pass_applies_none(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 R54: the command list's line for ``accept-deletions`` says what its docstring and the incomplete
    alarm say: the removals apply only after a pass that lists the source in full."""
    assert cli.main(["--help"]) == cli.EXIT_OK
    out = " ".join(capsys.readouterr().out.split())
    assert (
        "apply its removals (a pass that does not list SOURCE in full applies none and keeps the breaker)"
        in out
    )


def test_purge_removes_every_blob_and_the_item_never_comes_back(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C15 req 37 + 41 through the CLI, then the cycle's suppression list keeps it purged."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    page = "mirror/source/projects/sample.txt.md"
    blob = git(repo, "rev-parse", f"HEAD:{page}").strip()
    sid = _stable_id(initialised, "projects/sample.txt")
    capsys.readouterr()
    assert cli.main(["purge", f"id={sid}", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "dry run" in out and (repo / page).is_file()
    assert "  taken: " not in out  # only a path another file's live page holds is marked taken
    # A dry run changed nothing, so its headline says what would go and names no commit count
    (head,) = [line for line in out.splitlines() if line.startswith("purge ")]
    assert head.endswith(" · 1 cache entry would be removed") and "rewritten" not in head
    assert "note: up to " in out and " would be rewritten" in out and "commit(s)" not in out  # U71
    rc = cli.main(
        ["purge", f"id={sid}", "--source", "source", "--reason", "erasure-request", "--config", cfg]
    )
    out = capsys.readouterr().out
    assert rc == cli.EXIT_OK, out
    assert "VERIFIED" in out and page in out
    assert " 1 commit rewritten · " in out and re.search(r" · 1 cache entry removed$", out, re.M)
    gone = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", blob], capture_output=True, check=False)
    assert gone.returncode != 0  # the blob is unreadable afterwards
    audit = governance.read_audit(initialised.state_paths.root)
    assert any(a.get("reason") == "erasure-request" for a in audit)
    assert "sample.txt" not in json.dumps(audit)  # hashes only, never the path or content
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # the source file still exists upstream
    assert not (repo / page).exists()
    assert "sample.txt.md" not in git(repo, "log", "--all", "--name-only", "--format=")
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    assert cli.main(["purge", "--config", cfg]) == cli.EXIT_USAGE


def test_purge_queue_dry_run_previews_and_writes_nothing(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Field report 2026-10-05: `purge --queue --dry-run` executed the queued purges."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    page = "mirror/source/projects/sample.txt.md"
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(initialised.state_paths.root, selector, governance.PurgeReason.OPERATOR)
    head = git(repo, "rev-parse", "HEAD").strip()
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "dry run" in out and "1 queued purge previewed" in out and "; 1 queued" in out
    assert git(repo, "rev-parse", "HEAD").strip() == head and (repo / page).is_file()
    assert len(governance.pending_purges(initialised.state_paths.root)) == 1


def test_purge_queue_check_names_no_command_under_no_next_hint(
    initialised: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bring-back S16: install.sh prints the loop's WAITING ON YOU line for queued purges, so its status
    check carries a note and no second ``fix:``; by hand the fix is the command."""
    selector = governance.PurgeSelector(source_id="source", path_glob="*")
    assert governance.enqueue_purge(initialised.state_paths.root, selector, governance.PurgeReason.OPERATOR)

    def check() -> doctor.CheckResult:
        (found,) = [c for c in cli._governance_checks(initialised) if c.name == "governance.purge_queue"]
        return found

    by_hand = check()
    assert by_hand.severity is doctor.Severity.WARN and by_hand.fix == (
        "~/.local/bin/agentsync purge --queue --dry-run (a preview that writes nothing); "
        "then ~/.local/bin/agentsync purge --queue"
    )
    _assert_fix_parses(by_hand.fix)
    monkeypatch.setenv(cli.NO_NEXT_HINT_ENV, "1")
    quiet = check()
    assert not quiet.ok and quiet.severity is doctor.Severity.WARN and quiet.detail == by_hand.detail
    assert quiet.fix is None and quiet.note == "yours: see WAITING ON YOU"
    assert doctor.format_results([quiet]).endswith("(yours: see WAITING ON YOU)")


def test_purge_queue_skips_a_held_source_and_keeps_it_queued(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Field N1: `purge --queue` skips a queued purge on a held source; it stays queued, nothing written."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    page = "mirror/source/projects/sample.txt.md"
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(initialised.state_paths.root, selector, governance.PurgeReason.OPERATOR)
    assert cli.main(["hold", "source", "--reason", "matter 7", "--owner", "legal", "--config", cfg]) == 0
    head = git(repo, "rev-parse", "HEAD").strip()
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "0 queued purges run; 1 still queued"
    # R96: the held entry has a report line with its reason, as a kept one does; Q47: "not run", which is
    # what happened, not NOT VERIFIED and run counts of zero
    assert (
        "purge stable-id (operator): not run\n  note: stays queued: purge suspended by legal/records hold: "
        in out
    )
    assert "NOT VERIFIED" not in out and "0 items" not in out and "remote:" not in out
    assert sid not in out
    assert git(repo, "rev-parse", "HEAD").strip() == head and (repo / page).is_file()
    assert [q.selector for q in governance.pending_purges(initialised.state_paths.root)] == [selector]


def test_purge_queue_keeps_an_upstream_deletion_of_a_live_file_and_does_not_count_it_as_run(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C8: an upstream deletion of a file the manifest lists again stays queued with its reason; the last line
    counts only the entries that ran.  No run clears it while the file is listed, so it is no wait, no doctor
    WARN and no failed exit, only a note (B13 round 2, R49: a WAITING ON YOU line sent the operator to a run
    that exited 1 and cleared nothing, on every sync)."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    page = "mirror/source/projects/sample.txt.md"
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    reason = governance.PurgeReason.UPSTREAM_DELETED
    assert governance.enqueue_purge(initialised.state_paths.root, selector, reason)
    head = git(repo, "rev-parse", "HEAD").strip()
    kept = governance.kept_purges(1)

    step = loop.next_step(initialised)
    assert not any("queued purge" in w for w in step.waits) and "governance.purge_queue" not in step.checks
    assert kept in step.notes
    lines = cli._status_lines(initialised)
    said = "queued purges kept: 1 (the governance.purge_queue line says why)"  # P118: the sentence once
    assert said in lines and not any(x.startswith("queued purges: ") for x in lines)
    (check,) = [c for c in cli._governance_checks(initialised) if c.name == "governance.purge_queue"]
    assert check.ok and check.severity is doctor.Severity.INFO and check.fix is None and check.detail == kept
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "0 queued purges previewed (dry run, nothing written); 1 queued"
    # Q47: a preview of a kept entry says it is skipped, not "dry run · ... would be removed"
    assert "purge stable-id (upstream-deleted): not run\n  note: stays queued: " in out
    assert "dry run ·" not in out and "would be removed" not in out
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "purge stable-id (upstream-deleted): not run\n  note: stays queued: " in out
    assert "NOT VERIFIED" not in out and "0 items" not in out
    assert out.splitlines()[-1] == "0 queued purges run; 1 stays queued while its file is listed"
    assert sid not in out and "sample" not in out
    assert git(repo, "rev-parse", "HEAD").strip() == head and (repo / page).is_file()
    assert [q.selector for q in governance.pending_purges(initialised.state_paths.root)] == [selector]


def test_a_kept_upstream_deletion_beside_a_runnable_purge_leaves_a_wait_for_the_runnable_one(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """R49, the mixed case: one kept upstream deletion and one held operator purge.  The wait, status and
    doctor count only the entry a run can clear; the run exits 1 for it and names both. B13 round 28 I91: the
    held one is no wait either, only a note naming the release; nothing invites a run that refuses."""
    cfg = _synced(initialised)
    sid = _stable_id(initialised, "projects/sample.txt")
    root = initialised.state_paths.root
    live = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, live, governance.PurgeReason.UPSTREAM_DELETED)
    other = governance.PurgeSelector(source_id="source", path_glob="nothing/*")
    assert governance.enqueue_purge(root, other, governance.PurgeReason.OPERATOR)
    assert cli.main(["hold", "source", "--reason", "matter 7", "--owner", "legal", "--config", cfg]) == 0

    step = loop.next_step(initialised)
    assert not [w for w in step.waits if "queued purge" in w], step.waits
    assert governance.kept_purges(1) in step.notes
    release = "`~/.local/bin/agentsync hold source --release --owner <name>`"
    # each hold by name, never "the hold above" (B13 round 29 C115, C132)
    assert any(
        n.startswith("1 queued purge waits on the hold on source 'source'; once its records owner")
        and release in n
        for n in step.notes
    )
    lines = cli._status_lines(initialised)
    assert not any(x.startswith("queued purges: ") for x in lines), lines
    assert any(x.startswith("queued purges held: 1 (") for x in lines) and any(
        x.startswith("queued purges kept: 1 ") for x in lines
    )
    (check,) = [c for c in cli._governance_checks(initialised) if c.name == "governance.purge_queue"]
    assert not check.ok and check.severity is doctor.Severity.WARN and check.fix is None
    assert check.detail.startswith("1 purge request queued (1 operator: a purge queued by hand)")
    assert (
        governance.kept_purges(1) in check.detail and "waits on the hold on source 'source'" in check.detail
    )
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert "  note: stays queued: purge suspended by legal/records hold: " in out
    assert out.splitlines()[-1] == "0 queued purges run; 2 still queued (1 of them while its file is listed)"


def _state_md(config: Config) -> str:
    return config.layout.state_md.read_text(encoding="utf-8")


_REFUSED = pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of any mode")


@pytest.mark.parametrize(
    "how",
    [
        "a hold on all",
        "a lost hold",
        "a hold list that cannot be read",
        pytest.param("a hold list refused", marks=_REFUSED),
        pytest.param("a hold record refused", marks=_REFUSED),
    ],
)
def test_state_md_invites_no_queued_purge_a_hold_keeps(
    initialised: Config, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, how: str
) -> None:
    """B13 round 29 C204 (ruling 32): STATE.md invited `purge --queue` under a hold on all and under a lost
    hold, where status and the sync invite nothing. It splits the queue as they do, in ruling 27's words.
    B13 round 30 C348: a hold list or hold record this account cannot open (chmod 0) dropped every STATE.md
    extra, and the log said STATE.md was not written; the extras stay, the hold record named as itself."""
    _cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    holds = governance._holds_file(root)
    if how == "a lost hold":
        holds.write_text('{"holds": []}\n', encoding="utf-8")
    run_cycle(initialised, mode=CycleMode.RECONCILE)  # the cycle writes STATE.md; a sync's guard would stop
    if how == "a hold list that cannot be read":
        holds.write_text("{", encoding="utf-8")
        run_cycle(initialised, mode=CycleMode.RECONCILE)
    refused = {"a hold list refused": holds, "a hold record refused": governance.hold_record_file(root)}
    if how in refused:
        caplog.clear()
        refused[how].chmod(0)
        try:
            run_cycle(initialised, mode=CycleMode.RECONCILE)
        finally:
            refused[how].chmod(0o600)
        assert "STATE.md not written" not in caplog.text, caplog.text
    text = _state_md(initialised)
    # no invitation: the held note names `purge --queue` only after the release (C132)
    assert "purge --queue --dry-run" not in text and "(rewrites history)" not in text, text
    if how == "a hold on all":
        assert (
            "waits on the hold on all; once its records owner releases it (`~/.local/bin/agentsync hold "
            in text
        )
    elif how == "a lost hold":
        assert f"waiting; {governance.HOLD_LOST_WAIT}: status's governance.hold line says why" in text, text
    elif how == "a hold record refused":
        wait = governance.HOLD_RECORD_UNREAD_WAIT
        assert f"waiting; {wait}: status's governance.hold line says why" in text, text
        assert "- the hold record cannot be read; purge and compaction stay suspended" in text, text
    else:
        assert f"waiting; {governance.HOLD_UNREAD_WAIT}: status's governance.hold line says why" in text, text
        assert "- the hold list cannot be read; purge and compaction stay suspended" in text, text


def test_a_queued_purge_beside_an_unread_purge_record_is_counted_and_never_invited_c643(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 32 C643 (ruling 65): with purge-record.json damaged and a purge queued, status's warn, its
    summary and the loop's wait invited `purge --queue`, which refuses on the record. Each keeps the queued
    count and points at the governance.suppressed line instead. STATE.md is not rewritten in this state: the
    cycle stops on the record's own error before it writes it (measured here)."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    record = governance.purge_record_file(root)
    record.write_text("{", encoding="utf-8")
    assert governance.purge_record_unread(root)
    with pytest.raises(governance.GovernanceDamagedError):
        run_cycle(initialised, mode=CycleMode.RECONCILE)  # so STATE.md keeps its last pass's words
    step = loop.next_step(initialised)
    assert f"1 queued purge waits {governance.PURGE_RECORD_WAIT}" in step.waits, step.waits
    assert "governance.purge_queue" in step.checks, step
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (warn,) = [ln for ln in out if ln.startswith("[warn] governance.purge_queue ")]
    assert (
        "1 purge request queued (" in warn
        and "it waits on the purge record: the governance.suppressed" in warn
    )
    assert "queued purges: 1 (waits on the purge record: see governance.suppressed)" in out, out
    for said in ("\n".join(step.waits), "\n".join(out)):
        assert "purge --queue" not in said, said


def test_an_upstream_deleted_hand_purge_previews_a_lost_dlp_purge_as_cleared_while_gone_c649(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 32 C649 (ruling 70): an upstream-deleted hand purge that erases the item a lost DLP purge by
    id named closes it on each read while the item stays gone (C561), but its dry run said "this purge does
    not clear it". The preview says it clears it only while the item stays gone, with the lost purge's own
    redo; the clearing code is unchanged."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.DLP_REMEDIATION)
    governance._queue_file(root).rename(root / "queue.away")
    (rec,) = governance.lost_queued(root)
    entry = f"the dlp-remediation purge at {rec['at']}, a stable-id selector of source source"
    command = (
        f"~/.local/bin/agentsync purge {shlex.quote(f'id={sid}')} --source source --reason dlp-remediation"
    )
    hand = ["purge", "path=projects/sample.txt", "--source", "source", "--reason", "upstream-deleted"]
    capsys.readouterr()
    assert cli.main([*hand, "--dry-run", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert f"  lost from the queue: {entry}: {governance.LOST_CLEARED_WHILE_GONE}: `{command}`" in said, said
    assert "this purge does not clear it" not in said, said
    assert cli.main([*hand, "--config", cfg]) == cli.EXIT_OK
    assert governance.lost_queued(root) == []  # cleared, as the preview said, while the item stays gone


def test_one_status_replays_the_lost_queue_once_and_no_cache_outlives_it_c644(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 32 C644 (ruling 65): C520's guard added a fifth replay of the lost queue to every status.
    One status replays it once, through ``governance.read_only_build``; in the same process the hand purge,
    the next status and the sync each read the disk again, so a cache that outlived its build would keep the
    FAIL and stop the sync."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    governance._queue_file(root).rename(root / "queue.kept")
    calls: list[Path] = []
    real = governance._lost_queued

    def counted(state_dir: Path, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        calls.append(state_dir)
        return real(state_dir, *args, **kwargs)

    monkeypatch.setattr(governance, "_lost_queued", counted)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED and [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    assert len(calls) == 1, calls
    redo = ["purge", f"id={sid}", "--source", "source", "--reason", "erasure-request", "--config", cfg]
    assert cli.main(redo) == cli.EXIT_OK
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")], out
    assert not [ln for ln in out if "once the governance.purge_queue [FAIL] line is fixed" in ln], out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK


def test_state_md_still_invites_a_purge_no_hold_keeps(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C204's control: a hold on another source leaves the queued purge invited in STATE.md."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sel = governance.PurgeSelector(stable_id="contoso-volume:0042", source_id="source")
    assert governance.enqueue_purge(root, sel, governance.PurgeReason.ERASURE_REQUEST)
    hold = ["hold", "contoso-other", "--reason", "hr", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    run_cycle(initialised, mode=CycleMode.RECONCILE)
    assert "then run `~/.local/bin/agentsync purge --queue` (rewrites history)" in _state_md(initialised)


@pytest.mark.parametrize("shape", ["docs", "path"])
def test_a_sourceless_queued_purge_under_a_hold_on_its_one_source_is_held(
    initialised: Config, capsys: pytest.CaptureFixture[str], shape: str
) -> None:
    """B13 round 29 C205 (ruling 32): a sourceless docs= or path= entry (the cycle never queues one; it comes
    only from a hand-edited queue or a direct enqueue_purge call, round 30 C356) under a hold on the one
    source it reaches was invited, then refused. It is held by the sources it resolves to, read from the
    manifest as the purge seeds them."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    text = f"docs={page}" if shape == "docs" else "path=projects/sample.txt"
    sel = governance.PurgeSelector.parse(text, source_id=None)
    assert governance.enqueue_purge(root, sel, governance.PurgeReason.DLP_REMEDIATION)
    hold = ["hold", "source", "--reason", "matter 7", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    step = loop.next_step(initialised)
    assert not [w for w in step.waits if "purge --queue" in w], step.waits
    release = "`~/.local/bin/agentsync hold source --release --owner <name>`"
    assert any("waits on the hold on source 'source'" in n and release in n for n in step.notes), step.notes
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if "purge --queue --dry-run" in ln], out
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_FAILED
    assert _page_kept(initialised, page)


def test_a_held_queue_logs_one_counted_warning_per_hold(
    initialised: Config, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 29 C176 (ruling 32): a purge --queue run under a hold logged one identical WARNING per held
    entry. One counted WARNING per hold."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    for n in range(3):
        sel = governance.PurgeSelector(stable_id=f"contoso-volume:004{n}", source_id="source")
        assert governance.enqueue_purge(root, sel, governance.PurgeReason.ERASURE_REQUEST)
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="agentsync.governance"):
        assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_FAILED
    kept = [r.getMessage() for r in caplog.records if " kept: " in r.getMessage()]
    assert len(kept) == 1 and kept[0].startswith(
        "governance: 3 queued purges kept: purge suspended by legal/records hold:"
    ), kept


def test_the_kept_purges_line_counts_once_for_one_kind_and_totals_several(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 29 C112, C125 (one defect): the kept-purges line read "queued purges kept: 1: 1 queued purge
    is kept until ...". One kind gives its own counted sentence; several keep the total, then each."""
    _synced(initialised)
    _queue_upstream(initialised, "projects/sample.txt")
    _runnable, kept = governance.partition_purges(initialised.state_paths)
    (one,) = governance.kept_lines(kept)
    assert f"queued purges kept: {one}" in cli._status_lines(initialised, checks_beside=False), (
        cli._status_lines(initialised, checks_beside=False)
    )
    assert not [
        x
        for x in cli._status_lines(initialised, checks_beside=False)
        if x.startswith("queued purges kept: 1: ")
    ]
    esc = governance.PurgeSelector(
        stable_id=_stable_id(initialised, "projects/sample.txt"), source_id="source"
    )
    assert governance.enqueue_purge(
        initialised.state_paths.root, esc, governance.PurgeReason.LABEL_ESCALATION
    )
    _runnable, kept = governance.partition_purges(initialised.state_paths)
    two = governance.kept_lines(kept)
    assert len(two) == 2 and f"queued purges kept: 2: {'; '.join(two)}" in cli._status_lines(
        initialised, checks_beside=False
    )


def test_no_purge_reasons_gloss_repeats_its_own_name() -> None:
    """B13 round 29 C146: the purge_queue warn read "(3 label-escalation: a label escalation)". Each gloss
    says what triggered the purge, never its key again."""
    for reason, gloss in governance.PURGE_REASON_WORDS.items():
        assert reason.value.replace("-", " ") not in gloss, (reason, gloss)
    assert set(governance.PURGE_REASON_WORDS) == set(governance.PurgeReason)


def test_a_clean_state_lists_the_hold_list_and_the_queue_as_checked(initialised: Config) -> None:
    """B13 round 29 C155: a hold list that read with no hold, and an empty queue, printed no line, so the
    check total changed on one Mac and a passing hold list was never listed. One ok line each."""
    _synced(initialised)
    checks = [
        c
        for c in cli._governance_checks(initialised)
        if c.name in ("governance.hold", "governance.purge_queue")
    ]
    assert [(c.name, c.ok, c.detail) for c in checks] == [
        ("governance.hold", True, "no hold set (no hold list on disk)"),
        ("governance.purge_queue", True, "no purge queued"),
    ], checks


def test_the_hold_lines_ok_words_say_whether_a_hold_list_was_read_c624(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 32 C624 (ruling 64): with no holds.json on disk the ok line said "(hold list read)". It
    says "(no hold list on disk)" then, and "(hold list read)" once a hold set and released leaves an empty
    list."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    assert not os.path.lexists(governance._holds_file(root))
    for args in (["--reason", "matter 8", "--owner", "Ada"], ["--release", "--owner", "Ada"]):
        assert cli.main(["hold", "all", *args, "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert governance._holds_file(root).is_file()
    (hold,) = [c for c in cli._governance_checks(initialised) if c.name == "governance.hold"]
    assert (hold.ok, hold.detail) == (True, "no hold set (hold list read)"), hold


def test_a_governance_folder_gone_with_a_purge_recorded_names_the_folder_in_every_lost_file_c606(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 32 C606 (ruling 63): governance/ moved aside after an erasure, no hold: the suppression FAIL
    credited "the audit trail" no longer on disk and sent the person to suppressed.json alone, the ok lines
    said a hold list was read and no purge was queued, and `purge --accept-lost <at>` wrote a new one-line
    audit trail over the lost one, after which every line read ok. The FAIL names the folder, credits
    purge-record.json and leads its fix with the whole-folder put-back, keeping each <at>; --accept-lost
    refuses without --folder-lost; the folder put back clears it; with no copy, --folder-lost first writes
    ``audit-trail-lost`` to the new audit trail and to purge-record.json."""
    cfg, root, page = _erased(initialised, capsys)
    gov = governance.governance_dir(root)
    kept = root / "governance.kept"
    gov.rename(kept)
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.")]
    lead = f" — {gov}/ {governance.GOVERNANCE_GONE_HEAD}: "
    assert rc == cli.EXIT_FAILED and failed.startswith("[FAIL] governance.suppressed ") and lead in failed
    assert "suppressed, kept by purge-record.json (the erasure-request purge at " in failed, failed
    assert "the audit trail records" not in failed, failed
    whole = f"(fix: the person puts agentsync's governance folder ({doctor._shell_path(gov)}) back whole"
    assert whole in failed and "purge --accept-lost <at> --folder-lost" in failed, failed
    assert _ok_line(out, "governance.hold") == governance.HOLD_LIST_GONE, out
    assert _ok_line(out, "governance.purge_queue") == governance.QUEUE_GONE_OK, out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert f"{gov}/ {governance.GOVERNANCE_GONE_HEAD}" in capsys.readouterr().err
    (lost,) = governance.lost_suppressions(root)
    accept = ["purge", "--accept-lost", lost["at"], "--config", cfg]
    for extra in ([], ["--dry-run"]):
        assert cli.main([*accept, *extra]) == cli.EXIT_FAILED
        err = capsys.readouterr().err
        assert "so nothing is accepted: the person puts agentsync's governance folder (" in err, err
        assert not os.path.lexists(gov)
    assert cli.main(["purge", "--folder-lost", "--config", cfg]) == cli.EXIT_USAGE
    # the folder put back whole clears it, and --folder-lost is then refused
    kept.rename(gov)
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_OK and not [ln for ln in out if ln.startswith("[FAIL] ")], out
    assert cli.main([*accept, "--folder-lost"]) == cli.EXIT_FAILED
    assert "--folder-lost goes only while" in capsys.readouterr().err
    # with no copy left: --folder-lost writes the old trail's loss first, then the acceptance
    gov.rename(kept)
    assert cli.main([*accept, "--folder-lost", "--dry-run"]) == cli.EXIT_OK
    preview = capsys.readouterr().out
    assert cli.FOLDER_LOST_WOULD in preview and cli.FOLDER_LOST_DONE not in preview, preview
    assert not os.path.lexists(gov)
    assert cli.main([*accept, "--folder-lost"]) == cli.EXIT_OK
    act = capsys.readouterr().out
    assert act.startswith(
        f"accepted the suppression list's loss of the erasure-request purge at {lost['at']} (audited): "
        f"{cli.FOLDER_LOST_DONE}; "
    )
    # what stays out is credited to what keeps it, the store the FAIL named, never the trail just recorded as
    # lost (B13 round 33 C707, C780, C743; ruling 79)
    for said in (preview, act):
        assert governance.ACCEPT_PATH_KEPT_RECORD in said, said
        assert "by the content fingerprints in purge-record.json" in said, said
        assert governance.ACCEPT_PATH_KEPT not in said and "fingerprints in agentsync's audit" not in said, (
            said
        )
    trail = [json.loads(ln) for ln in governance.audit_path(root).read_text(encoding="utf-8").splitlines()]
    assert [r["action"] for r in trail] == ["audit-trail-lost", "suppression-lost-accepted"], trail
    recorded = [r["action"] for r in governance.recorded_purges(root)]
    assert recorded[-2:] == ["audit-trail-lost", "suppression-lost-accepted"], recorded
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_OK and not [ln for ln in out if ln.startswith("[FAIL] ")], out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert not (initialised.docs_repo / page).exists()


def _erased_and_list_gone(initialised: Config, capsys: pytest.CaptureFixture[str]) -> tuple[str, Path, str]:
    """:func:`_erased`, then suppressed.json moved aside: the config path, the state folder, the purge's
    time."""
    cfg, root, _page = _erased(initialised, capsys)
    path = governance._suppress_file(root)
    path.rename(path.with_suffix(".kept"))
    (lost,) = governance.lost_suppressions(root)
    return cfg, root, str(lost["at"])


def _second_lost_purge(root: Path) -> str:
    """A second verified purge in the trail and in purge-record.json, whose item the list never had: its
    time."""
    at = "2026-10-01T00:00:00Z"
    item = {"action": "purge", "at": at, "reason": "dlp-remediation", "source_id": "source"}
    governance.append_audit(root, {**item, "path_sha256": None, "stable_id_sha256": governance._sha("c1")})
    line = {"action": "purge-summary", "at": at, "reason": "dlp-remediation", "verified": True}
    line |= {"selector_kind": "stable-id", "selector_sha256": governance._sha("sel-c1")}
    line["source_id"] = "source"
    governance.append_audit(root, line)
    governance.record_purges(root)
    return at


def test_an_audit_trail_that_is_a_link_to_nothing_is_never_a_lost_trail_c741(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C741's review: a dangling audit.jsonl read as a missing file, so a gone volume read as a lost trail and
    invited --folder-lost. It is not read, and the act gives its own words, dry run included."""
    cfg, root, at = _erased_and_list_gone(initialised, capsys)
    audit = governance.audit_path(root)
    audit.unlink()
    audit.symlink_to(root / "gone-volume" / "audit.jsonl")
    assert not governance.audit_trail_lost(root)
    assert governance._audit_read(root) == ([], False)
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert rc == cli.EXIT_FAILED and "the audit trail records" in failed, failed
    assert governance.TRAIL_LOST_HEAD not in failed and "--folder-lost" not in failed, failed
    for extra in ([], ["--dry-run"], ["--folder-lost", "--dry-run"]):
        assert cli.main(["purge", "--accept-lost", at, *extra, "--config", cfg]) == cli.EXIT_FAILED
        err = capsys.readouterr().err
        assert err.startswith(f"error: state: {audit}") and "symlink to nothing" in err, err
        assert governance.TRAIL_LOST_HEAD not in err, err


def test_a_trail_read_error_no_chmod_fixes_is_its_own_line_never_the_groups_crash_c741(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """C741's review: an unread trail's error that is no refused state path re-raised out of the governance
    group: `check crashed`, and no governance.suppressed line. It stays governance.audit's own."""
    cfg, root, _at = _erased_and_list_gone(initialised, capsys)
    audit = governance.audit_path(root)
    failure = governance.GovernanceError(f"{audit} cannot be opened: Input/output error")
    failure.__cause__ = OSError(errno.EIO, "Input/output error", str(audit))
    monkeypatch.setattr(governance, "audit_unread", lambda _root: failure)
    _rc, out = _status(cfg, capsys)
    assert [ln for ln in out if ln.startswith("[FAIL] governance.audit ")], out
    assert [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")], out
    assert not [ln for ln in out if "check crashed" in ln and " governance " in ln], out


def _trail_lost_lines(root: Path) -> int:
    """How many ``audit-trail-lost`` lines audit.jsonl holds, by bytes, whatever they decode as."""
    return governance.audit_path(root).read_bytes().count(b"audit-trail-lost")


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_an_audit_trail_this_account_cannot_open_is_never_a_lost_trail_c741(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 33 C741 (ruling 77): audit.jsonl at 0000 read as an empty trail, so the FAIL status's NEXT
    names first opened "no longer holds purge lines purge-record.json keeps" and offered --folder-lost, whose
    act would write ``audit-trail-lost`` into a trail agentsync never read. The FAIL keeps the audit trail's
    credit, and the act gives the trail's own chmod, dry run included."""
    cfg, root, at = _erased_and_list_gone(initialised, capsys)
    audit = governance.audit_path(root)
    before = audit.read_bytes()
    audit.chmod(0o000)
    try:
        assert not governance.audit_trail_lost(root)
        rc, out = _status(cfg, capsys)
        (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
        assert rc == cli.EXIT_FAILED and "the audit trail records" in failed, failed
        assert governance.TRAIL_LOST_HEAD not in failed and "--folder-lost" not in failed, failed
        chmod = f"chmod 600 {doctor._shell_path(audit)}"
        assert any(ln.startswith("[FAIL] governance.audit ") and chmod in ln for ln in out), out
        for extra in ([], ["--dry-run"], ["--folder-lost"], ["--folder-lost", "--dry-run"]):
            assert cli.main(["purge", "--accept-lost", at, *extra, "--config", cfg]) == cli.EXIT_FAILED
            err = capsys.readouterr().err
            assert chmod in err and f"{audit} cannot be opened" in err, (extra, err)
            assert governance.TRAIL_LOST_HEAD not in err and "--folder-lost" not in err, (extra, err)
    finally:
        audit.chmod(0o600)
    assert audit.read_bytes() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_trail_of_only_writable_bytes_is_refused_too_c741(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling 77's governance.audit: a 0200 trail passes the append open the check makes, and cannot be read,
    so nothing can be judged from it: its own FAIL, with its chmod."""
    cfg, root, _at = _erased_and_list_gone(initialised, capsys)
    audit = governance.audit_path(root)
    audit.chmod(0o200)
    try:
        _rc, out = _status(cfg, capsys)
        chmod = f"chmod 600 {doctor._shell_path(audit)}"
        assert any(ln.startswith("[FAIL] governance.audit ") and chmod in ln for ln in out), out
    finally:
        audit.chmod(0o600)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize("extra", [[], ["--dry-run"], ["--folder-lost"]])
def test_a_governance_folder_this_account_cannot_open_gives_its_own_chmod_c741(
    initialised: Config, capsys: pytest.CaptureFixture[str], extra: list[str]
) -> None:
    """C741: governance/ at 0000 gave the trail-lost refusal and offered --folder-lost; its chmod is the
    fix."""
    cfg, root, at = _erased_and_list_gone(initialised, capsys)
    gov = governance.governance_dir(root)
    gov.chmod(0o000)
    try:
        assert not governance.audit_trail_lost(root)
        assert cli.main(["purge", "--accept-lost", at, *extra, "--config", cfg]) == cli.EXIT_FAILED
        err = capsys.readouterr().err
    finally:
        gov.chmod(0o700)
    assert f"chmod 700 {doctor._shell_path(gov)}" in err, err
    assert governance.TRAIL_LOST_HEAD not in err and "--folder-lost" not in err, err
    assert _trail_lost_lines(root) == 0


@pytest.mark.parametrize("shape", ["file", "dangling"])
def test_a_governance_folder_that_is_not_one_gives_its_put_back_c741(
    initialised: Config, capsys: pytest.CaptureFixture[str], shape: str
) -> None:
    """C741: governance/ a file or a link to nothing gave the trail-lost refusal; it gives its own words."""
    cfg, root, at = _erased_and_list_gone(initialised, capsys)
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.kept")
    if shape == "file":
        gov.write_text("not a folder\n", encoding="utf-8")
    else:
        gov.symlink_to(root / "nowhere")
    assert not governance.audit_trail_lost(root)
    assert not governance.audit_trail_loss_said(root)
    for extra in ([], ["--dry-run"], ["--folder-lost"]):
        assert cli.main(["purge", "--accept-lost", at, *extra, "--config", cfg]) == cli.EXIT_FAILED
        err = capsys.readouterr().err
        assert err.startswith(f"error: state: {gov}"), err
        assert governance.TRAIL_LOST_HEAD not in err and "--folder-lost" not in err, err
    assert os.path.lexists(gov) and not (root / "governance.kept" / "x").exists()


def test_a_trail_that_is_not_utf8_fails_its_own_check_and_takes_no_loss_line_c741(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C741: one non-UTF-8 byte read as an empty trail: governance.audit said nothing, and --folder-lost
    exited 0 and appended ``audit-trail-lost`` to a trail that was never lost, which nothing clears after."""
    cfg, root, at = _erased_and_list_gone(initialised, capsys)
    audit = governance.audit_path(root)
    with audit.open("ab") as f:
        f.write(b'{"action": "note", "why": "\xff"}\n')
    before = audit.read_bytes()
    assert not governance.audit_trail_lost(root)
    rc, out = _status(cfg, capsys)
    (bad,) = [ln for ln in out if ln.startswith("[FAIL] governance.audit ")]
    assert rc == cli.EXIT_FAILED and "is not the audit trail agentsync can read" in bad, bad
    assert "the person restores " in bad and "--folder-lost" not in bad, bad
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert "the audit trail records" in failed and governance.TRAIL_LOST_HEAD not in failed, failed
    for extra in ([], ["--dry-run"], ["--folder-lost"], ["--folder-lost", "--dry-run"]):
        assert cli.main(["purge", "--accept-lost", at, *extra, "--config", cfg]) == cli.EXIT_FAILED
        assert "is not the audit trail agentsync can read" in capsys.readouterr().err, extra
    assert audit.read_bytes() == before and _trail_lost_lines(root) == 0


@pytest.mark.parametrize("how", ["deleted", "folder moved"])
def test_a_trail_really_gone_still_reads_as_lost_c741(
    initialised: Config, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """C741's other side: a missing audit.jsonl is read and empty, so a deleted trail and a moved folder stay
    the loss they are, and --folder-lost still takes them."""
    cfg, root, at = _erased_and_list_gone(initialised, capsys)
    if how == "deleted":
        governance.audit_path(root).unlink()
    else:
        governance.governance_dir(root).rename(root / "governance.kept")
    assert governance.audit_trail_lost(root)
    assert governance.audit_unread(root) is None
    assert cli.main(["purge", "--accept-lost", at, "--config", cfg]) == cli.EXIT_FAILED
    assert "so nothing is accepted" in capsys.readouterr().err
    assert cli.main(["purge", "--accept-lost", at, "--folder-lost", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert _trail_lost_lines(root) == 1


def _ok_line(out: Sequence[str], name: str) -> str:
    """The detail of status's one [ok] line for check ``name``."""
    (line,) = [ln for ln in out if ln.startswith(f"[ok  ] {name} ")]
    return line.split(" — ", 1)[1]


def _queued_and_recorded(initialised: Config, capsys: pytest.CaptureFixture[str]) -> tuple[str, Path]:
    """A synced setup with a DLP purge of the sample page queued, in the trail and in purge-record.json."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    dlp = governance.PurgeSelector.parse("docs=mirror/source/projects/sample.txt.md", source_id=None)
    assert governance.enqueue_purge(root, dlp, governance.PurgeReason.DLP_REMEDIATION)
    governance.record_purges(root)
    capsys.readouterr()
    return cfg, root


@pytest.mark.parametrize("which", ["governance.suppressed", "governance.purge_queue"])
def test_the_listing_note_beside_a_lost_list_says_what_its_fail_says_c722_c747(
    initialised: Config, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    """B13 round 33 C722, C747 (ruling 81): the note read `has lost a purge purge-record.json records`, a
    stutter, with governance/ gone; and with the folder re-created it credited the audit trail beside a FAIL
    saying the trail no longer holds that purge, on either list. Each form says what its FAIL says, and the
    folder's stays first; after the first --folder-lost the credit stays the record's."""
    if which == "governance.suppressed":
        cfg, root, _page = _erased(initialised, capsys)
        _second_lost_purge(root)
    else:
        cfg, root = _queued_and_recorded(initialised, capsys)
    role = "the suppression list" if which == "governance.suppressed" else "the purge queue"
    tail = (
        f"; no sync lists it again until the person fixes it; the {which} [FAIL] line says what to do first"
    )
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.kept")
    gone = (
        f"as of its last walk: {role} has lost a purge that purge-record.json records: agentsync's "
        f"governance folder is missing{tail}"
    )
    assert cli._governance_listing_note(initialised) == gone
    hold = ["hold", "contoso-matter", "--reason", "matter 8", "--owner", "Ada", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK and gov.is_dir()
    capsys.readouterr()
    assert governance.audit_trail_lost(root)
    kept = (
        f"as of its last walk: {role} has lost a purge that purge-record.json records: agentsync's audit "
        f"trail no longer holds it{tail}"
    )
    assert cli._governance_listing_note(initialised) == kept
    for note in (gone, kept):  # the setup report's not-judged bucket reads both (lane RA's regex, ruling 81)
        assert setup_report._LISTING_GOVERNANCE_RE.search(f"(… ({note})"), note
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith(f"[FAIL] {which} ")]
    assert governance.TRAIL_LOST_HEAD in failed and "the audit trail records" not in failed, failed
    if which == "governance.suppressed":
        lost = sorted(r["at"] for r in governance.lost_suppressions(root))
        assert cli.main(["purge", "--accept-lost", lost[0], "--folder-lost", "--config", cfg]) == cli.EXIT_OK
        capsys.readouterr()
        assert not governance.audit_trail_lost(root)
        assert cli._governance_listing_note(initialised) == kept
    # the folder put back whole: the audit trail holds it again, and its words are back
    gov.rename(root / "governance.new")
    (root / "governance.kept").rename(gov)
    assert governance.queue_lost(root) is None or which == "governance.suppressed"


def test_the_listing_note_keeps_the_audit_trails_words_where_the_fail_does_c747(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C747's other side: the suppression list moved aside with the trail whole: the FAIL credits the
    trail."""
    _cfg, root, _page = _erased(initialised, capsys)
    path = governance._suppress_file(root)
    path.rename(path.with_suffix(".kept"))
    note = cli._governance_listing_note(initialised)
    assert note is not None and "the suppression list has lost a purge the audit trail records; " in note, (
        note
    )
    assert "purge-record.json" not in note, note


def test_the_ok_lines_name_no_record_that_is_not_there_c749(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 33 C749: C606's review added two ok-line forms no test read, over the real status path: with
    no hold-record.json, the hold line names no hold record; with no purge-record.json, the queue line names
    no purge record. (A sync pass's record_holds writes hold-record.json, so the first case unlinks it.)"""
    cfg, root, _page = _erased(initialised, capsys)
    gov = governance.governance_dir(root)
    kept = root / "governance.kept"
    gov.rename(kept)
    record = governance.hold_record_file(root)
    if record.exists():
        record.unlink()
    _rc, out = _status(cfg, capsys)
    line = _ok_line(out, "governance.hold")
    assert line == governance.HOLD_LIST_GONE_UNRECORDED and "hold record read" not in line, line


def test_the_queue_ok_line_names_no_purge_record_that_is_not_there_c749(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C749's queue half: no purge ran, so no purge-record.json; a hold record names a scope, so governance/
    moved aside is ruling 63's case, and the lost hold's FAIL stands beside the ok line."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    assert not os.path.lexists(governance.purge_record_file(root))
    hold = ["hold", "contoso-matter", "--reason", "matter 8", "--owner", "Ada", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    capsys.readouterr()
    governance.governance_dir(root).rename(root / "governance.kept")
    _rc, out = _status(cfg, capsys)
    line = _ok_line(out, "governance.purge_queue")
    assert line == governance.QUEUE_GONE_UNRECORDED and "purge-record.json" not in line, line
    assert [ln for ln in out if ln.startswith("[FAIL] governance.hold ")], out


def test_folder_lost_is_judged_by_the_trails_content_never_by_the_folder_alone_c606(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C606's review: --folder-lost was gated on governance/ being absent, but any write re-creates it, the
    first --folder-lost included. With two lost purges the second acceptance the FAIL named was refused; and
    a `hold` after the folder's loss re-created it with a fresh audit trail, after which plain --accept-lost
    wrote no ``audit-trail-lost`` line and the FAIL credited "the audit trail". The trail's loss is judged by
    content (purge-record.json keeps purge lines the trail lacks, and no ``audit-trail-lost`` says so)."""
    cfg, root, _page = _erased(initialised, capsys)
    at = "2026-10-01T00:00:00Z"
    item = {"action": "purge", "at": at, "reason": "dlp-remediation", "source_id": "source"}
    governance.append_audit(root, {**item, "path_sha256": None, "stable_id_sha256": governance._sha("c1")})
    line = {"action": "purge-summary", "at": at, "reason": "dlp-remediation", "verified": True}
    line |= {"selector_kind": "stable-id", "selector_sha256": governance._sha("sel-c1")}
    line["source_id"] = "source"
    governance.append_audit(root, line)
    governance.record_purges(root)
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.kept")
    hold = ["hold", "contoso-matter", "--reason", "matter 8", "--owner", "Ada", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK and gov.is_dir()  # the folder is there again, a fresh trail in it
    assert governance.audit_trail_lost(root)
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert rc == cli.EXIT_FAILED and f" — {governance.TRAIL_LOST_HEAD}: " in failed, failed
    assert "the audit trail records" not in failed and "--folder-lost" in failed, failed
    lost = sorted(r["at"] for r in governance.lost_suppressions(root))
    assert len(lost) == 2, lost
    assert cli.main(["purge", "--accept-lost", lost[0], "--config", cfg]) == cli.EXIT_FAILED
    assert governance.TRAIL_LOST_HEAD + ", so nothing is accepted" in capsys.readouterr().err
    # each as the FAIL names it; the loss line written once
    assert cli.main(["purge", "--accept-lost", lost[0], "--folder-lost", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    # the record left is still only in purge-record.json, whatever the first act's line cleared (C742, C755)
    assert not governance.audit_trail_lost(root)
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert rc == cli.EXIT_FAILED and governance.TRAIL_LOST_HEAD not in failed, failed
    assert f"suppressed, kept by purge-record.json (the erasure-request purge at {lost[1]})" in failed, failed
    assert governance.ACCEPT_PATH_KEPT_RECORD in failed and "content purge-record.json fingerprints" in failed
    assert "the audit trail records" not in failed and governance.ACCEPT_PATH_KEPT not in failed, failed
    assert "agentsync's audit trail fingerprints" not in failed, failed
    assert "purge --accept-lost <at>` (`--dry-run` first)" in failed and "--folder-lost" not in failed, failed
    # the act's words follow what it decided: the loss line is written once, and said once (C744)
    second = ["purge", "--accept-lost", lost[1], "--folder-lost", "--config", cfg]
    assert cli.main([*second, "--dry-run"]) == cli.EXIT_OK
    preview = capsys.readouterr().out
    assert cli.FOLDER_LOST_ALREADY in preview and cli.FOLDER_LOST_WOULD not in preview, preview
    assert cli.main(second) == cli.EXIT_OK
    act = capsys.readouterr().out
    assert f"(audited): {cli.FOLDER_LOST_ALREADY}; " in act and cli.FOLDER_LOST_DONE not in act, act
    assert governance.ACCEPT_PATH_KEPT_RECORD in act and "fingerprints in purge-record.json" in act, act
    trail = governance.read_audit(root)
    assert [r["action"] for r in trail].count("audit-trail-lost") == 1, trail
    assert governance._purges_rewritten(root).startswith("; the audit trail was lost before ")
    rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")], out
    assert cli.main(["purge", "--accept-lost", lost[0], "--folder-lost", "--config", cfg]) == cli.EXIT_FAILED


def test_a_plain_accept_after_the_loss_credits_what_holds_its_line_c707(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling 79: the plain act over a record only purge-record.json keeps says so and writes no second loss
    line; over a record the trail holds, whatever the record beside it, it keeps the audit trail's words."""
    cfg, root, _page = _erased(initialised, capsys)
    at = _second_lost_purge(root)
    list_file = governance._suppress_file(root)
    list_file.rename(list_file.with_suffix(".kept"))
    in_trail = next(str(r["at"]) for r in governance.lost_suppressions(root) if r["at"] != at)
    assert cli.main(["purge", "--accept-lost", in_trail, "--dry-run", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert governance.ACCEPT_PATH_KEPT in said and "fingerprints in agentsync's audit trail" in said, said
    assert "old audit trail" not in said, said
    governance.governance_dir(root).rename(root / "governance.kept")
    assert cli.main(["purge", "--accept-lost", at, "--folder-lost", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(["purge", "--accept-lost", in_trail, "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert governance.ACCEPT_PATH_KEPT_RECORD in said and "old audit trail" not in said, said
    assert "fingerprints in purge-record.json" in said, said
    assert _trail_lost_lines(root) == 1


def test_a_later_plain_accept_lost_after_the_first_folder_lost_goes_c742(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 33 C742 (ruling 79): after the first --folder-lost, the other lost purge's FAIL credited the
    audit trail, which holds none of it; the plain --accept-lost its fix names still goes, and the FAIL
    clears."""
    cfg, root, _page = _erased(initialised, capsys)
    _second_lost_purge(root)
    governance.governance_dir(root).rename(root / "governance.kept")
    lost = sorted(r["at"] for r in governance.lost_suppressions(root))
    assert cli.main(["purge", "--accept-lost", lost[0], "--folder-lost", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert rc == cli.EXIT_FAILED and "kept by purge-record.json" in failed, failed
    assert "the audit trail records" not in failed and "--folder-lost" not in failed, failed
    assert cli.main(["purge", "--accept-lost", lost[1], "--config", cfg]) == cli.EXIT_OK
    assert "fingerprints in purge-record.json" not in capsys.readouterr().err
    rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")], out


def test_a_lost_list_credits_each_record_by_where_its_own_line_is_c742_c755(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling 79, the mixed case: one lost record's line is in the trail and another's only in
    purge-record.json: each is credited as what keeps it, and both stores are named for the path and the
    fingerprints."""
    cfg, root, _page = _erased(initialised, capsys)
    at = _second_lost_purge(root)
    list_file = governance._suppress_file(root)
    list_file.rename(list_file.with_suffix(".kept"))
    audit = governance.audit_path(root)
    kept = [ln for ln in audit.read_text(encoding="utf-8").splitlines() if at not in ln]
    audit.write_text(
        "".join(f"{ln}\n" for ln in kept) + '{"action": "audit-trail-lost", "at": "x"}\n', encoding="utf-8"
    )
    assert not governance.audit_trail_lost(root)
    held, only = governance.split_by_trail(root, governance.lost_suppressions(root))
    assert len(held) == 1 and [r["at"] for r in only] == [at], (held, only)
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert (
        rc == cli.EXIT_FAILED
        and "the audit trail records suppressed (the erasure-request purge at " in failed
    )
    assert f"suppressed, kept by purge-record.json (the dlp-remediation purge at {at})" in failed, failed
    assert governance.ACCEPT_PATH_KEPT_EITHER in failed and "--folder-lost" not in failed, failed
    assert f"content {governance.ACCEPT_STORE_EITHER} fingerprints" in failed, failed


def test_an_unread_trail_holds_every_lost_record_for_the_credit_c742(tmp_path: Path) -> None:
    """Ruling 79 on ruling 77: an unread trail says nothing of a loss, so it keeps the audit trail's
    credit."""
    root = tmp_path
    rec = {"action": "purge-summary", "at": "2026-10-01T00:00:00Z"}
    governance.append_audit(root, rec)
    audit = governance.audit_path(root)
    audit.write_bytes(b"\xff\n")
    assert governance.split_by_trail(root, [rec]) == ([rec], [])
    audit.write_text('{"action": "note"}\n', encoding="utf-8")
    assert governance.split_by_trail(root, [rec, rec]) == ([], [rec, rec])
    audit.write_text(json.dumps(rec, sort_keys=True) + "\n", encoding="utf-8")
    assert governance.split_by_trail(root, [rec, rec]) == ([rec], [rec])


@pytest.mark.parametrize("words", ["folder gone", "after the first"])
def test_a_lost_queued_purge_credits_purge_record_after_the_first_folder_lost_c755(
    initialised: Config, capsys: pytest.CaptureFixture[str], words: str
) -> None:
    """C755's queue variant: the queue's FAIL went back to `the audit trail records` once an
    ``audit-trail-lost`` line was written, though only purge-record.json keeps the queued purge."""
    cfg, root, _page = _erased(initialised, capsys)
    selector = governance.PurgeSelector.parse("docs=mirror/source/other/*", source_id=None)
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.DLP_REMEDIATION)
    governance.record_purges(root)
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.kept")
    if words == "after the first":
        (lost,) = governance.lost_suppressions(root)
        assert (
            cli.main(["purge", "--accept-lost", lost["at"], "--folder-lost", "--config", cfg]) == cli.EXIT_OK
        )
        capsys.readouterr()
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    assert rc == cli.EXIT_FAILED and "the audit trail records" not in failed, failed
    if words == "folder gone":
        assert "purge-record.json keeps 1 purge as queued and not done" in failed, failed
    else:
        path = governance._queue_file(root)
        assert (
            f"{path} no longer holds 1 purge that purge-record.json keeps as queued and not done (" in failed
        )
        assert governance.TRAIL_LOST_HEAD not in failed, failed


@pytest.mark.parametrize("held", [True, False])
def test_a_governance_folder_gone_with_a_purge_queued_names_the_folder_c601_c618(
    initialised: Config, capsys: pytest.CaptureFixture[str], held: bool
) -> None:
    """B13 round 32 C601, C618 (ruling 63): governance/ moved aside with a DLP purge queued: the queue's FAIL
    credited the audit trail no longer on disk and sent the person to put back purge-queue.json alone, and
    under a hold status's NEXT named that one-file fix before the folder's. The queue's FAIL stays (dropping
    it let the sync run over the queued purge with no hold), names the folder, credits purge-record.json,
    keeps the redo and leads with the whole-folder put-back; under a hold the NEXT names governance.hold."""
    cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    if not held:
        assert cli.main(["hold", "all", "--release", "--owner", "Ada", "--config", cfg]) == cli.EXIT_OK
        capsys.readouterr()
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.kept")
    rc, out = _status(cfg, capsys)
    (queue,) = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    lead = f" — {gov}/ {governance.GOVERNANCE_GONE_HEAD}: "
    assert rc == cli.EXIT_FAILED and lead in queue, queue
    assert "purge-record.json keeps 1 purge as queued and not done (the dlp-remediation purge at " in queue
    assert "the audit trail records" not in queue and "purge-queue.json back" not in queue, queue
    whole = f"(fix: the person puts agentsync's governance folder ({doctor._shell_path(gov)}) back whole"
    assert whole in queue and "runs each purge by hand before the next sync" in queue, queue
    assert "for the dlp-remediation purge at " in queue, queue
    holds = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert bool(holds) is held, out
    if held:
        assert out[0].startswith("NEXT: the governance.hold check failed"), out[:3]
    else:
        assert out[0].startswith("NEXT: the governance.purge_queue check failed"), out[:3]
        assert _ok_line(out, "governance.hold") == governance.HOLD_LIST_GONE, out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()


@pytest.mark.parametrize("how", ["folder gone", "queue file gone"])
@pytest.mark.parametrize("held", [True, False])
def test_a_lost_queue_under_a_hold_names_the_records_owners_release_before_the_hand_purge_c701(
    initialised: Config, capsys: pytest.CaptureFixture[str], held: bool, how: str
) -> None:
    """B13 round 33 C701 (ruling 86): the no-copy branch offered a hand purge a hold in force refuses,
    whatever the person did next: setting the hold again keeps it refused, and no line said a release must
    come first. In both forms it names the records owner's release first, as their decision; a re-set still
    refuses and a release lets it run; with no hold the clause is absent."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    release = ["hold", "all", "--release", "--owner", "Ada", "--config", cfg]
    if not held:
        assert cli.main(release) == cli.EXIT_OK
    capsys.readouterr()
    if how == "folder gone":
        governance.governance_dir(root).rename(root / "governance.kept")
    else:
        queue = governance._queue_file(root)
        queue.rename(queue.with_suffix(".kept"))
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    assert rc == cli.EXIT_FAILED
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    stop = capsys.readouterr().err
    clause = "once the records owner decides to release the hold on all ("
    for words in (failed, stop):
        assert "runs each purge by hand before the next sync" in words, words
        if held:
            assert clause in words and "--release --owner <name>`;" in words, words
            assert "setting it again keeps every purge it covers refused" in words, words
            assert words.index(clause) < words.index("runs each purge by hand"), words
        else:
            assert "records owner decides" not in words and "setting it again" not in words, words
    named = ["purge", f"docs={page}", "--reason", "dlp-remediation", "--dry-run", "--config", cfg]
    if held:
        assert cli.main(named) == cli.EXIT_FAILED
        again = ["hold", "all", "--reason", "matter 8", "--owner", "Ada", "--config", cfg]
        assert cli.main(again) == cli.EXIT_OK
        assert cli.main(named) == cli.EXIT_FAILED
        assert cli.main(release) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(named) == cli.EXIT_OK
    capsys.readouterr()


@pytest.mark.parametrize(
    ("table", "raises"),
    # a remote prefix that does not parse is a ConfigError since B13 round 37 C1261
    [('hold = "yes"', AgentSyncError), ('remote_url_prefixes = ["https://host:abc/x"]', ConfigError)],
)
def test_a_refused_governance_table_never_lifts_a_lost_queues_stop_c701(
    initialised: Config, capsys: pytest.CaptureFixture[str], table: str, raises: type[Exception]
) -> None:
    """C701's new read of sources.toml, inside the guard's own try: a [governance] it refuses, by any error,
    asks for words alone, so the sync's guard still finds the lost queue."""
    cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    queue = governance._queue_file(root)
    queue.rename(queue.with_suffix(".kept"))
    path = Path(cfg)
    path.write_text(path.read_text(encoding="utf-8") + f"\n[governance]\n{table}\n", encoding="utf-8")
    with pytest.raises(raises):
        governance.load_governance(path)
    assert governance.governance_or_none(path) is None
    found = doctor.state_not_a_file(initialised, manifest=False, damaged=True, lost=True)
    assert found is not None and found[0] == governance._queue_file(root), found


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_hold_record_that_cannot_be_read_keeps_the_hold_lists_release_clause_c701(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C701's review: one try over both reads dropped the release when only the hold record was shut, though
    the hold list named the hold that refuses the hand purge."""
    _cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    queue = governance._queue_file(root)
    queue.rename(queue.with_suffix(".kept"))
    record = governance.hold_record_file(root)
    record.write_text('{"holds": ["all"]}\n', encoding="utf-8")
    record.chmod(0o000)
    try:
        lost = governance.queue_lost(root)
    finally:
        record.chmod(0o600)
    assert lost is not None and "once the records owner decides to release the hold on all (" in lost.fix, (
        lost.fix
    )


def test_a_lost_queue_counts_a_hold_in_sources_toml_and_a_source_hold_by_its_source_c701(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C701: sources.toml's hold refuses the hand purge too, and its release is its own line; a hold on
    another source does not block a purge of this one, and a hold on this source does."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    queue = governance._queue_file(root)
    queue.rename(queue.with_suffix(".kept"))
    gov = governance.GovernanceConfig(hold=True, hold_reason="matter 9", hold_owner="Ada")
    lost = governance.queue_lost(root, gov)
    assert (
        lost is not None
        and "release the hold set in sources.toml's [governance] (hold = false in" in lost.fix
    )
    lost = governance.queue_lost(root)
    assert lost is not None and "records owner decides" not in lost.fix, lost.fix
    other = ["hold", "other-source", "--reason", "matter 9", "--owner", "Ada", "--config", cfg]
    assert cli.main(other) == cli.EXIT_OK
    lost = governance.queue_lost(root)
    assert lost is not None and "records owner decides" not in lost.fix, lost.fix
    mine = ["hold", "source", "--reason", "matter 9", "--owner", "Ada", "--config", cfg]
    assert cli.main(mine) == cli.EXIT_OK
    lost = governance.queue_lost(root)
    assert lost is not None and "to release the hold on source 'source' (" in lost.fix, lost.fix
    assert "other-source" not in lost.fix, lost.fix
    capsys.readouterr()


def test_a_lost_queue_says_when_a_hold_still_in_force_refuses_its_hand_purge_c967(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 35 C967 (ruling 104; data integrity): step 1 read a lost hold beside a lost queue as the only
    hold refusing the hand purge, though sources.toml's hold or a hold the hold list still names refused it
    too, and its words said setting the lost hold again keeps every purge refused: a kept hold read as lost.
    GovernanceLostError.kept_hold is status's own judgment: True only while a hold of origin ``config`` or
    ``state`` refuses the purge."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    queue = governance._queue_file(root)
    queue.rename(queue.with_suffix(".kept"))
    lost = governance.queue_lost(root)
    assert lost is not None and lost.kept_hold is False  # no hold at all
    gov = governance.GovernanceConfig(hold=True, hold_reason="matter 9", hold_owner="Ada")
    lost = governance.queue_lost(root, gov)
    assert lost is not None and lost.kept_hold is True  # sources.toml's hold
    other = ["hold", "other-source", "--reason", "matter 9", "--owner", "Ada", "--config", cfg]
    assert cli.main(other) == cli.EXIT_OK
    lost = governance.queue_lost(root)
    assert lost is not None and lost.kept_hold is False  # a hold on another source refuses nothing here
    mine = ["hold", "source", "--reason", "matter 9", "--owner", "Ada", "--config", cfg]
    assert cli.main(mine) == cli.EXIT_OK
    lost = governance.queue_lost(root)
    assert lost is not None and lost.kept_hold is True  # a hold the hold list still names
    holds = governance._holds_file(root)
    holds.rename(holds.with_suffix(".kept"))  # the hold list lost: its holds are lost holds now
    lost = governance.queue_lost(root)
    assert lost is not None and "once the records owner decides to release " in lost.fix, lost.fix
    assert lost.kept_hold is False  # only a lost hold refuses it
    lost = governance.queue_lost(root, gov)
    assert lost is not None and lost.kept_hold is True  # a lost hold and sources.toml's, still in force
    capsys.readouterr()


def test_a_lost_sourceless_purge_names_a_hold_on_another_source_only_as_one_its_dry_run_may_meet_c874(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 34 C874 with C840's governance half (ruling 92): a lost sourceless docs= purge of a page in
    source, with only beta held, asked for the records owner's release of beta's hold, though the purge runs
    with it held: a legal hold released for nothing. The hold on beta is named, but only as one a --dry-run
    may meet, never as a release the purge needs; the page's purge runs with beta held, and a purge that
    finds nothing is still refused by it, so the hold is never dropped from the words."""
    beta = tmp_path / "beta"
    beta.mkdir()
    (beta / "beta-note.txt").write_text("beta note\n", encoding="utf-8")
    cfg = str(initialised.config_path)
    assert cli.main(["add-source", str(beta), "--config", cfg]) == cli.EXIT_OK
    assert "beta" in [s.id for s in load_config(Path(cfg)).sources]
    _synced(load_config(Path(cfg)))
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    hold = ["hold", "beta", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    dlp = governance.PurgeSelector.parse(f"docs={page}", source_id=None)
    assert governance.enqueue_purge(root, dlp, governance.PurgeReason.DLP_REMEDIATION)
    queue = governance._queue_file(root)
    queue.rename(queue.with_suffix(".kept"))
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    assert rc == cli.EXIT_FAILED
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    stop = capsys.readouterr().err
    maybe = (
        "after a --dry-run of each purge, which the hold on source 'beta' refuses only if it reaches that "
        "source or finds nothing, and then only the records owner's decision lets it run, runs each purge "
        "by hand"
    )
    for words in (failed, stop):
        assert maybe in words, words
        assert "once the records owner decides to release " not in words, words
        assert "release the hold on source 'beta'" not in words, words
    assert cli.main(
        ["purge", "docs=mirror/zzz/*", "--reason", "dlp-remediation", "--dry-run", "--config", cfg]
    ) == (cli.EXIT_FAILED)
    named = ["purge", f"docs={page}", "--reason", "dlp-remediation", "--config", cfg]
    assert cli.main([*named, "--dry-run"]) == cli.EXIT_OK
    assert cli.main(named) == cli.EXIT_OK
    capsys.readouterr()
    assert governance.lost_queued(root) == []
    assert [h.scope for h in governance.state_holds(root)] == ["beta"]


def test_a_lost_sourceless_purge_still_needs_the_release_of_a_hold_on_all_c874(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C874's split: for a sourceless record the hold on all and sources.toml's refuse it whatever it resolves
    to, so they stay known; a source's hold is conditional; a sourced record's own source's hold is known."""
    holds = (
        governance.Hold("all", "matter 8", "Ada", "", "list"),
        governance.Hold("beta", "matter 8", "Ada", "", "list"),
        governance.Hold("all", "hold = true", "sources.toml", "", "config"),
    )
    monkeypatch.setattr(governance, "state_holds", lambda _root: holds[:2])
    monkeypatch.setattr(governance, "lost_holds", lambda _root, _listed: ())
    gov = governance.GovernanceConfig(hold=True)
    known, maybe = governance._lost_queue_holds(Path("/x"), [{"source_id": None}], gov)
    assert known == [holds[2], holds[0]] and maybe == [holds[1]]
    known, maybe = governance._lost_queue_holds(Path("/x"), [{"source_id": "beta"}], None)
    assert known == [holds[0], holds[1]] and maybe == []
    known, maybe = governance._lost_queue_holds(Path("/x"), [{"source_id": "alpha"}], None)
    assert known == [holds[0]] and maybe == []


def test_a_lost_purge_two_holds_refuse_says_setting_any_of_them_again_c841(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 34 C841: with the hold on all and the hold on source both refusing a lost purge, the clause
    said `setting it again` of two holds. It says `setting any of them again`, as one re-set hold refuses it;
    one hold keeps the singular (the C701 test)."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    for scope in ("all", "source"):
        argv = ["hold", scope, "--reason", "matter 9", "--owner", "Ada", "--config", cfg]
        assert cli.main(argv) == cli.EXIT_OK
    queue = governance._queue_file(root)
    queue.rename(queue.with_suffix(".kept"))
    capsys.readouterr()
    lost = governance.queue_lost(root)
    assert lost is not None
    assert "decides to release the hold on all and the hold on source 'source' (" in lost.fix, lost.fix
    assert "; setting any of them again keeps every purge it covers refused), " in lost.fix, lost.fix
    assert "setting it again" not in lost.fix, lost.fix


def test_queue_lost_in_one_build_answers_each_hold_state_apart_c842(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 34 C842: queue_lost's per-build cache keyed on the state folder alone, so inside one
    read-only build a call with sources.toml's hold got the gov-less call's words (no release clause), and
    the reverse order gave the gov-less call the clause. Each hold state has its own entry."""
    _cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    queue = governance._queue_file(root)
    queue.rename(queue.with_suffix(".kept"))
    gov = governance.GovernanceConfig(hold=True, hold_reason="matter 9", hold_owner="Ada")
    clause = "the hold set in sources.toml's [governance]"
    for first, second in ((None, gov), (gov, None)):
        with governance.read_only_build():
            one = governance.queue_lost(root, first)
            two = governance.queue_lost(root, second)
            again = governance.queue_lost(root, first)
        assert one is not None and two is not None and again is one
        assert (clause in one.fix) is (first is gov), one.fix
        assert (clause in two.fix) is (second is gov), two.fix


def test_statuss_next_leads_with_a_damaged_governance_file_the_sync_stops_on(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 29 C177: with holds.json of the wrong shape, the sync stopped on it while status's NEXT led
    with another step. Status reads it as the sync's guard does: its NEXT names governance.hold."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    holds = governance._holds_file(root)
    holds.parent.mkdir(exist_ok=True)
    holds.write_text('{"holds": "all"}\n', encoding="utf-8")
    root.chmod(0o755)  # a state_dir FAIL the sync reads past, whose NEXT led
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert "is not the hold list agentsync can read" in capsys.readouterr().err
    _rc, out = _status(cfg, capsys)
    assert out[0].startswith("NEXT: ") and "governance.hold" in out[0] and "state_dir" not in out[0], out[:3]


def test_purge_queue_runs_an_entry_a_purge_of_the_run_already_did_once_and_exits_ok(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """R95: an operator purge then an erasure request for one file.  One purge runs, the second entry is a
    note on its report, the queue ends empty and the run exits 0.  (R95 queued a label escalation first;
    since G30 one of a live file is kept, so an operator purge, never judged, stands in.)"""
    cfg = _synced(initialised)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    for reason in (governance.PurgeReason.OPERATOR, governance.PurgeReason.ERASURE_REQUEST):
        assert governance.enqueue_purge(initialised.state_paths.root, selector, reason)
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.count(": VERIFIED") == 1
    assert "  note: also did the queued erasure-request purge of the same item: taken off the queue" in out
    assert out.splitlines()[-1] == "1 queued purge run; 0 still queued"
    assert governance.pending_purges(initialised.state_paths.root) == []


def test_purge_queue_preview_counts_a_covered_entry_as_the_run_does(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Q61 (B13 round 4): the preview previewed an entry an earlier purge of the run covers as a purge of its
    own (2 previewed) while the run ran it once (1 run), against R52's "the same count the real run prints".
    The preview now folds it into the covering report as the run does, and writes nothing."""
    cfg = _synced(initialised)
    root = initialised.state_paths.root
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    for reason in (governance.PurgeReason.OPERATOR, governance.PurgeReason.ERASURE_REQUEST):
        assert governance.enqueue_purge(root, selector, reason)
    queue = governance.pending_purges(root)
    head = git(initialised.docs_repo, "rev-parse", "HEAD").strip()
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "1 queued purge previewed (dry run, nothing written); 2 queued"
    (line,) = [x for x in out.splitlines() if x.startswith("purge ")]
    assert line.startswith("purge stable-id (operator): dry run · ")
    note = "would also do the queued erasure-request purge of the same item: the run takes it off the queue"
    assert f"  note: {note}" in out
    assert governance.pending_purges(root) == queue
    assert git(initialised.docs_repo, "rev-parse", "HEAD").strip() == head
    assert not any(a["action"] == "purge-covered" for a in governance.read_audit(root))
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    assert capsys.readouterr().out.splitlines()[-1] == "1 queued purge run; 0 still queued"


def test_purge_queue_preview_does_not_keep_a_covered_upstream_deletion(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """F80 (B13 round 5): an upstream deletion of a live file queued behind a label escalation of the same
    file read, in the preview, both "would also do ... the run takes it off the queue" and "not run ... stays
    queued", because the kept check ran before the covered skip on a manifest the preview left as it was.  The
    run takes it off; the preview now says only that.  Since B13 round 6 G30 a label escalation of a live file
    is kept queued itself, so an operator purge (never judged) is the entry ahead of it here."""
    cfg = _synced(initialised)
    root = initialised.state_paths.root
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    for reason in (governance.PurgeReason.OPERATOR, governance.PurgeReason.UPSTREAM_DELETED):
        assert governance.enqueue_purge(root, selector, reason)
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    note = "would also do the queued upstream-deleted purge of the same item: the run takes it off the queue"
    assert f"  note: {note}" in out
    assert "not run" not in out
    assert "stays queued" not in out
    assert out.splitlines()[-1] == "1 queued purge previewed (dry run, nothing written); 2 queued"
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    assert capsys.readouterr().out.splitlines()[-1] == "1 queued purge run; 0 still queued"
    assert governance.pending_purges(root) == []


def test_purge_queue_preview_does_not_count_a_kept_upstream_deletion_as_previewed(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 R52: the preview counts an entry the run would keep queued (an upstream deletion of a live file) as
    the run does: not previewed, still queued."""
    cfg = _synced(initialised)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(
        initialised.state_paths.root, selector, governance.PurgeReason.UPSTREAM_DELETED
    )
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "  note: stays queued: " in out
    assert out.splitlines()[-1] == "0 queued purges previewed (dry run, nothing written); 1 queued"


def test_setup_feedback_reads_the_purge_preview_last_line_as_the_cli_prints_it() -> None:
    """B13 R58: the reviewer's guide quotes the preview's and the run's last lines as cli._cmd_purge prints
    them, and says the preview's queued count is the whole queue (a preview leaves it as it is)."""
    page = " ".join((Path(__file__).parents[1] / "docs/deploy/setup-feedback.md").read_text("utf-8").split())
    assert "the last line counts what stays queued" not in page
    assert "`N queued purges previewed (dry run, nothing written); M queued`" in page
    assert "M is every queued entry" in page
    assert "`N queued purges run; M still queued`" in page


def test_purge_queue_dry_run_previews_a_held_source_and_writes_nothing(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Field N1: `purge --queue --dry-run` with a held source previews nothing, exits 0, keeps the queue."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    page = "mirror/source/projects/sample.txt.md"
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(initialised.state_paths.root, selector, governance.PurgeReason.OPERATOR)
    assert cli.main(["hold", "source", "--reason", "matter 7", "--owner", "legal", "--config", cfg]) == 0
    head = git(repo, "rev-parse", "HEAD").strip()
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "0 queued purges previewed (dry run, nothing written); 1 queued"
    assert "  note: stays queued: purge suspended by legal/records hold: " in out and sid not in out
    assert git(repo, "rev-parse", "HEAD").strip() == head and (repo / page).is_file()
    assert [q.selector for q in governance.pending_purges(initialised.state_paths.root)] == [selector]


def _archive_on(config: Config) -> str:
    path = config.config_path
    path.write_text(path.read_text(encoding="utf-8") + "\n[governance]\narchive = true\n", encoding="utf-8")
    return str(path)


def test_archive_keeps_a_deleted_page_and_snapshots_each_checkpoint(
    initialised: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """[governance] archive: a deleted page stays searchable in archive/, each sync that advances the
    checkpoint leaves a permanent snapshot tag on its new commit, compaction is off, and a manual purge still
    erases the archive copy from all history."""
    cfg = _archive_on(initialised)
    repo = initialised.docs_repo
    page, kept = "mirror/source/projects/sample.txt.md", "archive/source/projects/sample.txt.md"
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    live_body = (repo / page).read_text(encoding="utf-8").split("\n---\n", 1)[1]
    capsys.readouterr()
    _topic(initialised, "topics/a.md", "mirror/source/projects/sample.csv.md")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    found = re.search(r"snapshot (snapshot/\d{4}-\d{2}-\d{2}T\d{6}Z): ", capsys.readouterr().out)
    assert found is not None
    first = found.group(1)
    assert git(repo, "cat-file", "-t", first).strip() == "tag"
    before = git(repo, "rev-parse", f"{first}^{{commit}}").strip()
    assert before == git(repo, "rev-parse", "HEAD").strip()  # the new commit: it holds the session's page
    git(repo, "cat-file", "-e", f"{first}:topics/a.md")

    (local_source_dir / "projects" / "sample.txt").unlink()
    for _ in range(2):  # a local file must be absent from two complete passes
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    text = (repo / kept).read_text(encoding="utf-8")
    assert "\nstatus: archived\n" in text and "\ndeleted_at: " in text and "\nlast_commit: " in text
    assert text.endswith(live_body) and policy.UNTRUSTED_BANNER in text
    assert f"kept, searchable, at {kept}" in (repo / page).read_text(encoding="utf-8")
    assert git(repo, "ls-files", "--", kept).strip() == kept  # committed with the tombstone
    assert governance.pending_purges(initialised.state_paths.root) == []  # archive queues no purge
    assert not [f for f in lints.lint_mirror_frontmatter(repo) if f.blocking]
    state_md = (repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert "- archive on: history is kept" in state_md
    capsys.readouterr()
    cli.main(["curate", "--config", cfg])
    assert f"REMOVED\t{page}\t{kept}\n" in capsys.readouterr().out
    assert cli.main(["compact-history", "--keep-days", "0", "--config", cfg]) == cli.EXIT_FAILED
    assert "archive on: history is kept" in capsys.readouterr().err

    monkeypatch.setattr("agentsync.cycle._Cycle.now", lambda self: datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC))
    _topic(initialised, "topics/b.md", "mirror/source/projects/sample.csv.md")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert "snapshot snapshot/2030-01-02T030405Z: " in capsys.readouterr().out
    assert git(repo, "rev-parse", f"{first}^{{commit}}").strip() == before  # never moved

    blob = git(repo, "rev-parse", f"HEAD:{kept}").strip()
    sid = _stable_id(initialised, "projects/sample.txt")
    purge = ["purge", f"id={sid}", "--source", "source", "--reason", "erasure-request"]
    rc = cli.main([*purge, "--config", cfg])
    assert rc == cli.EXIT_OK, capsys.readouterr().out
    assert not (repo / kept).exists() and not (repo / page).exists()
    gone = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", blob], capture_output=True, check=False)
    assert gone.returncode != 0  # the archive copy is erased from every commit
    assert "sample.txt.md" not in git(repo, "log", "--all", "--name-only", "--format=")
    for tag in (first, "snapshot/2030-01-02T030405Z"):  # the rewrite remapped the snapshot tags
        assert git(repo, "cat-file", "-t", tag).strip() == "tag"
        git(repo, "rev-parse", "--verify", f"{tag}^{{commit}}")


def test_hold_suspends_purge_and_compaction_and_shows_in_status(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _synced(initialised)
    assert cli.main(["hold", "all", "--reason", "litigation 42", "--config", cfg]) == cli.EXIT_USAGE  # owner
    assert cli.main(["hold", "all", "--reason", "litigation 42", "--owner", "legal", "--config", cfg]) == 0
    capsys.readouterr()
    sid = _stable_id(initialised, "projects/sample.txt")
    assert cli.main(["purge", f"id={sid}", "--config", cfg]) == cli.EXIT_FAILED
    assert "suspended by legal/records hold" in capsys.readouterr().err
    assert cli.main(["compact-history", "--keep-days", "1", "--config", cfg]) == cli.EXIT_FAILED
    assert "hold" in capsys.readouterr().err
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    assert "HOLD: hold all (state): litigation 42" in capsys.readouterr().out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    state_md = (initialised.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert "HOLD `all`: litigation 42" in state_md  # C15 req 40: shown until released
    assert cli.main(["hold", "--list", "--config", cfg]) == cli.EXIT_OK
    assert "1 active hold" in capsys.readouterr().out
    assert cli.main(["hold", "all", "--release", "--owner", "legal", "--config", cfg]) == cli.EXIT_OK
    assert cli.main(["compact-history", "--dry-run", "--config", cfg]) == cli.EXIT_OK


def test_offboard_is_a_dry_run_unless_confirmed(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: list[list[str]] = []

    def fake_run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))  # `security dump-keychain` lists nothing: the real Keychain is untouched
        return subprocess.CompletedProcess(list(argv), 0, "", "")

    monkeypatch.setattr(governance, "_run", fake_run)
    monkeypatch.setattr(launchd, "uninstall", lambda label: False)
    cfg = _synced(initialised)
    capsys.readouterr()
    assert cli.main(["offboard", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "state-dir\texists" in out and "dry run: nothing removed" in out
    assert initialised.state_paths.root.is_dir()
    assert all("delete-generic-password" not in c for c in calls)
    rc = cli.main(["offboard", "--confirm", str(initialised.docs_repo), "--config", cfg])
    assert rc == cli.EXIT_OK
    assert not initialised.state_paths.root.exists() and initialised.docs_repo.is_dir()  # docs kept


def test_status_names_the_inbox_folder_this_config_keeps_beside_the_config_and_docs_repo(
    initialised: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 42 C2317: the setup prompt read ~/agent-context's config, inbox and docs whatever the
    installer used. Status prints the three paths this config uses, so AGENTSYNC_CONFIG and a docs_repo set
    elsewhere are named as the sync uses them, the inbox being the folder ensure_inbox keeps beside the docs
    repo."""
    alt = tmp_path / "alt"
    alt.mkdir()
    cfg = alt / "sources.toml"
    cfg.write_text(f"[agentsync]\ndocs_repo = {toml_string(str(alt / 'docs'))}\n", encoding="utf-8")
    monkeypatch.setenv(paths.CONFIG_ENV, str(cfg))
    assert cli.main(["init"]) == cli.EXIT_OK
    config = load_config(cfg)
    added = [s for s in config.sources if s.kind is SourceKind.INBOX]
    assert len(added) == 1 and added[0].path == canonical_source_root(alt / "inbox")
    capsys.readouterr()
    cli.main(["status"])
    lines = capsys.readouterr().out.splitlines()
    at = lines.index(f"config: {cfg}")
    assert lines[at : at + 3] == [f"config: {cfg}", f"docs repo: {alt / 'docs'}", f"inbox: {alt / 'inbox'}"]
    assert not lines[at + 3].startswith(INBOX_STATE_LINE), lines[at + 3]  # a live inbox: no state line


@pytest.mark.parametrize(
    "case", ["linked-home", "paused", "retired", "other-kind", "file", "dangling", "none"]
)
def test_status_says_the_inbox_state_on_a_line_of_its_own_c2410(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """B13 round 43 C2410 (ruling 162): status's ``inbox:`` line named the folder whatever sat on it, so a
    paused or retired inbox source, another kind's source, a file on the name or no source at all read as a
    working drop folder. ``inbox:`` stays the bare path byte for byte, and only when no live inbox source sits
    there ``inbox state: <words>`` follows with config.inbox_state's words: the one answer, by folder identity
    against the stored form and the disk, the setup report and step 2 print too. Under a home reached
    through a link the stored path differs from the typed one and the inbox is still live."""
    real = tmp_path / "real"
    real.mkdir()
    home = real
    if case == "linked-home":
        home = tmp_path / "home-link"
        home.symlink_to(real)
    cfg = home / "sources.toml"
    cfg.write_text(f"[agentsync]\ndocs_repo = {toml_string(str(home / 'docs'))}\n", encoding="utf-8")
    monkeypatch.setenv(paths.CONFIG_ENV, str(cfg))
    assert cli.main(["init"]) == cli.EXIT_OK
    folder = home / "inbox"
    text = cfg.read_text(encoding="utf-8")
    want: str | None = None
    if case in ("paused", "retired"):
        extra = '\nretired_reason = "moved"' if case == "retired" else ""
        text = text.replace('kind = "inbox"', f'kind = "inbox"\nstate = "{case}"{extra}')
        want = f"{case} {folder}"
    elif case == "other-kind":
        text = text.replace('id = "inbox"\nkind = "inbox"', 'id = "contoso-drop"\nkind = "local"')
        want = f"not added ({folder} is source 'contoso-drop' (local, live), not an inbox source)"
    elif case in ("file", "dangling"):
        (real / "inbox").rmdir()
        if case == "file":
            folder.write_text("x", encoding="utf-8")
        else:
            folder.symlink_to(tmp_path / "missing")
        want = f"not added ({folder} is not a folder)"  # whatever sources.toml lists
    elif case == "none":
        text = text[: text.index("\n[[source]]")] + "\n"
        want = f"not added (no source on {folder})"
    cfg.write_text(text, encoding="utf-8")
    config = load_config(cfg)
    assert inbox_state(config) == (folder, want or f"{INBOX_LIVE}{folder}")
    capsys.readouterr()
    cli.main(["status"])
    lines = capsys.readouterr().out.splitlines()
    at = lines.index(f"inbox: {folder}")
    if want is None:
        assert not any(line.startswith(INBOX_STATE_LINE) for line in lines), lines
    else:
        assert lines[at + 1] == f"{INBOX_STATE_LINE}{want}", lines[at : at + 2]
        assert not lines[at + 1].startswith("inbox: not added")  # install.sh's INBOX_NOT_ADDED grep


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a mode-000 folder")
def test_a_kept_inbox_this_account_cannot_list_is_not_read_to_every_reader_c3690(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3690 (ruling 237): the kept inbox folder itself at mode 000 stats as a folder, so
    inbox_state said nothing, live_inbox named it as the drop folder and the status line read ``inbox on``,
    while no sync could list it. config.kept_inbox_read's bounded read lists it once, so every reader says
    `not read (Permission denied)`: status's inbox state line, the status line's `inbox ?`, the setup
    report's inbox line, no drop folder in the guide, and step 2's `inbox: not read:` line; a readable
    folder still reads live."""
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "sources.toml"
    cfg.write_text(f"[agentsync]\ndocs_repo = {toml_string(str(home / 'docs'))}\n", encoding="utf-8")
    monkeypatch.setenv(paths.CONFIG_ENV, str(cfg))
    assert cli.main(["init"]) == cli.EXIT_OK
    folder = home / "inbox"
    config = load_config(cfg)
    assert inbox_state(config) == (folder, f"{INBOX_LIVE}{folder}")
    assert live_inbox(config) == folder and " · inbox on · " in loop.status_line(config)
    folder.chmod(0)
    try:
        config = load_config(cfg)
        state = inbox_state(config)
        live = live_inbox(config)
        line = loop.status_line(config)
        clause = loop._inbox_clause(config)
        report_line = setup_report._inbox_line(config)
        capsys.readouterr()
        cli.main(["status"])
        out = capsys.readouterr().out
        rc = cli.main(["init"])
        err = capsys.readouterr().err
    finally:
        folder.chmod(0o700)
    assert state == (folder, "not read (Permission denied)"), state
    assert live is None, live
    assert " · inbox ? · " in line, line
    assert clause == "", clause
    assert report_line == "- inbox: not read (Permission denied)", report_line
    lines = out.splitlines()
    at = lines.index(f"inbox: {folder}")
    assert lines[at + 1] == f"{INBOX_STATE_LINE}not read (Permission denied)", lines[at : at + 2]
    assert rc == cli.EXIT_OK
    assert f"{cli.INBOX_NOT_READ}{folder}: Permission denied (inbox state says what to do)" in err, err
    assert "drop files you save by hand here" not in err


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-000 folder")
def test_status_keeps_its_lines_over_an_inbox_link_it_cannot_search_c2644(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 44 C2644 with C2636 (ruling 180): an inbox name that links into a folder this account cannot
    search made inbox_state's is_dir raise PermissionError, and status replaced its config, docs repo, inbox
    and lock lines with one ``cannot read the state`` line. inbox_state now reads such an entry as ``not read
    (<why>)``, no path in the words and never ``is not a folder`` (os.path.isdir's false answer for a link to
    a real folder), so status keeps every line and says the state is unread."""
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "sources.toml"
    cfg.write_text(f"[agentsync]\ndocs_repo = {toml_string(str(home / 'docs'))}\n", encoding="utf-8")
    monkeypatch.setenv(paths.CONFIG_ENV, str(cfg))
    assert cli.main(["init"]) == cli.EXIT_OK
    folder = home / "inbox"
    folder.rmdir()
    locked = tmp_path / "locked"
    (locked / "target").mkdir(parents=True)
    folder.symlink_to(locked / "target")
    locked.chmod(0)
    try:
        config = load_config(cfg)
        assert inbox_state(config) == (folder, "not read (Permission denied)")
        capsys.readouterr()
        cli.main(["status"])
        lines = capsys.readouterr().out.splitlines()
    finally:
        locked.chmod(0o700)
    assert not any("cannot read the state" in line for line in lines), lines
    at = lines.index(f"config: {cfg}")
    assert lines[at : at + 4] == [
        f"config: {cfg}",
        f"docs repo: {home / 'docs'}",
        f"inbox: {folder}",
        f"{INBOX_STATE_LINE}not read (Permission denied)",
    ], lines[at : at + 4]
    assert lines[at + 4].startswith("lock: "), lines[at + 4]


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-0600 folder")
@pytest.mark.parametrize("source", [True, False])
def test_inbox_state_says_not_read_when_the_inbox_parent_cannot_be_searched_c2936(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: bool
) -> None:
    """B13 round 45 C2936 (ruling 194): inbox_state read the entry with os.path.lexists, which turns a
    denied lookup into False, so with the docs repo's parent at mode 0600 it fell through to source matching
    and said ``live <folder>`` (same_folder matches lexically) or ``not added (no source on <folder>)``. It
    reads the entry with os.lstat and os.stat and says ``not read (Permission denied)`` either way."""
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "sources.toml"
    cfg.write_text(f"[agentsync]\ndocs_repo = {toml_string(str(home / 'docs'))}\n", encoding="utf-8")
    monkeypatch.setenv(paths.CONFIG_ENV, str(cfg))
    assert cli.main(["init"]) == cli.EXIT_OK
    config = load_config(cfg)
    folder = home / "inbox"
    assert inbox_state(config)[1] == f"live {folder}", inbox_state(config)
    if not source:
        config = dataclasses.replace(config, sources=())
        assert inbox_state(config)[1] == f"not added (no source on {folder})"
    home.chmod(0o600)
    try:
        got = inbox_state(config)
        listed = live_inbox(config)
    finally:
        home.chmod(0o700)
    assert got == (folder, "not read (Permission denied)"), got
    assert listed is None, listed  # an entry that cannot be read is never the guides' drop folder


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-000 folder")
def test_an_inbox_link_into_a_locked_folder_gets_the_persons_parent_fix_c2808(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 45 C2808 (ruling 194): with the kept inbox a link into a mode-000 folder, doctor's listable
    [FAIL] told the agent ``chmod u+rx <the link's target>``, which the folder above refuses; the volume row
    printed raw ``[Errno ...]`` text with a mount check; status logged ``loop: cannot read inbox`` on every
    run; and step 2 said ``inbox: not added`` over a configured live inbox. The fix is _parent_fix's (the
    person's, naming the locked folder), the volume row is ``not checked`` with no errno, status logs no
    warning, and step 2 says ``inbox: not read: <typed>: Permission denied (inbox state says what to do)``."""
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "sources.toml"
    cfg.write_text(f"[agentsync]\ndocs_repo = {toml_string(str(home / 'docs'))}\n", encoding="utf-8")
    monkeypatch.setenv(paths.CONFIG_ENV, str(cfg))
    assert cli.main(["init"]) == cli.EXIT_OK
    cli.main(["sync"])  # writes the skill, so status's NEXT is the [FAIL]'s
    folder = home / "inbox"
    folder.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    locked = tmp_path / "contoso-locked"
    (locked / "drop").mkdir(parents=True)
    folder.symlink_to(locked / "drop")
    locked.chmod(0)
    try:
        config = load_config(cfg)
        box = next(s for s in config.sources if s.kind is SourceKind.INBOX)
        rows = {r.name: r for r in doctor._check_local_source(config, box, Path(sys.executable))}
        capsys.readouterr()
        cli._ensure_inbox(config)
        step2 = capsys.readouterr().err
        cli.main(["status"])
        out, err = capsys.readouterr()
    finally:
        locked.chmod(0o700)
    listable = rows[f"source.{box.id}.listable"]
    assert listable.fix is not None and listable.fix.startswith(
        f"the person gives this account search access to {doctor._prose_path(locked)}, a folder above "
    ), listable.fix
    assert "chmod u+rwx" in listable.fix and doctor.is_persons_fix(listable.fix)
    volume = rows[f"source.{box.id}.volume"]
    assert volume.detail.startswith("volume UUID not checked: ") and volume.detail.endswith(
        "cannot be read (permission denied); the listable line above says what to do"
    ), volume.detail
    assert volume.fix is None and "[Errno" not in volume.detail
    assert step2 == f"{cli.INBOX_NOT_READ}{folder}: Permission denied (inbox state says what to do)\n", step2
    assert "cannot read inbox" not in err and "[Errno" not in out + err, err
    assert "not a step for the agent" in out.splitlines()[0], out.splitlines()[0]


@pytest.mark.parametrize("given", ["env", "flag"])
def test_a_config_under_another_accounts_home_is_a_usage_error_c2822(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], given: str
) -> None:
    """B13 round 45 C2822 (ruling 193): AGENTSYNC_CONFIG or --config naming ``~name/...`` for an account
    that does not exist raised expanduser's RuntimeError, so status printed a traceback and "This is a bug"
    and exited 1; for one that does exist it read that account's home, which install.sh refuses. paths.expand
    refuses every ``~name`` form with a typed error the CLI maps to exit 2, in install.sh's words, naming the
    flag when the flag gave it; ``~/x`` still reads the home."""
    value = "~contosonosuchuserzz/x/sources.toml"
    if given == "env":
        monkeypatch.setenv(paths.CONFIG_ENV, f" {value}\t")
        argv = ["status"]
        want = (
            "error: AGENTSYNC_CONFIG names another account's home; export it as an absolute path and run the "
            "command again\n"
        )
    else:
        monkeypatch.delenv(paths.CONFIG_ENV, raising=False)
        argv = ["status", "--config", value]
        want = (
            "error: --config names another account's home; give it as an absolute path and run the command "
            "again\n"
        )
    capsys.readouterr()
    assert cli.main(argv) == cli.EXIT_USAGE
    out, err = capsys.readouterr()
    assert err == want, err
    assert "Traceback" not in out + err and "This is a bug" not in out + err
    with pytest.raises(AccountHomeError):
        paths.expand("~root/sources.toml")  # an account that exists is refused too, as install.sh refuses it
    monkeypatch.setenv(paths.CONFIG_ENV, "~/x/sources.toml")
    assert paths.default_config_path() == Path.home() / "x" / "sources.toml"
    assert paths.expand("~") == Path.home()


@pytest.mark.parametrize("where", ["source", "docs_repo", "pandoc_path"])
def test_a_value_in_the_file_under_another_accounts_home_is_a_config_error_c3039(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    """B13 round 46 C3039 (ruling 198): a ``~name`` value read from sources.toml (a source path, docs_repo,
    pandoc_path) reached the AccountHomeError arm, exit 2 with "run the command again" and no file or key
    named, which running again cannot fix. It is a configuration error like any other bad value in the file:
    exit 78, the file, table and key named; the --config and AGENTSYNC_CONFIG form stays exit 2 (C2822)."""
    value = "~contosonosuchuserzz/x"
    home = tmp_path / "home"
    (home / "src").mkdir(parents=True)
    docs = toml_string(value if where == "docs_repo" else str(home / "docs"))
    src = toml_string(value if where == "source" else str(home / "src"))
    text = (
        f'[agentsync]\ndocs_repo = {docs}\n\n[[source]]\nid = "contoso-docs"\nkind = "local"\npath = {src}\n'
    )
    if where == "pandoc_path":
        text += f"\n[convert]\npandoc_path = {toml_string(value)}\n"
    cfg = home / "sources.toml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv(paths.CONFIG_ENV, str(cfg))
    table, key = {
        "source": ("[[source]] #1 (id='contoso-docs')", "'path'"),
        "docs_repo": ("[agentsync]", "'docs_repo'"),
        "pandoc_path": ("[convert]", "'pandoc_path'"),
    }[where]
    capsys.readouterr()
    for argv in (["status"], ["sync"]):
        assert cli.main(argv) == cli.EXIT_CONFIG, argv
        out, err = capsys.readouterr()
        want = f"configuration error: {cfg}: {table}: {key} {value} names another account's home; give it as "
        assert want in err, err
        assert "run the command again" not in out + err and "Traceback" not in out + err, err


_LOOPS = ("self-link", "absolute-self-link", "two-link-loop", "relative-two-link-loop")


@pytest.mark.parametrize("sentinel", [None, "README.txt"])
@pytest.mark.parametrize("through_link", [False, True])
@pytest.mark.parametrize("entry", ["file", "dangling-link", "link-to-file", *_LOOPS])
def test_the_inbox_sources_fix_over_a_non_folder_is_the_persons_move_aside_c2809(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, through_link: bool, sentinel: str | None
) -> None:
    """B13 round 45 C2809 (ruling 194): over a file, a dangling link or a link to a file at the kept inbox,
    doctor showed the link's target and fixed it with a [[source]] path edit, while step 2 said move it
    aside. The source on that folder is shown as typed, and its listable (and a dangling link's volume) fix
    is ``restore <inbox> as a folder: keeping a copy, move the file or link at that name aside, then run
    step 2 again``, the person's by PERSONS_FIX_RE. B13 round 46 C3094 with C3009 (ruling 204): a looping link
    (one link to itself, two to each other) read as "Too many levels of symbolic links" with a look-in-Finder
    fix and a dangling link's volume row said "is missing": doctor keys on inbox_state's answer, so each says
    ``is not a folder`` with the same fix on both rows, and no row says missing, Finder or a mount check.
    B13 round 47 C3300 (ruling 210): under a home reached through a link (``/tmp`` is ``/private/tmp``),
    canonical_source_root stopped a loop at a fixed depth, so the stored path and the typed one reached
    different links of it and every reader fell back to "Too many levels of symbolic links" and the sync's
    ``source root is a symlink``; it stops at the first repeated link, as posixpath.realpath does.
    B13 round 47 C3313 with C3253 and C3256 (ruling 210): a file or a link to a file got a volume UUID, and a
    configured sentinel was probed under the link's target (``is missing``, ``Not a directory``): every
    entry's volume row says ``is not a folder`` and its sentinel row ``not checked``, from the typed path."""
    home = tmp_path / "home"
    home.mkdir()
    if through_link:
        (tmp_path / "home-link").symlink_to(home)
        home = tmp_path / "home-link"
    cfg = home / "sources.toml"
    cfg.write_text(f"[agentsync]\ndocs_repo = {toml_string(str(home / 'docs'))}\n", encoding="utf-8")
    monkeypatch.setenv(paths.CONFIG_ENV, str(cfg))
    assert cli.main(["init"]) == cli.EXIT_OK
    folder = home / "inbox"
    folder.rename(tmp_path / "inbox-moved")  # moved aside, never removed
    if entry == "file":
        folder.write_text("contoso note\n", encoding="utf-8")
    elif entry == "dangling-link":
        folder.symlink_to(home / "contoso-missing")
    elif entry == "link-to-file":
        (home / "contoso-note.txt").write_text("x\n", encoding="utf-8")
        folder.symlink_to(home / "contoso-note.txt")
    elif entry == "self-link":
        folder.symlink_to("inbox")
    elif entry == "absolute-self-link":
        folder.symlink_to(folder)
    elif entry == "two-link-loop":
        (home / "contoso-loop").symlink_to(folder)
        folder.symlink_to(home / "contoso-loop")
    else:
        (home / "contoso-loop").symlink_to("inbox")
        folder.symlink_to("contoso-loop")
    config = load_config(cfg)
    assert inbox_state(config)[1] == f"not added ({folder} is not a folder)"
    box = next(s for s in config.sources if s.kind is SourceKind.INBOX)
    box = dataclasses.replace(box, sentinel=sentinel)
    rows = doctor._check_local_source(config, box, Path(sys.executable))
    want = (
        f"restore {doctor._prose_path(folder)} as a folder: keeping a copy, move the file or link at that "
        "name aside, then run step 2 again"
    )
    listable = next(r for r in rows if r.name.endswith(".listable"))
    assert listable.detail == f"{doctor.list_spelling(folder)} is not a folder", listable.detail
    assert listable.fix == want and doctor.is_persons_fix(want), listable.fix
    for row in rows:
        assert "contoso-missing" not in row.detail + (row.fix or ""), row
        assert "contoso-note.txt" not in row.detail + (row.fix or ""), row
        for words in (
            "is missing",
            "opens in Finder",
            "volume is mounted",
            "Too many levels",
            "Not a directory",
        ):
            assert words not in row.detail + (row.fix or ""), row
        assert not re.match(r"volume UUID [0-9A-F]{8}-", row.detail), row  # never a UUID probed (C3256)
    volume = next(r for r in rows if r.name.endswith(".volume"))  # every entry (C3256)
    # B13 round 48 C3515 (ruling 226): an [ok] pointer at the listable line, never a second [FAIL] with the
    # same fix
    assert volume.detail == (
        f"volume UUID not checked: {doctor.list_spelling(folder)} is not a folder; the listable line above "
        "says what to do"
    ), volume.detail
    assert volume.ok and volume.fix is None, volume
    assert sum(not r.ok for r in rows) == 1, rows
    if sentinel is not None:  # spelled from the typed path, never the link's target (C3253)
        row = next(r for r in rows if r.name.endswith(".sentinel"))
        assert row.ok and row.detail == (
            f"{doctor.list_spelling(folder / sentinel)} not checked: {doctor.list_spelling(folder)} is not a "
            "folder; the listable line above says what to do"
        ), row
    if entry in _LOOPS:  # the walk's alarm and the loop's note read the same check (C3300)
        report = run_cycle(config, mode=None)
        [src] = [r for r in report.sources if r.source_id == box.id]
        alarm = f"source root is not a folder: {cycle_mod._display_path(folder)} is a file"
        assert src.alarms and src.alarms[0].startswith(alarm), src.alarms
        step = loop.next_step(config)
        head = f"the inbox ({box.id}) is not a folder: "
        assert any(n.startswith(head) and "step 2" in n for n in step.notes), step.notes


def test_status_shows_the_policy_and_a_broken_policy_fails(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K08a: status prints the effective policy; ``policy show`` is a hidden alias of status; a broken
    policy is a FAIL there (rc 1) and still a configuration error for sync."""
    # the two outputs are compared whole, and the disk lines print free space to 0.1 GiB: other work on the
    # machine moves the real figure between the two calls
    monkeypatch.setattr(doctor, "_disk_free", lambda _anchor: 8 << 30)
    cfg = str(initialised.config_path)
    guid = "2096f6a2-d2f7-48be-b329-b73aaa526e5d"
    with initialised.config_path.open("a", encoding="utf-8") as fh:
        fh.write(f'\n[policy]\nexclude_label_ids = ["{guid.upper()}"]\n')
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert f"  exclude_label_ids: {guid}" in out and "  labels_active: true" in out
    assert cli.main(["policy", "show", "--config", cfg]) == cli.EXIT_OK
    cap = capsys.readouterr()

    # the free-space figure moves between the two calls when other work writes to the disk
    def free(text: str) -> str:
        return re.sub(r"\d+\.\d GiB", "N GiB", text)

    assert free(cap.out) == free(out) and "renamed: run ~/.local/bin/agentsync status" in cap.err
    (initialised.config_path.parent / "policy.toml").write_text("[policy]\nnope = 1\n", encoding="utf-8")
    assert cli.main(["policy", "show", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert "[FAIL] policy " in out and "policy: invalid (see the [FAIL] policy line)" in out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_CONFIG  # a broken policy never means "allow"


def test_remote_on_the_docs_repo_is_refused(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """C15 req 36: no remote unless [governance] names a tenant-owned one."""
    cfg = str(initialised.config_path)
    git(initialised.docs_repo, "remote", "add", "origin", "https://github.com/someone/docs.git")
    monkeypatch.setattr(launchd, "install", lambda spec: pytest.fail("installed despite a remote"))
    assert cli.main(["install-agent", "--config", cfg]) == cli.EXIT_FAILED
    assert "allow_remote = false" in capsys.readouterr().err
    assert cli.main(["init", "--config", cfg]) == cli.EXIT_FAILED
    folder = initialised.sources[0].path
    assert folder is not None
    assert cli.main(["add-source", str(folder), "--config", cfg]) == cli.EXIT_FAILED  # the same refusal


def _docs_repo_line(out: str) -> str:
    (line,) = [ln for ln in out.splitlines() if ln.startswith("docs repo ")]
    return line


def test_the_docs_repo_line_names_the_remotes_git_has(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 17 U14, U17: init's line said "(exists, no remote; ...)" one line above the refusal of that
    repo's remote, and also over a remote [governance] allows. The clause is read from git: the remote's
    name, no URL, and whether [governance] refuses or allows it; a repo with none keeps "no remote"."""
    cfg = str(initialised.config_path)
    repo = initialised.docs_repo
    assert cli.main(["init", "--config", cfg]) == cli.EXIT_OK
    assert "(exists, no remote; scaffold up to date)" in _docs_repo_line(capsys.readouterr().out)
    git(repo, "remote", "add", "origin", "https://git.contoso.example/docs.git")
    assert cli.main(["init", "--config", cfg]) == cli.EXIT_FAILED
    cap = capsys.readouterr()
    line = _docs_repo_line(cap.out)
    assert "(exists, remote origin, refused by [governance]; scaffold up to date)" in line, line
    assert "no remote" not in line and "contoso.example" not in line, line
    assert "allow_remote = false" in cap.err
    git(repo, "remote", "add", "backup", "https://git.contoso.example/backup.git")
    assert cli.main(["init", "--config", cfg]) == cli.EXIT_FAILED
    assert "(exists, remotes backup, origin, refused by [governance];" in _docs_repo_line(
        capsys.readouterr().out
    )
    git(repo, "remote", "remove", "backup")
    text = initialised.config_path.read_text(encoding="utf-8")
    initialised.config_path.write_text(
        text
        + '\n[governance]\nallow_remote = true\nremote_url_prefixes = ["https://git.contoso.example/"]\n',
        encoding="utf-8",
    )
    assert cli.main(["init", "--config", cfg]) == cli.EXIT_OK
    cap = capsys.readouterr()
    assert "(exists, remote origin, allowed by [governance]; " in _docs_repo_line(cap.out), cap.out
    assert "governance:" not in cap.err
    # B13 round 18 V58: one remote allowed, one refused: the line names each, never both as refused
    git(repo, "remote", "set-url", "origin", "https://git.contoso.example/team/docs.git")
    git(repo, "remote", "add", "backup", "https://backup.contoso.example/docs.git")
    text = initialised.config_path.read_text(encoding="utf-8")
    initialised.config_path.write_text(
        text.replace('["https://git.contoso.example/"]', '["https://git.contoso.example/team/"]'), "utf-8"
    )
    assert cli.main(["init", "--config", cfg]) == cli.EXIT_FAILED
    cap = capsys.readouterr()
    line = _docs_repo_line(cap.out)
    assert "(exists, remotes backup, origin: backup refused by [governance], origin allowed; " in line, line
    assert "contoso.example" not in line, line
    assert "remote backup " in cap.err and "remote origin " not in cap.err, cap.err


def test_doctor_reports_network_broker_governance_and_policy(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    probes: list[str] = []

    def fake_probe(url: str, settings: net.ProxySettings, **_k: Any) -> net.Reachability:
        probes.append(url)
        return net.Reachability(net.POLICY_TLS, "certificate verify failed", "direct")

    monkeypatch.setattr(net, "probe_reachability", fake_probe)
    cfg = str(initialised.config_path)
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    assert probes == [], "no live Graph source: no probe"
    assert cli.main(["doctor", "--network", "--config", cfg]) == cli.EXIT_USAGE, "--network is deleted"
    capsys.readouterr()
    text = initialised.config_path.read_text(encoding="utf-8")
    initialised.config_path.write_text(
        text
        + '\n[graph]\nclient_id = "00000000-0000-0000-0000-000000000001"\n'
        + '\n[[source]]\nid = "mail"\nkind = "graph_mail"\nfolder = "inbox"\n',
        encoding="utf-8",
    )
    rc = cli.main(["status", "--config", cfg])
    out = capsys.readouterr().out
    assert "network.proxy" in out and "governance.remote" in out and "] policy" in out
    assert "failed: network-policy: TLS" in out and rc == cli.EXIT_FAILED  # TLS is failed, never skipped
    assert probes == [initialised.graph.base_url], "a live Graph source: the probe runs by itself"
    git(initialised.docs_repo, "remote", "add", "origin", "https://github.com/someone/docs.git")
    cli.main(["status", "--config", cfg])
    assert "[FAIL] governance.remote" in capsys.readouterr().out


def test_status_surfaces_the_launchers_tcc_tokens(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    log_dir = initialised.log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "com.agentsync.poll.err.log").write_text(
        "2026-09-29T10:00:00Z agentsync-launcher[1]: CANARY_OK path=/x\n"
        "2026-09-29T10:00:10Z agentsync-launcher[1]: TCC_PENDING reason=canary path=/y\n",
        encoding="utf-8",
    )
    assert cli.main(["status", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    assert (
        "launcher: poll: 2026-09-29T10:00:10Z agentsync-launcher[1]: TCC_PENDING" in capsys.readouterr().out
    )


# ---- status: the single read-only check (KISS K08a) --------------------------------------------------------


def _status(cfg: str, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[str]]:
    rc = cli.main(["status", "--config", cfg])
    return rc, capsys.readouterr().out.splitlines()


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
@pytest.mark.parametrize("mode", [0o000, 0o600])
def test_a_governance_folder_this_account_cannot_search_is_one_fail_naming_the_folder_c832(
    initialised: Config, capsys: pytest.CaptureFixture[str], mode: int
) -> None:
    """B13 round 34 C832: with an empty governance/ at 0000 (or 0600), status FAILed governance.hold on
    holds.json and governance.purge_queue on purge-queue.json, the sync's line named suppressed.json, and the
    "cannot read the state" line named purge-queue.json: three files for one folder's refusal, none of them
    there. One FAIL names the folder with its chmod 700; the queue's line is an [info] pointing at it; the
    sync and the pointer name the folder; no line names a file under it."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    gov = governance.governance_dir(root)
    gov.mkdir(exist_ok=True)
    assert not list(gov.iterdir())
    gov.chmod(mode)
    try:
        rc, out = _status(cfg, capsys)
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        err = capsys.readouterr().err
    finally:
        gov.chmod(0o700)
    fix = f"chmod 700 {doctor._shell_path(os.path.realpath(gov))}"
    fails = [" ".join(ln.split()) for ln in out if ln.startswith("[FAIL] governance.")]
    assert rc == cli.EXIT_FAILED and fails == [
        " ".join(f"[FAIL] governance.hold — {gov} cannot be opened: Permission denied (fix: {fix})".split())
    ], out
    (queue,) = [ln for ln in out if " governance.purge_queue " in ln]
    assert queue.endswith(
        f"not checked: {gov} cannot be opened: Permission denied; the governance.hold line says why"
    )
    (unread,) = [ln for ln in out if ln.startswith(cli.STATUS_PARTLY_UNREAD)]
    assert unread == (
        f"{cli.STATUS_PARTLY_UNREAD}agentsync's governance folder cannot be opened: Permission denied; "
        "the governance.hold [FAIL] line says why"
    ), unread
    assert f"error: state: {gov} cannot be opened: Permission denied (fix: {fix})" in err.splitlines(), err
    for name in ("holds.json", "purge-queue.json", "suppressed.json", "audit.jsonl"):
        assert name not in "\n".join(out) + err, name


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of any mode")
def test_two_governance_files_this_account_cannot_open_keep_two_fails_naming_them_c832(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C832's limit: holds.json and purge-queue.json at 0000 in a folder at 0700 are two files, two chmod 600
    fixes: they stay two FAILs, each naming its file."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    governance._write_queue(root, [])
    holds = governance._holds_file(root)
    holds.write_text('{"holds": []}\n', encoding="utf-8")
    files = (holds, governance._queue_file(root))
    for f in files:
        f.chmod(0o000)
    try:
        rc, out = _status(cfg, capsys)
    finally:
        for f in files:
            f.chmod(0o600)
    fails = [" ".join(ln.split()) for ln in out if ln.startswith("[FAIL] governance.")]
    assert rc == cli.EXIT_FAILED and len(fails) == 2, fails
    for check, path, line in zip(("hold", "purge_queue"), files, fails, strict=True):
        said = f"[FAIL] governance.{check} — {path} cannot be opened: Permission denied (fix: chmod 600 "
        assert line.startswith(" ".join(said.split()) + " "), fails


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of any mode")
def test_a_purge_record_refused_beside_a_refused_governance_folder_keeps_its_own_line_c832(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C832's limit: purge-record.json at 0000 beside governance/ at 0000 keeps its own governance.suppressed
    FAIL and its own chmod 600: it lies outside the folder."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    record = governance.purge_record_file(root)
    record.write_text('{"purges": []}\n', encoding="utf-8")
    gov = governance.governance_dir(root)
    gov.mkdir(exist_ok=True)
    record.chmod(0o000)
    gov.chmod(0o000)
    try:
        _rc, out = _status(cfg, capsys)
    finally:
        gov.chmod(0o700)
        record.chmod(0o600)
    (sup,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert f"{record} cannot be opened: Permission denied" in sup and "(fix: chmod 600 " in sup, sup
    assert [ln for ln in out if ln.startswith("[FAIL] governance.hold ")], out


def test_status_starts_with_next_then_the_loop_line_then_the_checks(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _synced(initialised)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    want = loop.next_step(initialised).lines()
    assert rc == cli.EXIT_OK and want[0].startswith("NEXT: ") and out[: len(want)] == want
    assert out[len(want)].startswith("loop: skill current · inbox on · baseline missing · topics 0 · ")
    assert re.match(r"\[(ok  |info|warn|FAIL)\] ", out[len(want) + 1]), "then the checks"
    assert "  source (local, live): baseline complete" in "\n".join(out) and "  labels_active: false" in out


def test_status_fail_lines_are_doctors_byte_for_byte_and_exit_1(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _synced(initialised)
    capsys.readouterr()
    fake = [
        doctor.CheckResult("python", True, "3.11.9"),
        doctor.CheckResult("fake.check", False, "broken (twice)", doctor.Severity.ERROR, fix="do the thing"),
        doctor.CheckResult("fake.warn", False, "degraded", doctor.Severity.WARN, fix="later"),
    ]
    monkeypatch.setattr(
        doctor, "run_checks", lambda config, *, tcc_canary=True, loop_checks=None, loop_waits=None: list(fake)
    )
    monkeypatch.setattr(cli, "_extra_checks", lambda config, *, offline=False: [])
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED
    assert [ln for ln in out if ln.startswith("[")] == doctor.format_results(fake).splitlines()
    assert out[0] == "NEXT: the fake.check check failed: do what the fix on its [FAIL] line below says"
    monkeypatch.setattr(
        doctor,
        "run_checks",
        lambda config, *, tcc_canary=True, loop_checks=None, loop_waits=None: [fake[0], fake[2]],
    )
    assert _status(cfg, capsys)[0] == cli.EXIT_OK, "a warn alone is not a failure"


def test_status_next_never_copies_a_fail_fix(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fix may name a mirror path, a file or a bare ``agentsync`` (CONTRACTS §16.20): NEXT points at it."""
    cfg = _synced(initialised)
    capsys.readouterr()
    sentinel = "restore /Users/me/Library/CloudStorage/OneDrive-Org/Folder/.agentsync-sentinel"
    fake = [
        doctor.CheckResult("source.x.sentinel", False, "gone", doctor.Severity.ERROR, fix=sentinel),
        doctor.CheckResult("graph.auth", False, "REAUTH", doctor.Severity.ERROR, fix="agentsync login"),
    ]
    monkeypatch.setattr(
        doctor, "run_checks", lambda config, *, tcc_canary=True, loop_checks=None, loop_waits=None: list(fake)
    )
    rc, out = _status(cfg, capsys)
    nexts = [ln for ln in out if ln.startswith(("NEXT:", "WAITING ON YOU:"))]
    # the sign-in the agent runs comes before the person's sentinel (B13 round 14 Q1)
    assert rc == cli.EXIT_FAILED and nexts[0].startswith("NEXT: the graph.auth check failed: ")
    assert not any("/" in ln or re.search(r"(^|[\s`])agentsync ", ln) for ln in nexts), nexts
    assert any(ln.endswith(f"(fix: {sentinel})") for ln in out), "the [FAIL] line still carries the fix"


@pytest.mark.parametrize("blocking", [True, False])
def test_status_under_install_says_a_fail_stops_the_sync_a_held_listing_waits_for(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], blocking: bool
) -> None:
    """B13 round 14 Q10: under install.sh (AGENTSYNC_NO_NEXT_HINT=1) a held listing's [warn] said "the end of
    this run says whether this run's sync cleared it" while a [FAIL] beside it skipped that sync, and the end
    said nothing. With a [FAIL] that stops the sync the note says so; the launcher's TCC_PENDING, which does
    not, keeps the note; the setup report reads its own note for both."""
    cfg = _synced(initialised)
    capsys.readouterr()
    monkeypatch.setenv(cli.NO_NEXT_HINT_ENV, "1")
    warn = doctor.CheckResult(
        "heartbeat.x",
        False,
        "incomplete; deletions held",
        doctor.Severity.WARN,
        note=doctor._LISTING_YOURS_NOTE,
    )
    fail = (
        doctor.CheckResult(
            "source.x.listable", False, "gone", doctor.Severity.ERROR, fix='point [[source]] "x"'
        )
        if blocking
        else doctor.CheckResult(
            "tcc.x", False, "TCC_PENDING: waiting", doctor.Severity.ERROR, fix="click Allow"
        )
    )
    monkeypatch.setattr(doctor, "run_checks", lambda config, **_: [warn, fail])
    monkeypatch.setattr(cli, "_extra_checks", lambda config, *, offline=False: [])
    rc, out = _status(cfg, capsys)
    [line] = [ln for ln in out if ln.startswith("[warn] heartbeat.x")]
    note = doctor._LISTING_SKIPPED_NOTE if blocking else doctor._LISTING_YOURS_NOTE
    assert rc == cli.EXIT_FAILED and line.endswith(f"({note})"), line
    assert ("whether it cleared it" in line) is not blocking
    # B13 round 15 S28: the [FAIL] may be about another folder, so no claim of what releases it, one "held"
    assert line.count("held") == 1 and "until" not in line, line
    # the report's own path, with the [FAIL] beside it (B13 round 15 S43: no faked _status_checks)
    [line] = [ln for ln in cli._report_hooks().doctor(initialised) if ln.startswith("[warn] heartbeat.x")]
    assert line.endswith(f"({doctor.LISTING_YOURS_REPORT_NOTE})"), line


@pytest.mark.parametrize("kind", ["missing", "file"])
@pytest.mark.parametrize("job", [False, True])
def test_a_sync_logs_an_alarm_its_report_prints_only_in_the_background_job(
    initialised: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    job: bool,
) -> None:
    """B13 round 15 S2, S13: a sync over a missing source root printed a timestamped "WARNING
    agentsync.arm_local: <id>: source root missing: ..." above its run line, the same text as that source's
    alarm line, which the prompt does not describe. A run that prints its report drops it from stderr; the
    LaunchAgent's job keeps it, since its stderr is the err.log whose WARNING lines the setup report's
    Recent errors lists and no out.log alarm line matches."""
    cfg = _synced(initialised)
    capsys.readouterr()
    moved = local_source_dir.with_name("moved")
    local_source_dir.rename(moved)
    if kind == "file":  # another of _incomplete's alarms
        local_source_dir.write_text("not a folder\n", encoding="utf-8")
    alarm = "source root missing: " if kind == "missing" else "source root is not a directory: "
    if job:
        monkeypatch.setenv("XPC_SERVICE_NAME", f"{initialised.launchd_label_prefix}.sync")
    cli.main(["sync", "--config", cfg] + (["--mode", "poll"] if job else []))
    out, err = capsys.readouterr()
    assert any(ln.startswith(f"    alarm: {alarm}") for ln in out.splitlines()), out
    warned = [ln for ln in err.splitlines() if " WARNING agentsync.arm_local: " in ln and alarm in ln]
    assert len(warned) == int(job), err
    if job:
        logs = expand(initialised.log_dir)
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"{initialised.launchd_label_prefix}.sync.err.log").write_text(err, encoding="utf-8")
        run = setup_report._Run(initialised.config_path, setup_report.ReportHooks(), 30.0)
        assert any(alarm in ln for ln in setup_report._recent_errors(run)), "Recent errors lists it"


@pytest.mark.parametrize("job", [False, True])
def test_a_folder_a_sync_cannot_list_is_warned_only_in_the_background_job(
    initialised: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    job: bool,
) -> None:
    """B13 round 16 T37: a foreground sync over a folder it cannot list (chmod 000) printed a timestamped
    "WARNING agentsync.arm_local: <id>: 1 folder could not be listed: ..." on stderr beside the alarm line
    naming the same folder with the same reason. The report's alarm carries it, so a run that prints the
    report holds the WARNING back; the LaunchAgent's job keeps it in its err.log."""
    locked = local_source_dir / "Locked"
    locked.mkdir()
    (locked / "inner.txt").write_text("x\n", encoding="utf-8")
    cfg = str(initialised.config_path)
    capsys.readouterr()
    if job:
        monkeypatch.setenv("XPC_SERVICE_NAME", f"{initialised.launchd_label_prefix}.sync")
    locked.chmod(0)
    try:
        cli.main(["sync", "--config", cfg] + (["--mode", "poll"] if job else []))
    finally:
        locked.chmod(0o755)
    out, err = capsys.readouterr()
    assert any("could not be read: 'Locked' (EACCES" in ln for ln in out.splitlines()), out
    warned = [
        ln for ln in err.splitlines() if "WARNING agentsync.arm_local" in ln and "could not be listed" in ln
    ]
    assert len(warned) == int(job), err


@pytest.mark.parametrize(("printed", "job"), [(True, False), (False, False), (True, True)])
def test_a_cycle_warning_the_report_prints_is_held_back_only_when_it_prints_it(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    printed: bool,
    job: bool,
) -> None:
    """B13 round 16 T33, T56: a foreground sync printed raw "<time> WARNING agentsync.cycle: ..." lines for
    the OCR or media helper going down, a held checkpoint and a [policy] re-screen, beside the alarm, the
    "checkpoint held" line and the run line's re-screen count saying the same. Each is held back when the
    report prints its words, and logged when it does not (an OCR helper whose alarm no source got, a
    re-screen still waiting); the LaunchAgent's job keeps them all in its err.log."""
    cfg = str(initialised.config_path)
    marked = {
        cycle_mod._OCR_DOWN: "alarm",
        cycle_mod._MEDIA_DOWN: "alarm",
        "checkpoint held: 2 curation errors": "checkpoint",
        "[policy] changed: 3 label-capable files queued for a re-screen": "rescreen",
    }

    def fake(config: Config, **_: object) -> CycleReport:
        for message, when in marked.items():
            logging.getLogger(cycle_mod.__name__).warning("%s", message, extra={cycle_mod.ECHOED_WHEN: when})
        alarms = (cycle_mod._OCR_DOWN, cycle_mod._MEDIA_DOWN) if printed else ()
        src = SourceReport("x", SourceKind.LOCAL, PassKind.FULL, True, alarms=alarms)
        return CycleReport(
            1,
            CycleMode.POLL,
            (src,),
            (),
            None,
            checkpoint="held" if printed else None,
            # a held checkpoint always has a blocker (cycle.py holds it only then), as many as the logged
            # line says: "0 curation errors" was a line no run prints (B13 round 17 U70)
            checkpoint_blockers=tuple(
                LintFinding("FRONTMATTER", f"topics/contoso-{n}.md", "no title") for n in (1, 2)
            )
            if printed
            else (),
            rescreened=3 * printed,
        )

    monkeypatch.setattr(cli, "run_cycle", fake)
    if job:
        monkeypatch.setenv("XPC_SERVICE_NAME", f"{initialised.launchd_label_prefix}.sync")
    capsys.readouterr()
    cli.main(["sync", "--config", cfg] + (["--mode", "poll"] if job else []))
    out, err = capsys.readouterr()
    warned = [ln for ln in err.splitlines() if " WARNING agentsync.cycle: " in ln]
    if printed:
        assert f"    alarm: {cycle_mod._OCR_DOWN}" in out.splitlines(), out
        assert (
            "checkpoint held: 2 curation errors; fix them" in out
            and "; re-screened 3 for a rule change" in out
        )
    assert len(warned) == (4 if job or not printed else 0), err
    assert all(any(ln.endswith(m) for ln in warned) for m in marked) is (job or not printed), err
    # a re-screen count that is other files' (a secret-rule re-screen) while the [policy] change's files still
    # wait says nothing of them: the [policy] line is logged (review)
    record = logging.LogRecord(cycle_mod.__name__, logging.WARNING, "", 0, "x", None, None)
    setattr(record, cycle_mod.ECHOED_WHEN, "rescreen")
    report = CycleReport(1, CycleMode.POLL, (), (), None, rescreened=2, rescreen_left=40)
    assert not cli._printed(record, report)
    assert cli._printed(record, dataclasses.replace(report, rescreen_left=0))


def test_a_cycle_that_raises_still_logs_the_alarms_it_held(
    initialised: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 15 S2, S13: the held WARNING is dropped only because the report prints its alarm; a cycle
    that raises prints no report, so the record is logged after all."""
    cfg = _synced(initialised)
    capsys.readouterr()
    shutil.rmtree(local_source_dir)

    def boom(config: Config, **kwargs: object) -> CycleReport:
        logging.getLogger("agentsync.arm_local").warning(
            "x: source root missing: gone", extra={arm_local.ECHOED_ALARM: True}
        )
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "run_cycle", boom)
    monkeypatch.setenv("__AGENTSYNC_RAISE", "1")  # C-3: else main's bug report, exit 1
    with pytest.raises(RuntimeError):
        cli.main(["sync", "--config", cfg])
    assert "WARNING agentsync.arm_local: x: source root missing: gone" in capsys.readouterr().err


# no catalog of kinds since B13 round 23 A31: the [FAIL] line below states the one fix
PERSONS_STEP = "its fix on the [FAIL] line below is the person's, not a step for the agent: show it to them"


def test_the_persons_kinds_name_every_state_refusal_no_chmod_fixes(tmp_path: Path) -> None:
    """B13 round 22 Z65, Z83: an ACL on this account's own 0600 manifest got a NEXT whose kinds named only "a
    state file that is damaged or another account's", above a fix for neither. Each state fix round 21 made
    the person's (an ACL or a privacy setting on a file or on the folder, a folder above it that refuses a
    search, a read-only volume) is the person's, as is a manifest that is not a file, and the NEXT's kinds
    name the state folder and each of them (lane B's words)."""
    kind = (
        "a state file that is damaged, missing after earlier syncs, another account's or not a file, a hold "
        "the hold list lost, a purge queue or suppression list that lost a purge the audit trail or "
        "purge-record.json records, a "
        "state folder that is not a folder, or a state file or folder that an ACL, a privacy setting, a "
        "folder above it or a read-only volume refuses"
    )
    assert kind in doctor.PERSONS_KINDS
    root = tmp_path / "state"
    root.mkdir()
    for fix in (
        doctor.MANIFEST_FIX,
        doctor._search_fix(root / "manifest.sqlite", folder=False),
        doctor._search_fix(root),
        doctor._parent_fix(root),
        doctor.read_only_fix(root),
    ):
        assert doctor.is_persons_fix(fix), fix
        step = cli._fail_step(doctor.CheckResult("state_dir", False, "refused", fix=fix))
        assert step == f"the state_dir check failed: {PERSONS_STEP}", step  # no kinds in the NEXT (A31)


def test_a_docs_repo_remote_governance_does_not_allow_is_the_persons_in_status(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 17 U2, U16: a remote added to the docs repo that [governance] does not allow got status's
    "do what the fix on its [FAIL] line below says", and the line ended "run `git -C ... remote remove
    origin`": the agent was sent to delete a remote the person may have set up on purpose. The fix is the
    person's (``doctor.is_persons_fix``), the NEXT names it so, and no line tells anyone to "run" the
    removal."""
    cfg = str(initialised.config_path)
    git(initialised.docs_repo, "remote", "add", "origin", "https://git.contoso.example/team/kb.git")
    assert doctor.is_persons_fix(cli.REMOTE_FIX)
    findings = cli._governance_checks(initialised)
    [remote] = [c for c in findings if c.name == "governance.remote"]
    assert not remote.ok and remote.fix == cli.REMOTE_FIX
    assert cli._fail_step(remote).startswith(f"the governance.remote check failed: {PERSONS_STEP}")
    cli.main(["status", "--config", cfg])
    out = capsys.readouterr().out
    assert "[FAIL] governance.remote" in out and "the person removes it (git -C " in out, out
    assert "run `git" not in out and "do what the fix on its [FAIL] line below says" not in out, out


def test_a_file_at_the_docs_path_is_the_persons_in_status_c3238(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 47 C3238 (ruling 211): with a file where the docs repo belongs, status's NEXT said "the docs
    repo does not exist yet: run add-source" right above the [FAIL] docs_repo.git line that names moving the
    file aside, and add-source wrote a [[source]] table before it failed on the path. The NEXT now names that
    line's fix as the person's, runs nothing and writes nothing; the document names the checks entry."""
    cfg = str(initialised.config_path)
    shutil.rmtree(initialised.docs_repo)
    initialised.docs_repo.write_text("not a folder\n", encoding="utf-8")
    before = initialised.config_path.read_bytes()
    cli.main(["status", "--config", cfg])
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert lines[0] == loop.NEXT_PREFIX + loop.DOCS_NOT_A_FOLDER_STEP, out
    fail = next(i for i, ln in enumerate(lines) if ln.startswith("[FAIL] docs_repo.git"))
    # the person's fix by its first words (B13 round 48 C3545 with C3479, ruling 226)
    assert "exists but is not a directory (fix: the person moves " in lines[fail] and fail > 0, out
    assert ", keeping a copy)" in lines[fail], out
    # no line on this layout names a sync that stops on the same file (C3545, C3529)
    assert not [ln for ln in lines if ln.startswith(("[FAIL]", "[warn]")) and "agentsync sync" in ln], out
    assert "add-source" not in lines[0] and "baseline draft" not in out, out
    assert initialised.config_path.read_bytes() == before
    cli.main(["status", "--json", "--config", cfg])
    doc = json.loads(capsys.readouterr().out)["status"]
    document_form = loop.DOCS_NOT_A_FOLDER_STEP.replace(loop.DOCS_FAIL_BELOW, loop.DOCS_FAIL_DOC)
    assert doc["next"][0]["when"] == document_form, doc


@pytest.mark.parametrize("layout", ["docs a file", "a file above the docs path", "a parent at 0500"])
def test_no_docs_path_line_names_a_sync_that_stops_on_the_same_file_c3545(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    """B13 round 48 C3545 with C3529 (ruling 226): with ``~/agent-context`` at 0755 and a 0644 file where
    the docs repo belongs, docs_repo.permissions FAILed both paths with ``run agentsync sync``, and
    governance.time_machine warned with the same sync, which stops on that file before it changes a mode.
    While the docs path is not a folder or cannot be created, each gives one [ok]/[info] line pointing at
    docs_repo.git, no walk and no fix. B13 round 49 C3616 (ruling 237): the text follows the state, `is not a
    folder` only where something not a folder is at the path, `does not exist and cannot be created` where
    nothing is and it cannot be made (a file above it, a parent this account cannot write), and both lines
    are [info], judged nothing."""
    if layout == "a parent at 0500" and os.geteuid() == 0:
        pytest.skip("root writes a mode-0500 folder")
    ctx = initialised.config_path.parent
    parent: Path | None = None
    if layout == "docs a file":
        config = initialised
        shutil.rmtree(config.docs_repo)
        config.docs_repo.write_text("not a folder\n", encoding="utf-8")
        config.docs_repo.chmod(0o644)
    elif layout == "a file above the docs path":
        above = ctx / "contoso-note"
        above.write_text("not a folder\n", encoding="utf-8")
        config = dataclasses.replace(initialised, docs_repo=above / "docs")
    else:
        parent = ctx / "contoso-shut"
        parent.mkdir()
        parent.chmod(0o500)
        config = dataclasses.replace(initialised, docs_repo=parent / "docs")
    ctx.chmod(0o755)
    cache = expand(config.cache_dir)
    monkeypatch.setattr(
        governance, "time_machine_status", lambda c: [(config.docs_repo / "mirror", False), (cache, False)]
    )
    words = "not checked: the docs repo path is not a folder (see docs_repo.git)"
    if layout != "docs a file":
        words = "not checked: the docs repo path does not exist and cannot be created (see docs_repo.git)"
    try:
        [perm] = [r for r in doctor._check_permissions(config) if r.name == "docs_repo.permissions"]
        [tm] = cli._time_machine_checks(config)
    finally:
        if parent is not None:
            parent.chmod(0o700)
    assert perm.ok is False and perm.severity is doctor.Severity.INFO, perm
    assert perm.detail == words and perm.fix is None, perm
    assert tm.ok is False and tm.severity is doctor.Severity.INFO and tm.detail == words and tm.fix is None, (
        tm
    )
    # the folder again: both checks read their paths as before (the walk, the warn and its sync)
    if layout == "docs a file":
        config.docs_repo.unlink()
        config.docs_repo.mkdir()
        config.docs_repo.chmod(0o755)
        [perm] = [r for r in doctor._check_permissions(config) if r.name == "docs_repo.permissions"]
        assert not perm.ok and "agentsync sync" in (perm.fix or ""), perm
        assert any("agentsync sync" in (r.fix or "") for r in cli._time_machine_checks(config))


def test_a_link_to_a_real_docs_folder_beside_a_refused_remote_keeps_the_governance_next_c3238(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling 211's link row: a docs path that links to a real docs folder is a folder to rule 1, as to
    doctor's docs_repo.git, so rule 1 gives it no docs-path NEXT: the NEXT stays the FAILs' own. The agent's
    docs_repo.symlinks fix comes first (B13 round 14 Q1: the agent's own before the person's), and the
    governance.remote step, the person's, is the one rule 1 gives once that FAIL is gone."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # the skill written: rule 1 reaches the FAILs
    capsys.readouterr()
    real = initialised.docs_repo.parent / "real-docs"
    initialised.docs_repo.rename(real)
    initialised.docs_repo.symlink_to(real)
    git(real, "remote", "add", "origin", "https://git.contoso.example/team/kb.git")
    cli.main(["status", "--config", cfg])
    out = capsys.readouterr().out
    first = out.splitlines()[0]
    assert "[ok  ] docs_repo.git" in out and "[FAIL] governance.remote" in out, out
    assert loop.DOCS_NOT_A_FOLDER_STEP not in out and loop.DOCS_PARENT_STEP not in out, out
    assert "add-source" not in first, first
    assert first == "NEXT: the docs_repo.symlinks check failed: do what the fix on its [FAIL] line below says"
    governance_step = f"the governance.remote check failed: {PERSONS_STEP}"
    assert loop.next_step(initialised, fixes=[governance_step]).step == governance_step


@pytest.mark.parametrize(
    ("name", "where", "table", "detail"),
    [
        (
            "policy",
            "policy.toml",
            '[policy]\nrefuse_unlabelled = "yes"\n',
            "refuse_unlabelled must be true or false",
        ),
        ("governance.config", "sources.toml", "[governance]\nhold = true\n", "hold = true needs hold_reason"),
    ],
)
def test_a_policy_or_governance_value_that_does_not_load_is_the_persons_in_status(
    initialised: Config,
    capsys: pytest.CaptureFixture[str],
    name: str,
    where: str,
    table: str,
    detail: str,
) -> None:
    """B13 round 16 T2, T9: a [policy] value in the compliance-owned policy.toml or a [governance] value in
    sources.toml that does not load failed status with "fix: fix [policy] / policy.toml" or "fix: fix
    [governance]", and status's NEXT sent the agent to do it, while step 2's NEXT for the same config error
    says it is the person's. The fix now starts with the person's words, so status's NEXT names it as
    theirs. (A bad [policy] table in sources.toml never reaches this check: the config does not load.)"""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    target = initialised.config_path.parent / where
    old = target.read_text(encoding="utf-8") if target.exists() else ""
    target.write_text(f"{old}\n{table}", encoding="utf-8")
    capsys.readouterr()
    rc = cli.main(["status", "--config", cfg])
    cap = capsys.readouterr()
    out = cap.out.splitlines()
    fails = [ln for ln in out if ln.startswith(f"[FAIL] {name} ")]
    assert rc == cli.EXIT_FAILED and len(fails) == 1, (out, cap.err)
    assert f"{where}: [" in fails[0] and detail in fails[0], fails
    assert fails[0].endswith(f"(fix: {cli.POLICY_FIX if name == 'policy' else cli.GOVERNANCE_FIX})"), fails
    assert out[0] == f"NEXT: the {name} check failed: {PERSONS_STEP}", out[0]
    assert "do what the fix" not in "\n".join(out)


def test_a_manifest_that_is_no_database_fails_status_and_stops_setup_on_one_line(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 16 T12: with manifest.sqlite overwritten by bytes that are no database, status and doctor
    exited 0 with every check [ok] and "NEXT: cannot read the state: DatabaseError: ...", while init,
    add-source and sync ended on a traceback (exit 1). Doctor's state_dir.manifest check now fails, the
    person's, so status exits 1 and its NEXT names that check; the commands print one line naming the file
    and its fix and exit 65, which install.sh reads as the person's."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    db.write_bytes(os.urandom(4096))
    for name in ("-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    fails = [ln for ln in out if ln.startswith("[FAIL] ")]
    assert rc == cli.EXIT_FAILED and len(fails) == 1, out
    assert fails[0].startswith("[FAIL] state_dir.manifest "), fails
    assert f" — {db} cannot be read: file is not a database (fix: " in fails[0], fails
    assert fails[0].endswith(f"(fix: {doctor.MANIFEST_FIX})") and doctor.is_persons_fix(doctor.MANIFEST_FIX)
    assert out[0] == f"NEXT: the state_dir.manifest check failed: {PERSONS_STEP}", out[0]
    assert cli.main(["doctor", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()
    second = tmp_path / "beta"
    second.mkdir()
    # B13 round 17 U66: exclude-empty, curate and purge, which no _state_readable wraps, printed only "error:
    # DatabaseError: file is not a database" and exited 1, while --help says 65 names the file and the fix
    src_id = initialised.sources[0].id
    for argv in (
        ["init"],
        ["add-source", str(second)],
        ["sync"],
        ["exclude-empty", src_id],
        ["curate"],
        [
            "purge",
            "path=*",
        ],
    ):
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_STATE, (argv, capsys.readouterr())
        err = capsys.readouterr().err
        line = f"state: {db} cannot be read: file is not a database (fix: {doctor.MANIFEST_FIX})"
        assert line in err.splitlines() and "Traceback" not in err, (argv, err)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of any mode")
def test_a_manifest_this_account_cannot_open_fails_state_dir_files_and_the_report_points_at_it(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 19 W64: with manifest.sqlite at mode 0000 status exited 0 with ``[ok] state_dir.files —
    manifest.sqlite are 0600`` and no state_dir.manifest line (it judges only a file that is no database or a
    damaged one), while the setup report sent the person to "Doctor's state_dir.manifest line". The file
    check fails on this account's access, status exits 1 and its NEXT names that check, and the report's
    pointer names lines status printed."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    for name in ("-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    db.chmod(0)
    try:
        capsys.readouterr()
        rc = cli.main(["status", "--config", cfg])
        said = capsys.readouterr()
        out = said.out.splitlines()
        # B13 round 20 X16, X30: no timestamped WARNING above NEXT repeats what the FAIL line says
        assert "WARNING" not in said.err and "cannot read the loop state" not in said.err, said.err
        assert out[0].startswith("NEXT: the state_dir.files check failed"), out[0]
        # B13 round 20 X47: the reason is kept
        reason = "status: cannot read the state: a file cannot be opened: Permission denied; "
        reason += "the state_dir lines say why"
        assert reason in out, out
        fails = [ln for ln in out if ln.startswith("[FAIL] ")]
        assert rc == cli.EXIT_FAILED and len(fails) == 1, out
        assert fails[0].startswith("[FAIL] state_dir.files "), fails
        assert "this account cannot read and write it: manifest.sqlite (0000)" in fails[0], fails
        assert fails[0].endswith(f"(fix: chmod 600 {doctor._shell_path(db)})"), fails
        assert "state_dir.files" in out[0] and out[0].startswith("NEXT: "), out[0]
        assert not any("are 0600" in ln or "is 0600" in ln for ln in out), out
        printed = {m.group(1) for ln in out if (m := re.match(r"\[(?:ok  |FAIL|warn|info)\] (\S+)", ln))}
        capsys.readouterr()
        text, _red = setup_report.build_report(initialised.config_path, hooks=cli._report_hooks())
        err = capsys.readouterr().err
        assert "cannot read the loop state" not in err, err  # X16, X30: not even once
        pointers = re.findall(r"see Doctor's (state_dir(?:\.\w+)?) lines?\b", text)
        assert pointers and "state_dir.manifest" not in pointers, pointers
        assert all(any(name.startswith(p) for name in printed) for p in pointers), (pointers, printed)
    finally:
        db.chmod(0o600)
    rc, out = _status(cfg, capsys)
    assert any(re.match(r"\[ok  \] state_dir\.files +— manifest\.sqlite is 0600", ln) for ln in out), out


def test_a_failed_loop_read_with_no_fail_still_logs_its_warning(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other side of X16, X30: with no [FAIL] line to say why, a loop read that fails is logged as before,
    once: it is the only explanation of a missing NEXT."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK

    def unreadable(*_a: object, **_k: object) -> loop.NextStep:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(loop, "next_step", unreadable)
    capsys.readouterr()
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    err = capsys.readouterr().err
    assert err.count("WARNING agentsync.loop: next step: cannot read the loop state") == 1, err


def _three_incomplete_passes(config: Config, sid: str) -> None:
    """heartbeat.json says source ``sid``'s last 3 passes listed it incompletely: the warn's threshold."""
    hb = expand(config.state_paths.heartbeat)
    data = json.loads(hb.read_text(encoding="utf-8"))
    data[sid]["consecutive_incomplete"] = 3
    hb.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize(
    ("stop", "check"),
    [
        ("the lock a folder", "lock"),
        ("purge-record.json at 0000", "governance.suppressed"),
        ("the lock at 0000", "lock"),  # B13 round 34 C863: its refused open stops every sync too
    ],
)
def test_a_listing_warn_beside_a_stop_on_every_sync_says_no_sync_runs_c729(
    initialised: Config,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    check: str,
) -> None:
    """B13 round 33 C729 (ruling 87): with the lock a folder or the purge record shut, the heartbeat [warn]'s
    fix was a sync the guard refuses, or a pointer that never said no sync runs, while the [ok] form named the
    stop. The note says it in the [ok] line's words, its fix gone, its detail unchanged, also under
    install.sh's hint-off, whose swap reads the other note."""
    _synced(initialised)
    sid = initialised.sources[0].id
    _three_incomplete_passes(initialised, sid)
    root = expand(initialised.state_paths.root)
    record = governance.purge_record_file(root)
    if stop == "the lock a folder":
        lock = expand(initialised.state_paths.lock)
        lock.unlink(missing_ok=True)
        lock.mkdir()
    elif stop == "the lock at 0000":
        lock = expand(initialised.state_paths.lock)
        lock.touch()
        lock.chmod(0o000)
        assert loop._sync_stopped_on(initialised) == "lock"
    else:
        record.write_text('{"purges": []}\n', encoding="utf-8")
        record.chmod(0o000)
    try:
        for hint in (None, "1"):
            if hint:
                monkeypatch.setenv("AGENTSYNC_NO_NEXT_HINT", hint)
            status = cli._build_status(initialised)
            (warn,) = [c for c in status.checks if c.name == f"heartbeat.{sid}"]
            assert warn.detail.startswith(doctor.LISTING_INCOMPLETE) and warn.fix is None, warn
            assert warn.note == (
                f"as of its last walk: no sync lists it again until the {check} [FAIL] line is fixed"
            ), warn
    finally:
        monkeypatch.delenv("AGENTSYNC_NO_NEXT_HINT", raising=False)
        if record.exists():
            record.chmod(0o600)
        if stop == "the lock at 0000":
            expand(initialised.state_paths.lock).chmod(0o600)
    if stop == "the lock at 0000":  # the sync stops on it, as the note says
        lock = expand(initialised.state_paths.lock)
        lock.chmod(0o000)
        try:
            assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_FAILED
        finally:
            lock.chmod(0o600)
        assert loop._sync_stopped_on(initialised) is None
    capsys.readouterr()


@pytest.mark.parametrize("held", [True, False])
def test_the_listing_note_beside_a_lost_hold_and_queue_names_both_lines_c811(
    initialised: Config, capsys: pytest.CaptureFixture[str], held: bool
) -> None:
    """B13 round 34 C811 (ruling 94): with the hold on all and a queued purge, governance/ moved aside,
    status's NEXT led with governance.hold while the heartbeat's note said only `the governance.purge_queue
    [FAIL] line says what to do first`. The note names both lines then; the stop stays the guard's,
    governance.purge_queue, the one whose fix lets a sync run. With the queue lost alone, all is singular."""
    cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    if not held:
        assert cli.main(["hold", "all", "--release", "--owner", "Ada", "--config", cfg]) == cli.EXIT_OK
    sid = initialised.sources[0].id
    _three_incomplete_passes(initialised, sid)
    governance.governance_dir(root).rename(root / "governance.kept")
    capsys.readouterr()
    assert loop._sync_stopped_on(initialised) == "governance.purge_queue"
    status = cli._build_status(initialised)
    (warn,) = [c for c in status.checks if c.name == f"heartbeat.{sid}"]
    assert warn.note is not None and "no sync lists it again until the person fixes it; " in warn.note
    both = "the governance.hold and governance.purge_queue [FAIL] lines say what to do first"
    one = "the governance.purge_queue [FAIL] line says what to do first"
    assert warn.note.endswith(both if held else one), warn.note
    rc, out = _status(cfg, capsys)
    lead = (
        "NEXT: the governance.hold check failed" if held else "NEXT: the governance.purge_queue check failed"
    )
    assert rc == cli.EXIT_FAILED and out[0].startswith(lead), out[:2]


@pytest.mark.parametrize("incomplete", [1, 3])
def test_every_clause_beside_a_lost_hold_and_queue_names_both_lines_c1428(
    initialised: Config, capsys: pytest.CaptureFixture[str], incomplete: int
) -> None:
    """B13 round 38 C1428 (ruling 94 kept): with the hold on all and a queued purge, governance/ moved aside,
    status's NEXT leads with governance.hold while the [ok] heartbeat (below the warn's threshold) and the
    empty-folder waits named only governance.purge_queue: one missing folder, two checks. Every form now
    names both lines through one helper, loop.lost_hold_first, while the stop clause still names
    governance.purge_queue, the check whose fix lets a sync run (the release-and-purge-by-hand path)."""
    cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    sid = initialised.sources[0].id
    hb = expand(initialised.state_paths.heartbeat)
    data = json.loads(hb.read_text(encoding="utf-8"))
    data[sid]["consecutive_incomplete"] = incomplete
    hb.write_text(json.dumps(data), encoding="utf-8")
    governance.governance_dir(root).rename(root / "governance.kept")
    capsys.readouterr()
    assert loop._sync_stopped_on(initialised) == "governance.purge_queue"
    stops = loop._sync_stops(initialised)
    both = "the governance.hold and governance.purge_queue [FAIL] lines say what to do first"
    assert loop.lost_hold_first(initialised, stops) == f"; {both}"
    (beat,) = [c for c in cli._build_status(initialised).checks if c.name == f"heartbeat.{sid}"]
    said = beat.detail if incomplete == 1 else (beat.note or "")
    assert beat.ok is (incomplete == 1) and said.endswith(both), beat
    if incomplete == 1:
        assert "until the governance.purge_queue [FAIL] line is fixed; " + both in said, said
    for wait in (
        loop._named(initialised, [sid], "the folder", stopped=stops),
        loop._named_since(initialised, sid, 2, stopped=stops),
    ):
        assert f"governance.purge_queue [FAIL] line is fixed, a plain `{loop.BIN} sync` prints" in wait
        assert wait.count(both) == 1 and f"until then no sync runs; {both}" in wait, wait
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED and out[0].startswith("NEXT: the governance.hold check failed"), out[:2]


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_listing_warn_beside_a_hold_record_the_sync_runs_over_keeps_its_fix_c729(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C729's other side: over a hold record at 0000 the sync runs, so nothing says no sync runs."""
    _synced(initialised)
    sid = initialised.sources[0].id
    _three_incomplete_passes(initialised, sid)
    root = expand(initialised.state_paths.root)
    record = governance.hold_record_file(root)
    record.write_text('{"holds": []}\n', encoding="utf-8")
    record.chmod(0o000)
    try:
        status = cli._build_status(initialised)
    finally:
        record.chmod(0o600)
    (warn,) = [c for c in status.checks if c.name == f"heartbeat.{sid}"]
    assert warn.detail.startswith(doctor.LISTING_INCOMPLETE) and warn.fix, warn
    assert "no sync lists it again" not in (warn.note or ""), warn
    capsys.readouterr()


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize(
    ("name", "check", "sync_stops"),
    [
        ("purge-record.json", "governance.suppressed", True),
        ("heartbeat.json", "heartbeat", True),
        ("hold-record.json", "governance.hold", False),
    ],
)
def test_a_refused_state_file_prints_the_one_path_under_a_linked_home_c732(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
    check: str,
    sync_stops: bool,
) -> None:
    """B13 round 33 C732: on a HOME reached through a link, as /tmp is on macOS, status printed the resolved
    path where the sync's error printed the HOME form, so one file read as two. pytest's tmp_path is already
    resolved, so only a linked HOME shows it. Both print the path as given; the fix still chmods the file."""
    real = tmp_path / "real-home"
    real.mkdir()
    link = tmp_path / "linked-home"
    link.symlink_to(real)
    monkeypatch.setenv("HOME", str(link))
    path_cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["add-source", str(local_source_dir), "--config", str(path_cfg)]) == cli.EXIT_OK
    config = load_config(path_cfg)
    cfg, root, _page = _erased(config, capsys)
    assert str(root).startswith(str(link)), root
    target = root / name
    assert target.is_file(), target
    target.chmod(0o000)
    try:
        _rc, out = _status(cfg, capsys)
        (failed,) = [ln for ln in out if ln.startswith(f"[FAIL] {check} ") and name in ln]
        assert f" — {target} cannot be opened: " in failed and str(real) not in failed.split("(fix:")[0], (
            failed
        )
        assert "(fix: chmod 600 " in failed, failed
        if sync_stops:
            assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
            err = capsys.readouterr().err
            assert f"{target} cannot be opened: " in err and str(real) not in err.split("(fix:")[0], err
    finally:
        target.chmod(0o600)
    capsys.readouterr()


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize("hint", ["by hand", "install.sh"])
def test_a_listing_warn_over_a_state_file_this_account_cannot_open_points_at_no_waiting_line(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], hint: str
) -> None:
    """B13 round 20 X15: with manifest.sqlite at 0000, status's incomplete-listing warn said "each WAITING ON
    YOU line about <source> says ..." (by hand) or "a [FAIL] line stops this run's sync ...; status names it"
    (install.sh) while status printed no WAITING ON YOU line and named nothing: W11 keyed only a damaged
    file. Keyed on the loop read's own error, the warn gets the shut-state note and no fix; a state_dir.files
    FAIL beside a loop read that succeeded keeps the warn's own words."""
    if hint == "install.sh":
        monkeypatch.setenv(doctor.NO_NEXT_HINT_ENV, "1")
    else:
        monkeypatch.delenv(doctor.NO_NEXT_HINT_ENV, raising=False)
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    beats = initialised.state_paths.heartbeat
    data = json.loads(beats.read_text(encoding="utf-8"))
    sid = _local_id(initialised)
    data[sid]["consecutive_incomplete"] = 3
    beats.write_text(json.dumps(data), encoding="utf-8")
    db = initialised.state_paths.db
    for name in ("-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    db.chmod(0)
    try:
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
    finally:
        db.chmod(0o600)
    assert rc == cli.EXIT_FAILED, out
    assert next(ln for ln in out if ln.startswith("[FAIL] ")).startswith("[FAIL] state_dir.files "), out
    (warn,) = [ln for ln in out if ln.startswith(f"[warn] heartbeat.{sid} ")]
    assert warn.endswith(f"({doctor.LISTING_STATE_SHUT_NOTE})"), warn
    assert "WAITING ON YOU" not in warn and "status names it" not in warn and "(fix: " not in warn, warn
    # a loose mode FAILs state_dir.files too, but the loop reads the file (its own open sets the mode back
    # to 0600 before the checks run, so only the function shows it): the warn keeps its words
    loose = doctor.CheckResult(
        "state_dir.files", False, "readable by others: manifest.sqlite (0644)", fix="chmod"
    )
    listing = doctor.CheckResult(
        f"heartbeat.{sid}", False, f"{doctor.LISTING_INCOMPLETE}3 consecutive passes"
    )
    assert cli._listings_unread([loose, listing], None) == [loose, listing]


def test_the_manifest_fix_says_legal_holds_are_kept(initialised: Config) -> None:
    """B13 round 17 U73: MANIFEST_FIX said moving the manifest aside forgets "the deletions, holds and archive
    it recorded", but legal holds live in governance/holds.json, outside the manifest, and survive a new one;
    what it loses is the deletion breaker's suspended removals. The fix says both, and stays the person's."""
    fix = doctor.MANIFEST_FIX
    holds = governance._holds_file(expand(initialised.state_dir))
    assert holds.parent.parent == expand(initialised.state_paths.db).parent  # beside the manifest, not in it
    assert f"legal holds are kept, in {holds.parent.name}/{holds.name}" in fix, fix
    assert "the deletion breaker's suspended removals" in fix and "deletions, holds and" not in fix, fix
    assert doctor.is_persons_fix(fix)


def _raise_sqlite(kind: str, where: Path) -> None:
    """Raise a real sqlite3 error of ``kind`` from a scratch database at ``where`` (not the manifest)."""
    conn = sqlite3.connect(where, isolation_level=None, timeout=0)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("CREATE TABLE IF NOT EXISTS t (k TEXT PRIMARY KEY)")
    if kind == "locked":
        holder = sqlite3.connect(where, isolation_level=None)
        holder.execute("BEGIN EXCLUSIVE")
        try:
            conn.execute("SELECT count(*) FROM t")
        finally:
            holder.execute("ROLLBACK")
            holder.close()
    elif kind == "integrity":
        conn.execute("INSERT OR IGNORE INTO t VALUES ('a')")
        conn.execute("INSERT INTO t VALUES ('a')")
    else:
        conn.execute("SELECT missing FROM t")


@pytest.mark.parametrize("kind", ["locked", "integrity", "no-such-column"])
def test_only_a_locked_or_busy_database_is_one_line_other_sqlite_errors_keep_their_traceback(
    initialised: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    """B13 round 17 U72: round 16 T12's catch-all printed every sqlite3 error as one line and exit 1, its
    traceback at DEBUG only, so a code defect (an IntegrityError, a missing column) left no stack in a
    LaunchAgent's err.log. Only a locked or busy database (SQLITE_BUSY, SQLITE_LOCKED) is one line now; any
    other error propagates with its traceback, as before T12."""
    scratch = tmp_path / "scratch.sqlite"

    def handler(_args: object) -> int:
        _raise_sqlite(kind, scratch)
        return cli.EXIT_OK

    monkeypatch.setattr(cli, "_cmd_curate", handler)
    argv = ["curate", "--config", str(initialised.config_path)]
    if kind == "locked":
        assert cli.main(argv) == cli.EXIT_FAILED
        err = capsys.readouterr().err.splitlines()
        assert err == ["error: OperationalError: database is locked"], err
    else:
        monkeypatch.setenv("__AGENTSYNC_RAISE", "1")  # C-3: else main's bug report, exit 1
        with pytest.raises(sqlite3.IntegrityError if kind == "integrity" else sqlite3.OperationalError):
            cli.main(argv)


@pytest.mark.parametrize(
    ("code", "said"),
    [
        (sqlite3.SQLITE_FULL, "database or disk is full"),
        (sqlite3.SQLITE_READONLY, "attempt to write a readonly database"),
        (sqlite3.SQLITE_IOERR, "disk I/O error"),
        (sqlite3.SQLITE_CANTOPEN, "unable to open database file"),
        (sqlite3.SQLITE_IOERR | (13 << 8), "disk I/O error"),  # an extended code: IOERR_FSYNC
    ],
    ids=["full", "readonly", "ioerr", "cantopen", "ioerr-extended"],
)
def test_a_full_read_only_or_failing_disk_is_one_line_with_no_traceback(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    code: int,
    said: str,
) -> None:
    """B13 round 18 V59: U72 kept every sqlite3 error but a locked or busy one as a traceback, so a full disk,
    a read-only or failing volume, or a file that will not open escaped main as a raw traceback. Those codes
    (the Mac's, not the code's: an allowlist, extended codes included) are one ``error:`` line and exit 1,
    the traceback at -vv; a code no one listed still raises (the integrity and missing-column cases above)."""

    def handler(_args: object) -> int:
        exc = sqlite3.OperationalError(said)
        exc.sqlite_errorcode = code  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr(cli, "_cmd_curate", handler)
    assert cli.main(["curate", "--config", str(initialised.config_path)]) == cli.EXIT_FAILED
    err = capsys.readouterr().err.splitlines()
    assert err == [f"error: OperationalError: {said}"], err
    assert doctor.environmental(sqlite3.OperationalError()) is False
    misuse = sqlite3.OperationalError("bad parameter or other API misuse")
    misuse.sqlite_errorcode = sqlite3.SQLITE_MISUSE  # type: ignore[attr-defined]
    assert not doctor.environmental(misuse), "a code no one listed keeps its traceback"


def test_status_calls_a_locked_state_file_busy_as_the_report_does(tmp_path: Path) -> None:
    """B13 round 18 V60: status's words for a locked manifest were "the state file cannot be read (database is
    locked)" while the report said busy. Both test the code (``doctor.contended``), and status names no sync:
    the holder can be another status migrating the schema."""
    from agentsync import setup_report  # noqa: PLC0415

    scratch = tmp_path / "scratch.sqlite"
    with pytest.raises(sqlite3.OperationalError) as locked:
        _raise_sqlite("locked", scratch)
    assert locked.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
    assert cli._unread_words(locked.value) == (
        "the state file is busy: another agentsync run holds it; try again when it ends"
    )
    coded = sqlite3.OperationalError("a message that names no lock")
    coded.sqlite_errorcode = sqlite3.SQLITE_LOCKED  # type: ignore[attr-defined]
    assert cli._unread_words(coded).startswith("the state file is busy: ")
    assert setup_report._why_not_read(coded).startswith("the state file is busy")
    malformed = sqlite3.DatabaseError("database disk image is malformed")
    malformed.sqlite_errorcode = sqlite3.SQLITE_CORRUPT  # type: ignore[attr-defined]
    assert cli._unread_words(malformed) == "the state file cannot be read: database disk image is malformed"


def _damage_table_root(db: Path, table: str) -> int:
    """Overwrite the first 64 bytes of ``table``'s root page with 0xff, after a checkpoint, leaving the header
    and the schema intact; returns the page number."""
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (root,) = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = ?", (table,)).fetchone()
        (size,) = conn.execute("PRAGMA page_size").fetchone()
    finally:
        conn.close()
    for name in ("-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    with db.open("r+b") as f:
        f.seek((root - 1) * size)
        f.write(b"\xff" * 64)
    return int(root)


def _damage_table_leaf(db: Path, table: str, *, last: bool = False) -> int:
    """Write junk over a leaf page of ``table`` that is not its root, after a checkpoint, leaving the header,
    the schema and the root intact; returns the page number. The root must be an interior page (enough
    rows); its first child is found by reading the b-tree page itself, as the macOS sqlite3 has no dbstat
    (B13 round 18 V42: the root-page damage above never reached a leaf below an interior page). ``last``:
    the right-most leaf instead, which a read of the table's first row never reaches (B13 round 19 W41)."""
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (root,) = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = ?", (table,)).fetchone()
        (size,) = conn.execute("PRAGMA page_size").fetchone()
    finally:
        conn.close()
    for name in ("-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    data = db.read_bytes()
    page = int(root)
    while True:  # down the left-most child pointers to a leaf
        at = (page - 1) * size + (100 if page == 1 else 0)
        kind = data[at]
        if kind == 0x0D:  # a table leaf
            break
        assert kind == 0x05, f"page {page}: not a table b-tree page ({kind:#x})"
        if last:  # the interior header's right-most pointer
            page = int.from_bytes(data[at + 8 : at + 12], "big")
            continue
        first = int.from_bytes(data[at + 12 : at + 14], "big")  # the first cell's offset in its page
        page = int.from_bytes(data[(page - 1) * size + first : (page - 1) * size + first + 4], "big")
    assert page != root, "the table fits on its root page: no leaf below it"
    with db.open("r+b") as f:
        f.seek((page - 1) * size)
        f.write(os.urandom(size))
    return page


def _notadb(tmp: Path) -> sqlite3.DatabaseError:
    """A real SQLITE_NOTADB, as a read of a damaged manifest raises it."""
    junk = tmp / "junk.db"
    junk.write_bytes(os.urandom(4096))
    try:
        sqlite3.connect(junk).execute("SELECT 1 FROM sqlite_master").fetchall()
    except sqlite3.DatabaseError as exc:
        assert doctor.unreadable_code(exc)
        return exc
    raise AssertionError("random bytes read as a database")


def test_manifest_damage_a_files_read_again_meets_stops_the_sync(
    initialised: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review backtest er-30#0: _sync_source's own catch around _reread_source logged the manifest's
    SQLITE_NOTADB as "reading files again stopped", and the sync exited 0 with no state line and no
    manifest-unreadable.json. It re-raises now, as _run_source's catch does, so the sync exits 65."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    damage = _notadb(tmp_path)

    def reread(*_a: object, **_k: object) -> None:
        raise damage

    monkeypatch.setattr(cycle_mod._Cycle, "_reread_source", reread)
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_STATE
    assert "cannot be read" in capsys.readouterr().err
    assert doctor.recorded_unreadable(initialised.state_paths.db) is not None


def test_manifest_damage_a_dry_run_meets_is_raised_not_a_failed_source(
    initialised: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review backtest er-30#0: the dry run's catch made the manifest's damage a failed source (exit 1)."""
    assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    damage = _notadb(tmp_path)

    def scan(*_a: object, **_k: object) -> None:
        raise damage

    monkeypatch.setattr(cycle_mod._Cycle, "_scan_and_classify", scan)
    with pytest.raises(sqlite3.DatabaseError):
        run_cycle(initialised, mode=CycleMode.DRY_RUN)


@pytest.mark.parametrize("where", ["root", "leaf", "last leaf"])
def test_a_manifest_damaged_under_a_table_status_reads_fails_status(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    """B13 round 17 U64, U95: with the items table's root page damaged under an intact header and schema,
    status exited 0 with every check [ok] and "NEXT: cannot read the state: DatabaseError: database disk
    image is malformed", and so did install.sh's doctor, while the sync then exited 65. Status's own read of
    the loop's state hits the damage: its SQLITE_CORRUPT now FAILs state_dir.manifest, the person's, once.
    Round 18 V42: the same for a leaf page below an interior root (enough files that items needs one), which
    the root-page case never reached; the sync exits 65 on it too. B13 round 20 X51: since round 19 W41's
    probe reads each table's first row, those two pages FAIL through the probe, and the loop read's own FAIL
    (``cli._with_damaged_manifest``) had no test: the last leaf is one the probe misses and status's loop read
    hits, with no sync run between, so that FAIL is the loop read's alone."""
    cfg = str(initialised.config_path)
    if where != "root":
        [src] = [s for s in initialised.sources if s.kind is SourceKind.LOCAL]
        assert src.path is not None
        bulk = expand(src.path) / "bulk"
        bulk.mkdir()
        for i in range(160):
            (bulk / f"note-{i:03d}.txt").write_text(f"Contoso note {i}.\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    if where != "root":
        _damage_table_leaf(db, "items", last=where == "last leaf")
    else:
        assert _damage_table_root(db, "items") > 1
    if where == "last leaf":  # only the loop read can find it: no probe and no record says it
        assert doctor.manifest_unreadable(db) is None and doctor.recorded_unreadable(db) is None
    else:  # B13 round 19 W41: the probe reads each table's first row, so it no longer reads past either page
        assert doctor.manifest_unreadable(db) is not None
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    fails = [ln for ln in out if ln.startswith("[FAIL] ")]
    assert rc == cli.EXIT_FAILED and len(fails) == 1, out
    assert fails[0].startswith("[FAIL] state_dir.manifest ") and f" — {db} cannot be read: " in fails[0], (
        fails
    )
    assert fails[0].endswith(f"(fix: {doctor.MANIFEST_FIX})"), fails
    assert out[0] == f"NEXT: the state_dir.manifest check failed: {PERSONS_STEP}", out[0]
    assert "cannot read the state" not in out[0]
    names = [ln.split("]", 1)[1].split()[0] for ln in out if ln.startswith("[")]
    assert names.index("state_dir.manifest") == names.index("state_dir.files") + 1, names
    monkeypatch.setenv(cli.NO_NEXT_HINT_ENV, "1")  # install.sh's call
    assert cli.main(["doctor", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr().out.splitlines()
    assert len([ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]) == 1, out
    if where != "root":
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_STATE


def test_the_setup_reports_doctor_fails_damage_only_its_loop_read_reaches(
    initialised: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 20 X51: the report's Doctor hook goes through ``_with_damaged_manifest`` too; on the last
    leaf of items, which the probe misses, its one FAIL and the Loop NEXT are that read's."""
    from agentsync import setup_report  # noqa: PLC0415

    monkeypatch.setattr(setup_report, "_launchctl_print", lambda run, label: (113, "not loaded"))
    cfg = str(initialised.config_path)
    [src] = [s for s in initialised.sources if s.kind is SourceKind.LOCAL]
    assert src.path is not None
    bulk = expand(src.path) / "bulk"
    bulk.mkdir()
    for i in range(160):
        (bulk / f"note-{i:03d}.txt").write_text(f"Contoso note {i}.\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    _damage_table_leaf(db, "items", last=True)
    assert doctor.manifest_unreadable(db) is None and doctor.recorded_unreadable(db) is None
    out = tmp_path / "r.md"
    assert cli.main(["setup-report", "--out", str(out), "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    text = out.read_text(encoding="utf-8").splitlines()
    (summary,) = [ln for ln in text if ln.startswith("- doctor: ")]
    assert summary.startswith("- doctor: 1 FAIL"), summary
    (loop_line,) = [ln for ln in text if ln.startswith("- Loop: ")]
    assert "NEXT: the state_dir.manifest check failed" in loop_line, loop_line


def test_the_loop_reads_damage_fail_goes_after_the_state_dir_checks_once(initialised: Config) -> None:
    """B13 round 20 X51: ``_with_damaged_manifest`` itself: a coded SQLITE_CORRUPT with no state_dir.manifest
    entry inserts exactly one FAIL after the last state_dir check; SQLITE_BUSY, or a FAIL already there,
    adds nothing."""
    cfg = initialised
    checks = [
        doctor.CheckResult("python", True, "3.11"),
        doctor.CheckResult("state_dir", True, "ok"),
        doctor.CheckResult("state_dir.files", True, "ok"),
        doctor.CheckResult("sources", True, "ok"),
    ]
    corrupt = sqlite3.DatabaseError("database disk image is malformed")
    corrupt.sqlite_errorcode = sqlite3.SQLITE_CORRUPT  # type: ignore[attr-defined]
    got = cli._with_damaged_manifest(cfg, checks, corrupt)
    assert [r.name for r in got] == [
        "python",
        "state_dir",
        "state_dir.files",
        "state_dir.manifest",
        "sources",
    ]
    assert cli._with_damaged_manifest(cfg, got, corrupt) == got
    busy = sqlite3.OperationalError("database is locked")
    busy.sqlite_errorcode = sqlite3.SQLITE_BUSY  # type: ignore[attr-defined]
    assert cli._with_damaged_manifest(cfg, checks, busy) == checks
    assert cli._with_damaged_manifest(cfg, checks, None) == checks


_MANIFEST_TABLES = (
    "meta",
    "sources",
    "items",
    "runs",
    "run_sources",
    "cache",
    "outputs",
    "cursors",
    "depends",
    "item_aliases",
    "redacted_items",
    "run_changes",
    "schema_migrations",
    "tombstones",
)
_TABLES_SINCE_W41 = ("run_restores",)
"""Tables added after W41's measurement (§16.143 counts :data:`_MANIFEST_TABLES` as it was): damaged too
(B13 round 49 C3714)."""


@pytest.mark.parametrize(
    "table, where",
    [(t, "root") for t in (*_MANIFEST_TABLES, *_TABLES_SINCE_W41)]
    + [("cache", "last leaf"), ("outputs", "last leaf")],
)
def test_damage_under_any_table_fails_status_and_stops_the_sync(
    initialised: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    table: str,
    where: str,
) -> None:
    """B13 round 19 W41: damage under the cache or outputs table passed status (exit 0, no FAIL), the report
    pointed at a Doctor state_dir.manifest line it never printed, and the sync failed the source, exit 1,
    with a traceback and "run sync again": the cycle's catches made SQLITE_CORRUPT a source's failure. Status
    now reads each table's first row (``NOT INDEXED``: an index answers ``count(*)``), every command a
    damaged table stops says the one state line and exits 65, and damage deeper in a table that only a sync
    reaches is kept for status while the file is the same."""
    from agentsync import setup_report  # noqa: PLC0415

    monkeypatch.setattr(setup_report, "_launchctl_print", lambda run, label: (113, "not loaded"))
    cfg = str(initialised.config_path)
    [src] = [s for s in initialised.sources if s.kind is SourceKind.LOCAL]
    assert src.path is not None
    if where != "root":
        bulk = expand(src.path) / "bulk"
        bulk.mkdir()
        for i in range(160):
            (bulk / f"note-{i:03d}.txt").write_text(f"Contoso note {i}.\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    report = tmp_path / "r.md"
    if where == "root":
        _damage_table_root(db, table)
    else:
        _damage_table_leaf(db, table, last=True)
        assert doctor.manifest_unreadable(db) is None  # a first-row read misses the last leaf
        # before any sync reaches it, the report's evidence read does: its Doctor FAILs for the pointer
        assert cli.main(["setup-report", "--out", str(report), "--config", cfg]) == cli.EXIT_OK
        text = report.read_text(encoding="utf-8").splitlines()
        assert [ln for ln in text if "see Doctor's state_dir.manifest line" in ln], text
        assert len([ln for ln in text if ln.startswith("[FAIL] state_dir.manifest ")]) == 1, text
        assert [ln for ln in text if ln.startswith("- doctor: 1 FAIL")], text
        # B13 round 20 X80: the Loop line's NEXT is the loop's own, which the damage does not reach; it says
        # beside it that the report's read found the file damaged
        (loop_line,) = [ln for ln in text if ln.startswith("- Loop: ")]
        assert (
            " (the loop's own read; the report's read of the state file found it damaged: the "
            "state_dir.manifest [FAIL] line under Doctor says what to do first)" in loop_line
        ), loop_line
        for i in range(160):  # every file changes, so the sync reads every row
            (expand(src.path) / "bulk" / f"note-{i:03d}.txt").write_text(
                f"Contoso {i} v2.\n", encoding="utf-8"
            )
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_STATE
    err = capsys.readouterr().err
    assert "Traceback" not in err and "BLOCKING CYCLE" not in err and "sync again" not in err, err
    (state,) = [ln for ln in err.splitlines() if ln.startswith("state: ")]
    assert state.startswith(f"state: {db} cannot be read: ") and state.endswith(
        f"(fix: {doctor.MANIFEST_FIX})"
    )
    rc, out = _status(cfg, capsys)
    fails = [ln for ln in out if ln.startswith("[FAIL] ")]
    assert rc == cli.EXIT_FAILED and len(fails) == 1 and fails[0].startswith("[FAIL] state_dir.manifest "), (
        out
    )
    assert cli.main(["setup-report", "--out", str(report), "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    text = report.read_text(encoding="utf-8").splitlines()
    (summary,) = [ln for ln in text if ln.startswith("- doctor: ")]
    assert summary.startswith("- doctor: 1 FAIL"), summary
    if any("see Doctor's state_dir.manifest line" in ln for ln in text):
        assert [ln for ln in text if ln.startswith("[FAIL] state_dir.manifest ")], text


def test_a_state_file_unopenable_is_one_in_the_state_folder(tmp_path: Path) -> None:
    """X15's reviewer: a permission error from any path read as "this account cannot open the state file", a
    docs repo the loop cannot search included. Only the manifest's open error or a path in the state folder
    is."""
    root = tmp_path / "state"
    inside = PermissionError(errno.EACCES, "Permission denied", str(root / "manifest.sqlite"))
    outside = PermissionError(errno.EACCES, "Permission denied", str(tmp_path / "docs" / ".git"))
    assert doctor.state_unopenable(inside, root) and not doctor.state_unopenable(outside, root)
    assert not doctor.state_unopenable(inside) and not doctor.state_unopenable(None)
    assert doctor.state_unopenable(ManifestOpenError("x cannot be opened", errno.EACCES))
    assert not doctor.state_unopenable(ManifestPathError("x cannot be opened", errno.EISDIR))


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a folder of any mode")
@pytest.mark.parametrize("mode", [0o000, 0o500, 0o400])
def test_staging_left_at_a_bad_mode_is_repaired_not_a_failed_cycle(tmp_path: Path, mode: int) -> None:
    """X4's reviewer: emptying staging in place listed it before its chmod, so a staging folder left at 000,
    0500 or 0400 failed every cycle where rmtree-then-chmod had repaired it. The mode is set first and a child
    that will not go is left, never a failed cycle."""
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "left.pdf").write_bytes(b"x")
    staging.chmod(mode)
    cycle_mod._clear_staging(staging)
    assert stat.S_IMODE(staging.stat().st_mode) == 0o700 and list(staging.iterdir()) == []


def test_a_listing_warn_over_damage_only_a_sync_read_makes_no_claim_about_the_loop(
    initialised: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 20 X46, X14: damage on the last leaf of outputs, which the read-only probe misses, stopped a
    sync (exit 65, its record kept), and status's listing warn then said "the loop cannot read the state file"
    under a loop line read from that file; the report's Summary said the same of the warn and filed the
    record's state_dir.manifest FAIL as unexpected. The note says the state file cannot be read and no sync
    lists the source until it can (still no fix: a sync exits 65), and the Summary files the FAIL as the
    person's beside the warn."""
    from agentsync import setup_report  # noqa: PLC0415

    monkeypatch.setattr(setup_report, "_launchctl_print", lambda run, label: (113, "not loaded"))
    cfg = str(initialised.config_path)
    [src] = [s for s in initialised.sources if s.kind is SourceKind.LOCAL]
    assert src.path is not None
    bulk = expand(src.path) / "bulk"
    bulk.mkdir()
    for i in range(160):
        (bulk / f"note-{i:03d}.txt").write_text(f"Contoso note {i}.\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    _damage_table_leaf(db, "outputs", last=True)
    assert doctor.manifest_unreadable(db) is None
    for i in range(160):
        (bulk / f"note-{i:03d}.txt").write_text(f"Contoso {i} v2.\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_STATE
    assert doctor.recorded_unreadable(db) is not None
    beats = initialised.state_paths.heartbeat
    data = json.loads(beats.read_text(encoding="utf-8"))
    sid = _local_id(initialised)
    data[sid]["consecutive_incomplete"] = 5
    beats.write_text(json.dumps(data), encoding="utf-8")
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED, out
    assert any(ln.startswith("loop: skill ") for ln in out), out  # the loop read the file
    (warn,) = [ln for ln in out if ln.startswith(f"[warn] heartbeat.{sid} ")]
    assert warn.endswith(f"({doctor.LISTING_STATE_UNREADABLE_NOTE})"), warn
    assert "the loop cannot read" not in warn and "(fix: " not in warn, warn
    report = tmp_path / "r.md"
    assert cli.main(["setup-report", "--out", str(report), "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    (summary,) = [ln for ln in report.read_text(encoding="utf-8").splitlines() if ln.startswith("- doctor: ")]
    assert "state_dir.manifest FAIL (the person's; see Doctor)" in summary, summary
    assert "the loop cannot read" not in summary, summary
    unexpected = summary.split("unexpected", 1)[1] if "unexpected" in summary else ""
    assert "state_dir.manifest" not in unexpected, summary


_MANIFEST_INDEXES = (
    "sqlite_autoindex_meta_1",
    "sqlite_autoindex_sources_1",
    "sqlite_autoindex_items_1",
    "items_by_path",
    "items_by_parent",
    "items_by_canonical",
    "items_by_verdict",
    "sqlite_autoindex_cursors_1",
    "sqlite_autoindex_cache_1",
    "sqlite_autoindex_outputs_1",
    "sqlite_autoindex_outputs_2",
    "outputs_by_item",
    "outputs_by_key",
    "sqlite_autoindex_tombstones_1",
    "sqlite_autoindex_run_sources_1",
    "sqlite_autoindex_depends_1",
    "depends_by_source",
    "sqlite_autoindex_item_aliases_1",
    "item_aliases_by_item",
    "sqlite_autoindex_redacted_items_1",
    "sqlite_autoindex_run_changes_1",
    "sqlite_autoindex_run_restores_1",
)


def test_the_index_list_is_the_manifests(tmp_path: Path) -> None:
    """Every index of a new manifest is in :data:`_MANIFEST_INDEXES`, so a new one is damaged below too."""
    Manifest(tmp_path / "m.sqlite").close()
    conn = sqlite3.connect(tmp_path / "m.sqlite")
    try:
        found = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND rootpage > 0")
        }
    finally:
        conn.close()
    assert found == set(_MANIFEST_INDEXES)


@pytest.mark.parametrize("index", _MANIFEST_INDEXES)
def test_damage_under_an_index_root_fails_status_before_any_sync(
    initialised: Config, capsys: pytest.CaptureFixture[str], index: str
) -> None:
    """B13 round 20 X50: damage under an index root (items_by_path, items_by_canonical, ...) passed status,
    exit 0 with no FAIL, while install.sh's step 1 read it and the next sync exited 65; only that sync's
    record then made status FAIL. The read-only probe reads each index's first entry (``INDEXED BY``) as
    install.sh does: status FAILs state_dir.manifest at once, and the sync stops before it runs, exit 65."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    _damage_table_root(db, index)
    assert doctor.manifest_unreadable(db) is not None
    assert doctor.recorded_unreadable(db) is None  # no sync has read it
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    fails = [ln for ln in out if ln.startswith("[FAIL] ")]
    assert rc == cli.EXIT_FAILED and len(fails) == 1 and fails[0].startswith("[FAIL] state_dir.manifest "), (
        out
    )
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_STATE
    err = capsys.readouterr().err
    assert "Traceback" not in err, err
    (state,) = [ln for ln in err.splitlines() if ln.startswith("state: ")]
    assert state.startswith(f"state: {db} cannot be read: ") and state.endswith(
        f"(fix: {doctor.MANIFEST_FIX})"
    )


def _record_beside(db: Path) -> Path:
    return db.with_name(doctor._UNREADABLE_RECORD)


def test_a_record_of_damage_goes_once_a_command_reads_the_manifest_written_since(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 20 X33: manifest-unreadable.json stayed beside a manifest restored or written since, its
    name saying the manifest is unreadable. A command that reads the manifest whole removes a record that no
    longer matches it; status, which writes nothing, never does; a record that still matches stays."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    doctor.record_unreadable(db, sqlite3.DatabaseError("database disk image is malformed"), "sync")
    assert doctor.recorded_unreadable(db) is not None
    with cli._state_readable(initialised):  # (c) the same file read whole: the record still matches, stays
        pass
    assert _record_beside(db).exists()
    conn = sqlite3.connect(db)  # the file is written since: the record is stale
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('x33', '1')")
    conn.commit()
    conn.close()
    assert doctor.recorded_unreadable(db) is None
    capsys.readouterr()
    rc, _out = _status(cfg, capsys)  # (b) status writes nothing
    assert rc == cli.EXIT_OK and _record_beside(db).exists()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # (a) a sync that reads it removes it
    assert not _record_beside(db).exists()


def test_the_recorded_fail_names_the_command_that_read_the_damage(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 20 X54: the recorded state_dir.manifest FAIL always said "(a sync read it)", though purge,
    curate and exclude-empty write the record too. It names the command, and a record from an older build,
    with none, says "an agentsync command"."""
    cfg = str(initialised.config_path)
    [src] = [s for s in initialised.sources if s.kind is SourceKind.LOCAL]
    assert src.path is not None
    bulk = expand(src.path) / "bulk"
    bulk.mkdir()
    for i in range(160):
        (bulk / f"note-{i:03d}.txt").write_text(f"Contoso note {i}.\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    _damage_table_leaf(db, "items", last=True)
    assert doctor.manifest_unreadable(db) is None
    capsys.readouterr()
    assert cli.main(["purge", "path=bulk/*", "--dry-run", "--config", cfg]) == cli.EXIT_STATE
    rc, out = _status(cfg, capsys)
    (fail,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert rc == cli.EXIT_FAILED and "(an agentsync purge read it)" in fail and "a sync" not in fail, fail
    record = json.loads(_record_beside(db).read_text(encoding="utf-8"))
    del record["command"]  # an older build's record
    _record_beside(db).write_text(json.dumps(record), encoding="utf-8")
    rc, out = _status(cfg, capsys)
    (fail,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert "(an agentsync command read it)" in fail, fail


@pytest.mark.parametrize("hint", ["by hand", "install.sh"])
def test_the_setup_reports_doctor_fails_a_manifest_damaged_under_a_table_as_status_does(
    initialised: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    hint: str,
) -> None:
    """B13 round 18 V14, V52, V56, V71: on the manifest U64's test damages, status FAILed state_dir.manifest
    and the setup report said "doctor: 0 FAIL" and "NEXT: none", and its "see Doctor's state_dir.manifest
    line" pointers named a line Doctor never printed. The report's Doctor hook reads the loop first, as status
    does: one FAIL, filed under the state file that cannot be read (with the listing warn beside it, not
    judged), and the Loop NEXT is rule 1's, the one status prints. B13 round 19 W11: that listing warn pointed
    at the Loop line for a WAITING ON YOU line (under install.sh) or at the WAITING ON YOU lines (by hand),
    which a state the loop cannot read never has; it says so, in the report and in status."""
    from agentsync import setup_report  # noqa: PLC0415

    if hint == "install.sh":
        monkeypatch.setenv(doctor.NO_NEXT_HINT_ENV, "1")
    else:
        monkeypatch.delenv(doctor.NO_NEXT_HINT_ENV, raising=False)

    monkeypatch.setattr(setup_report, "_launchctl_print", lambda run, label: (113, "not loaded"))
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    beats = initialised.state_paths.heartbeat
    data = json.loads(beats.read_text(encoding="utf-8"))
    sid = _local_id(initialised)
    data[sid]["consecutive_incomplete"] = 3  # the listing warn of an emptied folder (TD's)
    beats.write_text(json.dumps(data), encoding="utf-8")
    _damage_table_root(initialised.state_paths.db, "items")
    out = tmp_path / "r.md"
    assert cli.main(["setup-report", "--out", str(out), "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    text = out.read_text(encoding="utf-8")
    fails = [ln for ln in text.splitlines() if ln.startswith("[FAIL] ")]
    assert len(fails) == 1 and fails[0].startswith("[FAIL] state_dir.manifest "), fails
    (summary,) = [ln for ln in text.splitlines() if ln.startswith("- doctor: ")]
    assert summary.startswith("- doctor: 1 FAIL, 1 warn "), summary
    assert (
        "from the state file that cannot be read (2 checks): state_dir.manifest FAIL (the person's; see "
        f"Doctor), heartbeat.{sid} warn (not judged: the state file cannot be read)" in summary
    ), summary
    assert "unexpected 0" in summary, summary
    (loop_line,) = [ln for ln in text.splitlines() if ln.startswith("- Loop: ")]
    assert "NEXT: the state_dir.manifest check failed: " in loop_line, loop_line
    assert "NEXT: none" not in loop_line, loop_line
    assert "the report's read of the state file found it damaged" not in loop_line, "doctor's own FAIL (X80)"
    assert "WAITING ON YOU:" not in loop_line, loop_line
    (warn,) = [ln for ln in text.splitlines() if ln.startswith(f"[warn] heartbeat.{sid} ")]
    assert warn.endswith(f"({doctor.LISTING_STATE_UNREADABLE_NOTE})"), warn
    pointing = [ln for ln in text.splitlines() if "WAITING ON YOU line" in ln and ln != summary]
    assert pointing == [], pointing
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_FAILED
    (warn,) = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith(f"[warn] heartbeat.{sid} ")]
    assert warn.endswith(f"({doctor.LISTING_STATE_UNREADABLE_NOTE})"), warn


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize("what", ["file", "folder"])
def test_a_manifest_this_account_cannot_open_is_one_line_and_kept(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """B13 round 19 W65: a manifest this account cannot open (a root-owned file one sudo run left, a folder
    made read-only) ended ``sync`` and ``curate`` on a raw PermissionError traceback from ``os.open``, exit 1:
    V59 covered only sqlite's errors. It is one ``error: state:`` line naming the file and its fix, exit 1:
    not 65, whose move-aside fix would throw away a manifest that is not damaged.

    B13 round 21 Y31, Y69: that fix was W65's generic "owner and mode 600" while status named ``chmod 600
    <file>`` (or ``chmod 700 <folder>``, or another account's file the person's chown), and the sync printed
    no NEXT, so the setup prompt sent the agent to the report past its own chmod. The fix is
    ``doctor.state_path_fix``'s, status's own, for sync, curate and add-source; an interactive sync adds a
    NEXT naming status, never the fix itself (another account's is the person's sudo)."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    root = Path(os.path.realpath(expand(initialised.state_paths.root)))
    folder = str(initialised.sources[0].path)  # type: ignore[union-attr]
    before = db.read_bytes()
    target = db
    if what == "folder":  # no file yet, in a folder this account cannot write: the open that creates it fails
        db.rename(db.with_name("kept.sqlite"))
        for side in db.parent.glob(db.name + "-*"):
            side.unlink()
        target = db.parent
    target.chmod(0o500 if what == "folder" else 0o000)
    try:
        own = f"chmod {'700' if what == 'folder' else '600'} {doctor._shell_path(target)}"
        assert doctor.state_path_fix(root, Path(os.path.realpath(db))) == own
        if what == "file":  # status's state_dir.files FAIL names the same fix
            rc, out = _status(cfg, capsys)
            (files,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.files ")]
            assert rc == cli.EXIT_FAILED and files.endswith(f"(fix: {own})"), files
        # curate opens no manifest that is not there yet
        commands = (["sync"], ["sync", "--mode", "poll"], ["add-source", folder])
        for argv in (*commands, *([["curate"]] if what == "file" else [])):
            capsys.readouterr()
            assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
            captured = capsys.readouterr()
            err = captured.err
            assert "Traceback" not in err and "PermissionError" not in err, err
            (line,) = [ln for ln in err.splitlines() if ln.startswith("error: state: ")]
            # B13 round 22 Z53: no manifest yet, so nothing is there to be damaged
            fix = f"{own}; the file itself is not damaged" if what == "file" else own
            # B13 round 22 Z15: the folder's fix says the folder refused, not the file the line names
            why = ": its folder refuses this account" if what == "folder" else ""
            assert line == f"error: state: {db} cannot be opened: Permission denied{why} (fix: {fix})", line
            assert doctor.MANIFEST_FIX not in err and cli._ACCESS_FIX not in err, err
            nexts = [ln for ln in captured.out.splitlines() if ln.startswith("NEXT: ")]
            assert nexts == ([f"NEXT: {cli.STATE_REFUSED_STEP}"] if argv == ["sync"] else []), (argv, nexts)
        # install.sh's run names its own NEXT
        monkeypatch.setenv("AGENTSYNC_NO_NEXT_HINT", "1")
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        assert "NEXT: " not in capsys.readouterr().out
        monkeypatch.delenv("AGENTSYNC_NO_NEXT_HINT")
        # another account's file (a sudo sync's): the person's chown, and the NEXT still names only status
        me = os.getuid()
        monkeypatch.setattr(doctor.os, "getuid", lambda: me + 1)
        capsys.readouterr()
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        captured = capsys.readouterr()
        (line,) = [ln for ln in captured.err.splitlines() if ln.startswith("error: state: ")]
        kept = "; the file itself is not damaged" if what == "file" else ""
        assert line.endswith(f"(fix: {doctor._persons_chown(root)}{kept})"), line
        assert doctor.is_persons_fix(line.split(" (fix: ", 1)[1])
        (step,) = [ln for ln in captured.out.splitlines() if ln.startswith("NEXT: ")]
        assert "sudo" not in step and "chown" not in step and "chmod" not in step, step
        monkeypatch.undo()
    finally:
        target.chmod(0o700 if what == "folder" else 0o600)
    if what == "folder":
        assert not db.exists()
        db.with_name("kept.sqlite").rename(db)
    assert db.read_bytes() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_the_syncs_next_over_its_own_state_file_promises_no_owner_status_does_not_name(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 22 Z37: over this account's own manifest at 0000 the sync's NEXT said status's "NEXT says
    whose it is", but status's NEXT for the agent's own chmod is an imperative that names no owner. The sync's
    NEXT sends the agent to do what status's NEXT says, and promises no owner; status's is unchanged."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = expand(initialised.state_paths.db)
    for side in ("-wal", "-shm"):
        db.with_name(db.name + side).unlink(missing_ok=True)
    db.chmod(0)
    try:
        capsys.readouterr()
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        nexts = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("NEXT: ")]
        _rc, out = _status(cfg, capsys)
    finally:
        db.chmod(0o600)
    assert nexts == [f"NEXT: {cli.STATE_REFUSED_STEP}"], nexts
    assert "whose" not in cli.STATE_REFUSED_STEP and "do what its NEXT says" in cli.STATE_REFUSED_STEP
    assert (
        out[0] == "NEXT: the state_dir.files check failed: do what the fix on its [FAIL] line below says"
    ), out


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of any mode")
def test_a_wal_and_shm_this_account_cannot_write_name_both_files_one_fix_and_a_next(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 22 Z80: with WAL frames left in manifest.sqlite-wal (a run killed before its checkpoint) and
    the -wal and -shm at 0400, a sync's write raised SQLITE_READONLY, and the CLI printed only ``error:
    OperationalError: attempt to write a readonly database``, no fix and no NEXT, while status named ``chmod
    600`` of both. The line names every refused file with one fix for them all (one chmod per run was a
    trap) and the NEXT names status; a READONLY with no refused file keeps sqlite's line."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = expand(initialised.state_paths.db)
    root = db.parent
    leave = (
        "import os, sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "c.execute('PRAGMA wal_autocheckpoint=0')\n"
        "c.execute(\"UPDATE sources SET kind = kind || 'x'\")\n"
        "c.execute('UPDATE sources SET kind = substr(kind, 1, length(kind) - 1)')\n"
        "os._exit(0)\n"
    )
    subprocess.run([sys.executable, "-I", "-c", leave, str(db)], check=True)
    sides = [db.with_name(db.name + side) for side in ("-wal", "-shm")]
    assert all(p.exists() and p.stat().st_size > 0 for p in sides), sides
    for p in sides:
        p.chmod(0o400)
    try:
        capsys.readouterr()
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        said = capsys.readouterr()
        assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_FAILED
        polled = capsys.readouterr()
        _rc, out = _status(cfg, capsys)
    finally:
        for p in sides:
            p.chmod(0o600)
    fix = "chmod 600 " + " ".join(doctor._shell_path(root / p.name) for p in sides)
    assert said.err.strip() == (
        f"error: state: {sides[0]}, {sides[1]} cannot be opened for writing by this account (fix: {fix})"
    ), said.err
    assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")] == [
        f"NEXT: {cli.STATE_REFUSED_STEP}"
    ]
    assert "NEXT: " not in polled.out and polled.err.strip().endswith(f"(fix: {fix})"), polled
    (files,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.files ")]
    assert files.endswith(f"(fix: {fix})"), files  # the same fix status gives
    # a READONLY with no refused file (a folder it cannot write in): sqlite's own line, as before
    readonly = sqlite3.OperationalError("attempt to write a readonly database")
    readonly.sqlite_errorcode = sqlite3.SQLITE_READONLY  # type: ignore[attr-defined]
    monkeypatch.setattr(cli, "_cmd_sync", lambda args: (_ for _ in ()).throw(readonly))
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    said = capsys.readouterr()
    assert said.err.strip() == "error: OperationalError: attempt to write a readonly database", said.err
    assert "NEXT: " not in said.out


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
def test_a_manifest_behind_a_folder_that_refuses_a_search_is_still_not_damaged(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 22 Z53, the verifier's trap: a manifest that is there, in a folder at 0600 (read, no
    search), cannot be seen by ``exists()``, which raises on Python 3.11 (a second error over the first) or
    reads False. The guard is dropped only when the file is known to be absent, so it stays here, with no
    traceback."""
    import argparse  # noqa: PLC0415

    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = expand(initialised.state_paths.db)
    root = db.parent
    args = argparse.Namespace(config=cfg, command="sync")

    def refused(path: Path) -> ManifestOpenError:
        made = ManifestOpenError(f"{path} cannot be opened: Permission denied", errno.EACCES)
        made.__cause__ = PermissionError(errno.EACCES, "Permission denied", str(path))
        return made

    root.chmod(0o600)
    try:
        there = cli._manifest_open_fix(args, refused(db))
        gone = cli._manifest_open_fix(args, refused(root / "absent.sqlite"))
    finally:
        root.chmod(0o700)
    assert there == f"chmod 700 {doctor._shell_path(root)}; the file itself is not damaged", there
    assert gone.endswith("; the file itself is not damaged"), gone  # unknown behind the folder: kept
    # in an open folder, the same absent file is known to be absent: nothing is there to be damaged
    assert not cli._manifest_open_fix(args, refused(root / "absent.sqlite")).endswith(" not damaged")


@pytest.mark.parametrize("present", [True, False])
def test_a_manifest_on_a_read_only_volume_gets_the_persons_volume_fix_from_every_command(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, present: bool
) -> None:
    """B13 round 22 Z47, Z78: on a read-only volume ``os.open`` fails with EROFS, a plain OSError, so sync,
    curate and add-source gave the generic "owner and mode 600" words, the agent's chmod, which fails there,
    while status gave the person's volume fix. They give status's fix (``doctor.read_only_fix``) now, keyed on
    the errno; with no manifest yet, no "not damaged" (Z53)."""
    from agentsync import manifest as manifest_mod  # noqa: PLC0415

    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = expand(initialised.state_paths.db)
    if not present:
        db.rename(db.with_name("kept.sqlite"))
        for side in db.parent.glob(db.name + "-*"):
            side.unlink()
        # no manifest yet, not a lost one (B13 round 23 A29)
        expand(initialised.state_paths.heartbeat).unlink()
    real_open = manifest_mod.os.open

    def read_only(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if os.fsdecode(path) == str(db):
            raise OSError(errno.EROFS, "Read-only file system", str(db))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(manifest_mod.os, "open", read_only)
    fix = doctor.read_only_fix(Path(os.path.realpath(db)))
    want = f"{fix}; the file itself is not damaged" if present else fix
    folder = str(initialised.sources[0].path)  # type: ignore[union-attr]
    for argv in (["sync"], ["add-source", folder], *([["curate"]] if present else [])):
        capsys.readouterr()
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
        err = capsys.readouterr().err
        (line,) = [ln for ln in err.splitlines() if ln.startswith("error: state: ")]
        assert line == f"error: state: {db} cannot be opened: Read-only file system (fix: {want})", line
        assert doctor.is_persons_fix(line.split(" (fix: ", 1)[1]) and cli._ACCESS_FIX not in err, err
    monkeypatch.undo()
    if not present:
        db.with_name("kept.sqlite").rename(db)
    # a read-only volume outside the state folder: still the volume's fix, never a chmod (lane B's reviewer)
    import argparse  # noqa: PLC0415

    elsewhere = Path(os.path.realpath(initialised.config_path.parent)) / "other.sqlite"
    made = ManifestOpenError(f"{elsewhere} cannot be opened: Read-only file system", errno.EROFS)
    made.__cause__ = OSError(errno.EROFS, "Read-only file system", str(elsewhere))
    fix = cli._manifest_open_fix(argparse.Namespace(config=cfg, command="sync"), made)
    assert fix == doctor.read_only_fix(elsewhere), fix


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-000 folder")
@pytest.mark.parametrize("what", ["folder", "above", "file"])
def test_the_syncs_state_error_says_a_folder_refused_when_a_folder_did(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """B13 round 22 Z15 (round 22 ruling 3): with the state folder at 0000, or a folder above it refusing a
    search, the sync's line named manifest.sqlite and its NEXT "a state file", while the fix was the
    folder's. The path stays the one the system refused; the line says the folder refused it, and the NEXT
    says a state file or its folder. A file of this account's at 0000 keeps the file's words."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    target = {"folder": db.parent, "above": db.parent.parent, "file": db}[what]
    was = target.stat().st_mode & 0o777
    target.chmod(0o000)
    try:
        capsys.readouterr()
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        captured = capsys.readouterr()
    finally:
        target.chmod(was)
    (line,) = [ln for ln in captured.err.splitlines() if ln.startswith("error: state: ")]
    why = {
        "folder": ": its folder refuses this account (fix: chmod 700 ",
        "above": ": a folder above it refuses this account a search (fix: the person gives this account ",
        "file": "Permission denied (fix: chmod 600 ",
    }[what]
    assert why in line and "Traceback" not in captured.err, line
    assert f"NEXT: {cli.STATE_REFUSED_STEP}" in captured.out
    assert cli.STATE_REFUSED_STEP.startswith("this account cannot open a state file or its folder, ")


@pytest.mark.parametrize(
    ("code", "opened"),
    [
        (sqlite3.SQLITE_CANTOPEN, True),
        (sqlite3.SQLITE_PERM, True),
        (sqlite3.SQLITE_PERM | 256, True),  # an extended form of the same primary code
        (sqlite3.SQLITE_READONLY, True),
        (23, False),  # SQLITE_AUTH: only an authorizer callback raises it, and none is set
    ],
)
def test_the_codes_of_a_state_file_this_account_cannot_open_are_named(code: int, opened: bool) -> None:
    """B13 round 20 X48: status keyed "cannot be opened" on (8, 14, 23) under a comment naming SQLITE_PERM,
    which is 3; 23 is SQLITE_AUTH. A real SQLITE_PERM got the damaged-file words. The set is named once, in
    doctor, and status reads it."""
    exc = sqlite3.OperationalError("unable to open database file")
    exc.sqlite_errorcode = code  # type: ignore[attr-defined]
    assert doctor.cannot_open(exc) is opened
    words = cli._unread_words(exc)
    if opened:
        assert (
            words
            == "the state file cannot be opened: unable to open database file; the state_dir lines say why"
        )
    else:
        assert words == "the state file cannot be read: unable to open database file", words


def test_a_manifest_this_account_cannot_open_keeps_its_reason(tmp_path: Path) -> None:
    """B13 round 20 X47: W65's ManifestOpenError set no strerror, so status lost the reason ("a file cannot be
    opened; the state_dir lines say why", where fba3908a said "...: Permission denied"). The reason is its own
    attribute: setting strerror would turn ``str()`` into "[Errno 13] Permission denied", which the one-line
    ``error: state:`` must not print."""
    from agentsync import manifest as manifest_mod  # noqa: PLC0415

    made = ManifestOpenError(
        "/x/manifest.sqlite cannot be opened: Permission denied", errno.EACCES, "Permission denied"
    )
    assert str(made) == "/x/manifest.sqlite cannot be opened: Permission denied"
    assert (
        cli._unread_words(made) == "a file cannot be opened: Permission denied; the state_dir lines say why"
    )
    assert cli._unread_words(ManifestOpenError("x", errno.EACCES)) == (
        "a file cannot be opened; the state_dir lines say why"
    )
    assert cli._unread_words(ManifestPathError("x", errno.EISDIR, "Is a directory")) == (
        "a file cannot be opened: Is a directory"
    )
    if os.geteuid() != 0:  # root opens a mode-000 file
        db = tmp_path / "state" / "manifest.sqlite"
        db.parent.mkdir()
        db.write_bytes(b"")
        db.chmod(0)
        try:
            with pytest.raises(ManifestOpenError) as raised:
                manifest_mod._connect(db)
        finally:
            db.chmod(0o600)
        assert raised.value.reason == "Permission denied" and raised.value.strerror is None
        assert str(raised.value) == f"{db} cannot be opened: Permission denied"


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
@pytest.mark.parametrize("shut", ["state folder", "folder above", "manifest"])
def test_status_names_the_state_folder_when_the_folder_refuses_and_a_file_when_a_file_does(
    initialised: Config, capsys: pytest.CaptureFixture[str], shut: str
) -> None:
    """B13 round 22 Z5: with the state folder at 0000, or a folder above it that refuses a search, status
    said "cannot read the state: a file cannot be opened", since its first read was refused at the lock, a
    file, while every other line named the folder. Keyed on the folder (``doctor.state_folder_shut``), the
    words name it; a manifest at 0000 in a folder at 0700 is still a file."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    root = expand(initialised.state_paths.root)
    db = expand(initialised.state_paths.db)
    for side in ("-wal", "-shm"):
        db.with_name(db.name + side).unlink(missing_ok=True)
    target = {"state folder": root, "folder above": root.parent, "manifest": db}[shut]
    mode = stat.S_IMODE(target.stat().st_mode)
    capsys.readouterr()
    target.chmod(0)
    try:
        _rc, out = _status(cfg, capsys)
        lock = expand(initialised.state_paths.lock)
        words = cli._unread_words(
            PermissionError(errno.EACCES, "Permission denied", str(lock)), config=initialised
        )
        nameless = cli._unread_words(PermissionError(errno.EACCES, "Permission denied"), config=initialised)
    finally:
        target.chmod(mode)
    (line,) = [ln for ln in out if ln.startswith("status: cannot read the state: ")]
    what = "a file" if shut == "manifest" else "the state folder"
    # a shut folder names its one FAIL, state_dir's at 0000 here (B13 round 27 P122); a file keeps the lines
    why = "the state_dir lines say why" if shut == "manifest" else "the state_dir [FAIL] line says why"
    want = f"{what} cannot be opened: Permission denied; {why}"
    assert line == f"status: cannot read the state: {want}", line
    if shut != "manifest":  # the lock, a file, refused because of the folder
        assert words == want, words
        # an error that names no path is no proof the folder refused it (lane B's reviewer)
        assert nameless.startswith("a file cannot be opened"), nameless


@pytest.mark.parametrize("layout", ["manifest is a folder", "state folder is a file"])
def test_a_manifest_path_that_is_no_access_matter_gets_no_access_fix(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str], layout: str
) -> None:
    """B13 round 20 X49: W65 gave every OSError from opening the manifest the access fix ("owner and mode 600;
    the file itself is not damaged"), a folder where the file belongs (EISDIR) and a file where its folder
    belongs (EEXIST) included. Those stay one line with no traceback, and name no owner or mode."""
    from agentsync import manifest as manifest_mod  # noqa: PLC0415

    cfg = str(initialised.config_path)
    db = initialised.state_paths.db
    if layout == "manifest is a folder":
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
        db.rename(db.with_name("kept.sqlite"))
        for side in db.parent.glob(db.name + "-*"):
            side.unlink()
        db.mkdir()
        capsys.readouterr()
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        err = capsys.readouterr().err
        assert "Traceback" not in err and "IsADirectoryError" not in err, err
        (line,) = [ln for ln in err.splitlines() if ln.startswith("error: ")]
        # B13 round 22 Z51: the words and fix of the line that FAILs it, state_dir.manifest's, the person's
        want = f"error: state: {db} is a folder, not the state file (fix: {doctor.MANIFEST_FIX})"
        assert line == want, line
        assert cli._ACCESS_FIX not in err, err
        target = db
    else:  # a sync's lock opens the state folder first; the manifest's own open is what this range covers
        folder = tmp_path / "x49-state"
        folder.write_text("not a folder\n", encoding="utf-8")
        target = folder / "manifest.sqlite"
    with pytest.raises(ManifestPathError) as raised:
        manifest_mod._connect(target)
    assert not isinstance(raised.value, ManifestOpenError)
    assert raised.value.errno in (errno.EISDIR, errno.EEXIST, errno.ENOTDIR), raised.value.errno


def test_a_folder_where_the_manifest_belongs_fails_status(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 21 Y47: manifest.sqlite as a 0700 folder made every sync exit 1 (``cannot be opened: Is a
    directory``) while status read ``[ok] state_dir.files — manifest.sqlite (0700): this account's alone``,
    exited 0 and printed no NEXT. state_dir.manifest FAILs it, with the person's fix, before its owner and
    mode are read, so status exits 1 and its NEXT names that line."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = expand(initialised.state_paths.db)
    db.rename(db.with_name("kept.sqlite"))
    for side in db.parent.glob(db.name + "-*"):
        side.unlink()
    db.mkdir(mode=0o700)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED, out
    (fail,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert f"{db} is a folder, not the state file" in fail and fail.endswith(f"(fix: {doctor.MANIFEST_FIX})")
    assert not any(ln.startswith("[ok  ] state_dir.files ") and "manifest.sqlite" in ln for ln in out), out
    assert out[0].startswith("NEXT: the state_dir.manifest check failed"), out[0]
    named = {r.name: r for r in doctor.run_checks(initialised)}
    assert doctor.is_persons_fix(named["state_dir.manifest"].fix)


def test_a_state_path_that_is_not_where_or_what_it_should_be_names_its_line_fix_and_next(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 22 Z51: with a folder where manifest.sqlite belongs, status FAILed state_dir.manifest, but
    its ``cannot read the state`` line pointed nowhere, and sync, poll and curate printed ``error: <db> cannot
    be opened: Is a directory`` with no fix and no NEXT; with a file where the state folder belongs, a sync's
    lock ended on a raw FileExistsError traceback. The pointer, the words, the fix and the NEXT follow the
    path and errno refused: the line that FAILs it; a full disk (ENOSPC), which no line FAILs, gets none of
    them."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = expand(initialised.state_paths.db)
    db.rename(db.with_name("kept.sqlite"))
    for side in db.parent.glob(db.name + "-*"):
        side.unlink()
    db.mkdir(mode=0o700)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    # B13 round 24 B11: the person's words, as for a file where the state folder belongs, not the system's
    assert (
        "status: cannot read the state: the state file is not a file; the state_dir.manifest line says why"
    ) in out, out
    assert not any("Is a directory" in ln for ln in out), out
    for argv in (["sync"], ["sync", "--mode", "poll"], ["curate"]):
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
        said = capsys.readouterr()
        assert "Traceback" not in said.err, said.err
        (line,) = [ln for ln in said.err.splitlines() if ln.startswith("error: ")]
        want = f"error: state: {db} is a folder, not the state file (fix: {doctor.MANIFEST_FIX})"
        assert line == want and "cannot be opened" not in line, line
        nexts = [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")]
        # B13 round 25 D44: curate gets the command's NEXT as well (it printed none); a poll none
        want_next = {"sync": cli.STATE_MISPLACED_STEP, "curate": cli.STATE_MISPLACED_COMMAND_STEP}
        assert nexts == ([f"NEXT: {want_next[argv[0]]}"] if argv != ["sync", "--mode", "poll"] else []), nexts
        assert "cannot open" not in cli.STATE_MISPLACED_STEP
    # a full disk: no line FAILs it, so no pointer, no fix and no NEXT
    full = ManifestPathError(
        f"{db} cannot be opened: No space left on device", errno.ENOSPC, "No space left on device"
    )
    full.__cause__ = OSError(errno.ENOSPC, "No space left on device", str(db))
    assert cli._unread_words(full, config=initialised) == "a file cannot be opened: No space left on device"
    monkeypatch.setattr(cli, "_cmd_sync", lambda args: (_ for _ in ()).throw(full))
    db.rmdir()
    db.with_name("kept.sqlite").rename(db)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    said = capsys.readouterr()
    assert said.err.strip() == f"error: {full}" and "NEXT: " not in said.out, said
    monkeypatch.undo()
    # a file where the state folder belongs: state_dir's fix, never the lock's traceback
    root = expand(initialised.state_paths.root)
    root.rename(root.with_name("kept-state"))
    root.write_text("not a folder\n", encoding="utf-8")
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        said = capsys.readouterr()
    finally:
        root.unlink()
        root.with_name("kept-state").rename(root)
    assert "Traceback" not in said.err and "FileExistsError" not in said.err, said.err
    (line,) = [ln for ln in said.err.splitlines() if ln.startswith("error: ")]
    moved = f"the person moves {doctor._shell_path(root)} aside, keeping a copy"  # round 23 ruling 4
    assert line == f"error: state: {root} is a file, not a folder (fix: {moved})", line
    assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")] == [
        f"NEXT: {cli.STATE_MISPLACED_STEP}"
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
@pytest.mark.parametrize(
    "state", ["manifest folder", "state folder file", "state folder 0000", "readable", "lost manifest"]
)
def test_status_keeps_the_baseline_wait_when_it_cannot_read_the_state(
    initialised: Config, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    """B13 round 25 D11, D29 (one defect): with the baseline questions a draft, a folder where the manifest
    belongs, a file where the state folder belongs or a state folder this account cannot search dropped
    status's WAITING ON YOU line (the loop built it only after its first state read), while the loop's line
    still said "baseline draft"; the setup report's Loop line lost it with it. The wait reads the docs repo
    alone: it follows the NEXT, once; a readable state with a FAIL prints it once too."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    root, db = expand(sp.root), expand(sp.db)
    evals = expand(initialised.docs_repo) / "_eval"
    evals.mkdir(exist_ok=True)
    for name in ("questions.md", "answers.md"):
        (evals / name).write_text("---\nstatus: draft\n---\n", encoding="utf-8")
        (evals / name).chmod(0o600)
    (want,) = loop.docs_waits(initialised)
    if state == "manifest folder":
        for name in ("", "-wal", "-shm"):
            db.with_name(db.name + name).unlink(missing_ok=True)
        db.mkdir(mode=0o700)
    elif state == "state folder file":
        root.rename(root.with_name(root.name + ".kept"))
        root.write_text("not a folder\n", encoding="utf-8")
    elif state == "state folder 0000":
        root.chmod(0)
    elif state == "lost manifest":  # the loop reads past it: the FAIL leads, the loop's own waits stay (D43)
        for name in ("", "-wal", "-shm"):
            db.with_name(db.name + name).unlink(missing_ok=True)
    else:
        (evals / "answers.md").chmod(0o644)  # a FAIL (docs_repo.permissions) over a state that reads
    try:
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
    finally:
        if state == "state folder 0000":
            root.chmod(0o700)
    assert rc == cli.EXIT_FAILED, out
    assert out[0].startswith("NEXT: "), out
    waits = [ln for ln in out if ln.startswith("WAITING ON YOU: ")]
    assert waits == [loop.WAIT_PREFIX + want], out
    if state != "readable":
        assert out[1] == loop.WAIT_PREFIX + want, out


def test_the_reports_loop_keeps_the_baseline_wait_when_a_busy_state_has_no_fail(
    initialised: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 26 E44: with the loop state busy (an OperationalError, no FAIL to name) and the baseline
    questions a draft, the report's Loop hook fell back to nothing and its Loop line dropped the baseline wait
    status prints. The wait reads the docs repo alone, so the hook still gives it, and no NEXT of its own."""
    _synced(initialised)
    evals = expand(initialised.docs_repo) / "_eval"
    evals.mkdir(exist_ok=True)
    for name in ("questions.md", "answers.md"):
        (evals / name).write_text("---\nstatus: draft\n---\n", encoding="utf-8")
        (evals / name).chmod(0o600)
    (want,) = loop.docs_waits(initialised)

    def busy(*_: object, **__: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(loop, "next_step", busy)
    monkeypatch.setattr(loop, "next_lines", busy)
    assert cli._report_hooks().loop_next(initialised) == [loop.WAIT_PREFIX + want]


@pytest.mark.parametrize("where", ["the state folder", "a folder above it"])
def test_a_file_where_the_state_folder_or_a_folder_above_it_belongs_is_one_fail_the_persons(
    initialised: Config, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    """B13 round 23 A7, A22, A33, A58 (round 23 ruling 4): a file where the state folder belongs gave status a
    state_dir FAIL whose ``move <root> aside`` was read as the agent's, a heartbeat FAIL with a generic
    "report it", a governance "check crashed: GovernanceError ... [Errno 20]" and a "cannot read the state:
    GovernanceError" summary; a file where ``~/Library/Application Support`` belongs gave state_dir itself the
    generic fix. It is one FAIL now, state_dir's, naming the first path that is not a folder with the person's
    move aside, and every check that reads the state folder says it was not checked."""
    cfg = _synced(initialised)
    capsys.readouterr()
    root = expand(initialised.state_paths.root)
    that = root if where == "the state folder" else root.parent
    that.rename(that.with_name(that.name + ".kept"))
    that.write_text("Contoso\n", encoding="utf-8")
    try:
        rc, out = _status(cfg, capsys)
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        said = capsys.readouterr()
    finally:
        that.unlink()
        that.with_name(that.name + ".kept").rename(that)
    moved = f"(fix: the person moves {doctor._shell_path(that)} aside, keeping a copy)"
    text = "\n".join(out)
    assert rc == cli.EXIT_FAILED and [ln for ln in out if ln.startswith("[FAIL] ")] == [
        ln for ln in out if ln.startswith("[FAIL] state_dir ")
    ], text
    (fail,) = [ln for ln in out if ln.startswith("[FAIL] ")]
    assert f"{that} is a file, not a folder" in fail and fail.endswith(moved), fail
    for name in (
        "lock",
        "heartbeat",
        "governance.hold",
        "governance.purge_queue",
        "config.vanished_sources",
        "last_run.cycle",
        "last_run.land_gate",
    ):
        (line,) = [ln for ln in out if ln.startswith(f"[info] {name} ")]
        assert line.endswith(f"— {doctor.STATE_FOLDER_NOT_A_FOLDER}"), line
    for words in ("report it", "check crashed", "GovernanceError", "Errno", "cannot look inside"):
        assert words not in text, (words, text)
    assert (
        "status: cannot read the state: the state folder is not a folder; the state_dir line says why" in out
    )
    (step,) = [ln for ln in out if ln.startswith("NEXT: ")]
    assert step.startswith("NEXT: the state_dir check failed: ") and "not a step for the agent" in step, step
    (line,) = [ln for ln in said.err.splitlines() if ln.startswith("error: ")]
    assert line.endswith(moved) and "report it" not in said.err, said.err
    assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")] == [
        f"NEXT: {cli.STATE_MISPLACED_STEP}"
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
def test_a_state_folder_this_account_cannot_look_inside_is_one_line_with_the_folders_fix(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 20 X73: with the state folder at mode 0000, status gave generic "could not read ... report
    it" FAILs and a governance crash, and sync, poll and curate ended on raw PermissionError tracebacks (the
    manifest's lstat, the lock's open, curate's look for the manifest): W65's guard is in the manifest's
    open, which none reached. Status FAILs the folder's mode with its ``chmod 700``; the commands say one
    ``error: state:`` line with the same fix and exit 1."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    root = initialised.state_paths.root
    fix = f"chmod 700 {doctor._shell_path(root)}"
    root.chmod(0)
    try:
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
        fails = [ln for ln in out if ln.startswith("[FAIL] ")]
        assert rc == cli.EXIT_FAILED, out
        assert fails and fails[0].startswith("[FAIL] state_dir ") and fails[0].endswith(f"(fix: {fix})"), (
            fails
        )
        assert not any("check crashed" in ln for ln in out), out
        stopped = [
            ln for ln in fails if "could not read" in ln and not re.match(r"\[FAIL\] (logs|permissions) ", ln)
        ]
        assert stopped == [], stopped
        assert any(
            ln.startswith("[info] governance.hold ") and doctor.STATE_FOLDER_UNCHECKED in ln for ln in out
        )
        for argv in (["sync"], ["sync", "--mode", "poll"], ["curate"]):
            capsys.readouterr()
            assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
            err = capsys.readouterr().err
            assert "Traceback" not in err and "PermissionError" not in err, (argv, err)
            (line,) = [ln for ln in err.splitlines() if ln.startswith("error: ")]
            # B13 round 22 Z15: a path in it says the folder refused it; the folder itself needs no word
            assert line.startswith("error: state: ") and line.endswith(
                (
                    f"cannot be opened: Permission denied: its folder refuses this account (fix: {fix})",
                    f"{root} cannot be opened: Permission denied (fix: {fix})",
                )
            ), (argv, line)
    finally:
        root.chmod(0o700)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
def test_a_config_hold_shows_over_a_state_folder_status_cannot_open(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 21 Y44: with the state folder shut, status printed only governance.hold's not-checked line,
    hiding a legal hold sources.toml sets, which needs no state file; so did holds.json at 0000. The config
    hold is shown first either way, and only the state holds are not checked (or FAIL)."""
    cfg = str(initialised.config_path)
    path = initialised.config_path
    text = '\n[governance]\nhold = true\nhold_reason = "Contoso matter 7"\nhold_owner = "Contoso legal"\n'
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    root = expand(initialised.state_paths.root)
    shown = "[ok  ] governance.hold "
    held = "hold all (config): Contoso matter 7"
    _rc, out = _status(cfg, capsys)
    assert [ln for ln in out if ln.startswith(shown) and held in ln], out
    root.chmod(0)
    try:
        _rc, out = _status(cfg, capsys)
    finally:
        root.chmod(0o700)
    holds = [ln for ln in out if ln.startswith(("[ok  ] governance.hold ", "[info] governance.hold "))]
    assert len(holds) == 2 and held in holds[0] and holds[0].startswith(shown), holds
    assert holds[1].startswith("[info] governance.hold ") and doctor.STATE_FOLDER_UNCHECKED in holds[1], holds
    state = governance._holds_file(root)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text('{"holds": []}\n', encoding="utf-8")
    state.chmod(0)
    try:
        _rc, out = _status(cfg, capsys)
    finally:
        state.chmod(0o600)
    assert [ln for ln in out if ln.startswith(shown) and held in ln], out
    assert [ln for ln in out if ln.startswith("[FAIL] governance.hold ")], out


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
def test_a_folder_above_the_state_folder_that_refuses_a_search_is_one_fail_the_persons(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 22 Z3, Z9, Z26, Z34, Z46, Z60, Z73, one defect built once: with ~/Library/Application
    Support at 0000, ``Path.exists`` and ``is_dir`` raise PermissionError on Python 3.11, so disk
    (``_nearest_existing``) and governance (the Time Machine check's backups lookup) each gave a generic
    "could not read ... report it" FAIL, read as the agent's, which took status's NEXT from state_dir's, the
    person's; governance's crash hid the config hold and governance.remote too. One FAIL is left, state_dir's,
    and the NEXT names it as the person's; disk is measured at the folder that refuses, and governance is
    still judged."""
    if sys.platform == "darwin":
        monkeypatch.setenv("AGENTSYNC_TM_EXCLUDE", "1")  # every test sets 0; a Mac runs it (Z46)
    cfg = str(initialised.config_path)
    path = initialised.config_path
    text = '\n[governance]\nhold = true\nhold_reason = "Contoso matter 7"\nhold_owner = "Contoso legal"\n'
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    root = expand(initialised.state_paths.root)
    above = root.parent
    assert root.is_relative_to(Path.home()) and above != Path.home(), root
    capsys.readouterr()
    above.chmod(0)
    try:
        rc, out = _status(cfg, capsys)
        named = {r.name: r for r in doctor.run_checks(initialised)}
    finally:
        above.chmod(0o700)
    fails = [ln for ln in out if ln.startswith("[FAIL] ")]
    assert rc == cli.EXIT_FAILED and len(fails) == 1, fails
    assert re.match(r"\[FAIL\] state_dir +— cannot reach ", fails[0]), fails
    assert f"{root}: Permission denied (fix: the person " in fails[0], fails
    assert out[0].startswith(
        "NEXT: the state_dir check failed: its fix on the [FAIL] line below is the person's"
    )
    assert not any("could not read" in ln or "report it" in ln for ln in out), out
    for disk in ("disk.state", "disk.docs"):
        assert named[disk].ok, named[disk]
    assert named["disk.state"].detail.endswith(f" free at {above}"), named["disk.state"]
    assert [ln for ln in out if ln.startswith("[ok  ] governance.remote ")], out
    assert [ln for ln in out if ln.startswith("[ok  ] governance.hold ") and "Contoso matter 7" in ln], out
    if sys.platform == "darwin":
        assert [
            ln
            for ln in out
            if ln.startswith("[info] governance.time_machine ") and doctor.STATE_FOLDER_UNCHECKED in ln
        ], out
    # the state folder itself at 0000 (its parent searchable) is still measured there, as before
    root.chmod(0)
    try:
        named = {r.name: r for r in doctor.run_checks(initialised)}
    finally:
        root.chmod(0o700)
    assert named["disk.state"].ok and named["disk.state"].detail.endswith(f" free at {root}"), named[
        "disk.state"
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
def test_library_refusing_a_search_or_a_linked_state_folder_is_still_one_fail_the_persons(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 22 ruling 2, lane B's reviewer: with ~/Library at 0000, the default cache and log folders
    beside the state folder are behind the same refusing folder, and the permissions and logs checks gave
    generic "report it" FAILs that took status's NEXT; they say not checked. And a state folder that is a
    symlink: the parent fix and the disk check read through the link, to the folder that refuses."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    root = expand(initialised.state_paths.root)
    library = Path.home() / "Library"
    assert root.is_relative_to(library), root
    capsys.readouterr()
    library.chmod(0)
    try:
        rc, out = _status(cfg, capsys)
    finally:
        library.chmod(0o700)
    fails = [ln for ln in out if ln.startswith("[FAIL] ")]
    assert rc == cli.EXIT_FAILED and len(fails) == 1 and re.match(r"\[FAIL\] state_dir +— ", fails[0]), fails
    assert out[0].startswith(
        "NEXT: the state_dir check failed: its fix on the [FAIL] line below is the person's"
    )
    assert not any("could not read" in ln or "report it" in ln for ln in out), out
    # a state folder that links to another folder whose parent refuses a search
    vol = tmp_path / "vol"
    vol.mkdir()
    root.rename(vol / "agentsync")
    root.symlink_to(vol / "agentsync")
    vol.chmod(0)
    try:
        fix = doctor.state_folder_fix(root)
        named = {r.name: r for r in doctor._check_disk(initialised)}
    finally:
        vol.chmod(0o700)
        root.unlink()
        (vol / "agentsync").rename(root)
    assert f"search access to {doctor._prose_path(vol)}, a folder above" in fix, fix
    assert named["disk.state"].detail.endswith(f" free at {vol}"), named["disk.state"]


@pytest.mark.parametrize("where", ["the state folder", "a folder above it"])
def test_disk_state_over_a_file_where_a_folder_belongs_names_the_folder_that_holds_it(
    initialised: Config, where: str
) -> None:
    """B13 round 24 B28: with a file where the state folder (or a folder above it) belongs, disk.state said
    "<free> free at <that file>", beside a state_dir FAIL calling the same path a file, not a folder. It stays
    measured (round 23 ruling 4; the same volume) and names the folder that holds the file."""
    root = expand(initialised.state_paths.root)
    if root.exists():
        root.rename(root.with_name(root.name + ".kept"))
    file = root if where == "the state folder" else root.parent
    if where == "a folder above it":
        file.rename(file.with_name(file.name + ".kept"))
    file.write_text("not a folder\n", encoding="utf-8")
    disk = {r.name: r for r in doctor._check_disk(initialised)}["disk.state"]
    assert disk.ok, disk
    assert f" free at {file.parent}, the folder that holds {file}, which is not a folder (see state_dir)" in (
        disk.detail
    ), disk.detail
    assert not disk.detail.endswith(str(file)), disk.detail


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
def test_two_sources_over_a_shut_state_folder_give_status_one_fail(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 21 Y11, Y26: X73's status test had one source, so the second, generic FAIL that
    ``sources.shared_content`` gave over a shut state folder (``could not read <db> ... report it``) never
    showed. With two sources status says it is not checked, and the only state FAIL is state_dir's."""
    cfg = str(initialised.config_path)
    second = tmp_path / "contoso-b"
    second.mkdir()
    (second / "notes.txt").write_text("Contoso notes\n", encoding="utf-8")
    assert cli.main(["add-source", str(second), "--config", cfg]) == cli.EXIT_OK
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    root = initialised.state_paths.root
    root.chmod(0)
    try:
        capsys.readouterr()
        _rc, out = _status(cfg, capsys)
    finally:
        root.chmod(0o700)
    assert not any(ln.startswith("[FAIL] sources.shared_content ") for ln in out), out
    (shared,) = [ln for ln in out if ln.startswith("[info] sources.shared_content ")]
    assert doctor.STATE_FOLDER_UNCHECKED in shared, shared
    fails = [
        ln for ln in out if ln.startswith("[FAIL] ") and not re.match(r"\[FAIL\] (logs|permissions) ", ln)
    ]
    assert not any("could not read" in ln for ln in fails), fails


def test_a_permission_error_outside_the_state_folder_keeps_its_traceback(
    initialised: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other side of X73: only a path in the state folder is the state's one line; any other
    PermissionError is no state of agentsync's and keeps its traceback."""
    root = tmp_path / "state"
    assert cli._in_folder(str(root / "manifest.sqlite"), root) == root / "manifest.sqlite"
    assert cli._in_folder(str(root), root) == root
    assert cli._in_folder(str(tmp_path / "elsewhere"), root) is None
    assert cli._in_folder(None, root) is None
    elsewhere = PermissionError(errno.EACCES, "Permission denied", str(tmp_path / "elsewhere"))

    def refused(*_a: object, **_k: object) -> list[str]:
        raise elsewhere

    monkeypatch.setattr(cli, "_status_lines", refused)
    monkeypatch.setattr(cli, "_build_status", refused)
    monkeypatch.setenv("__AGENTSYNC_RAISE", "1")  # C-3: else main's bug report, exit 1
    with pytest.raises(PermissionError):
        cli.main(["status", "--config", str(initialised.config_path)])


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_file_in_the_state_folder_this_account_cannot_open_gets_its_own_fix(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """X73's reviewer: the PermissionError arm gave the folder's ACL fix ("its owner and mode are right") for
    a refused file in a healthy folder, a lock at 0000. The fix names what refused it: ``chmod 600`` on the
    file. And holds.json at 0000 crashed the whole governance check and ended a sync on a Python-style
    "[Errno 13]" line: it FAILs governance.hold with the same fix, and the sync says one ``error: state:``
    line."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    lock = expand(initialised.state_paths.lock)
    holds = governance._holds_file(expand(initialised.state_paths.root))
    holds.parent.mkdir(parents=True, exist_ok=True)
    holds.write_text('{"holds": []}\n', encoding="utf-8")  # "[]" is no hold list (B13 round 28 I90)
    for target, argv in ((lock, ["sync"]), (holds, ["hold", "--list"])):
        target.chmod(0)
        try:
            capsys.readouterr()
            assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, target
            err = capsys.readouterr().err
            assert "Traceback" not in err and "[Errno" not in err, err
            (line,) = [ln for ln in err.splitlines() if ln.startswith("error: ")]
            fix = f"(fix: chmod 600 {doctor._shell_path(target)})"
            assert line.endswith(f"cannot be opened: Permission denied {fix}"), line
            if target == holds:
                rc, out = _status(cfg, capsys)
                assert rc == cli.EXIT_FAILED and not any("check crashed" in ln for ln in out), out
                (hold,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
                assert hold.endswith(fix), hold
        finally:
            target.chmod(0o600)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize("mode", [0o000, 0o400])
def test_an_audit_trail_this_account_cannot_append_to_stops_a_hold_and_its_release_and_status_fails_it(
    initialised: Config, capsys: pytest.CaptureFixture[str], mode: int
) -> None:
    """B13 round 23 A79: audit.jsonl at 0000 (or 0400): ``hold all`` and ``hold all --release`` exited 1 yet
    took effect, holds.json written first and the audit line refused, so a release removed protection with
    no record; and no status check read the file, so status said 0 FAIL. The audit trail is opened first now:
    a refused one changes nothing, and status FAILs governance.audit with the agent's chmod, which the report
    files as the agent's, not as unexpected."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    holds, audit = governance._holds_file(root), governance.audit_path(root)
    owner = ["--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(["hold", "source", "--reason", "matter 7", *owner]) == cli.EXIT_OK
    before = (holds.read_bytes(), audit.read_bytes())
    fix = f"(fix: chmod 600 {doctor._shell_path(audit)})"
    audit.chmod(mode)
    try:
        for argv in (["hold", "all", "--reason", "matter 8"], ["hold", "source", "--release"]):
            capsys.readouterr()
            assert cli.main([*argv, *owner]) == cli.EXIT_FAILED, argv
            err = capsys.readouterr().err
            (line,) = [ln for ln in err.splitlines() if ln.startswith("error: ")]
            assert line.endswith(f"audit.jsonl cannot be opened: Permission denied {fix}"), line
            assert holds.read_bytes() == before[0], argv  # nothing changed
        rc, out = _status(cfg, capsys)
        assert rc == cli.EXIT_FAILED, out
        (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.audit ")]
        assert failed.endswith(fix), failed
        assert setup_report._refused_files(initialised).get("governance.audit") == setup_report._AGENTS
    finally:
        audit.chmod(0o600)
    assert audit.read_bytes() == before[1]
    rc, out = _status(cfg, capsys)
    assert not any("governance.audit" in ln for ln in out), out
    assert cli.main(["hold", "source", "--release", *owner]) == cli.EXIT_OK
    assert governance.state_holds(root) == ()


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a folder of any mode")
@pytest.mark.parametrize("mode", [0o500, 0o100, 0o000])
def test_a_governance_folder_this_account_cannot_write_into_fails_status_with_its_chmod(
    initialised: Config, capsys: pytest.CaptureFixture[str], mode: int
) -> None:
    """B13 round 24 B61: governance/ at 0500 refused ``hold all`` and ``hold source --release`` (their temp
    file), while status read holds.json there and passed with 0 FAIL. Status FAILs governance.hold with the
    folder's chmod 700, keeps the holds it can read, and the report files it as the agent's; a fixed folder
    and a missing one say nothing."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    gov = governance.governance_dir(root)
    owner = ["--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(["hold", "source", "--reason", "matter 7", *owner]) == cli.EXIT_OK
    fix = f"(fix: chmod 700 {doctor._shell_path(Path(os.path.realpath(gov)))})"
    gov.chmod(mode)
    try:
        capsys.readouterr()
        assert cli.main(["hold", "all", "--reason", "matter 8", *owner]) == cli.EXIT_FAILED
        rc, out = _status(cfg, capsys)
        whose = setup_report._refused_files(initialised).get("governance.hold")
    finally:
        gov.chmod(0o700)
    assert rc == cli.EXIT_FAILED, out
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]  # its fix said once
    assert failed.endswith(fix), failed
    assert "refuses this account a write" in failed or mode == 0o000, failed
    if mode == 0o500:  # the holds in force stay visible: a 0500 folder still reads
        assert any(ln.startswith("[ok  ] governance.hold ") and "matter 7" in ln for ln in out), out
    assert whose == setup_report._AGENTS, whose
    rc, out = _status(cfg, capsys)
    assert not any(ln.startswith("[FAIL] governance.hold ") for ln in out), out
    assert cli.main(["hold", "source", "--release", *owner]) == cli.EXIT_OK
    for p in sorted(gov.iterdir()):
        p.unlink()
    gov.rmdir()
    rc, out = _status(cfg, capsys)
    assert not any(ln.startswith("[FAIL] governance.") for ln in out), out


@pytest.mark.parametrize("sticky", [False, True])
def test_another_accounts_governance_folder_this_account_can_write_passes_unless_sticky(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, sticky: bool
) -> None:
    """B13 round 25 D45: governance.hold FAILed "refuses this account a write" with the person's sudo chown
    for another account's governance/ folder this account can write (0777), where a hold works. Keyed on what
    a hold does: a writable folder passes whoever owns it; a sticky one over another account's holds.json,
    which no rename replaces, FAILs in its own words."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    gov = governance.governance_dir(root)
    owner = ["--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(["hold", "source", "--reason", "matter 7", *owner]) == cli.EXIT_OK
    queue = governance._queue_file(root)
    if not queue.exists():
        queue.write_text("{}\n", encoding="utf-8")
    gov.chmod(0o1777 if sticky else 0o777)
    try:
        me = os.getuid()
        with monkeypatch.context() as other:  # this account is another one: the files are not its own
            other.setattr(cli.os, "getuid", lambda: me + 1)
            checks = cli._governance_folder_checks(initialised)
            refused = setup_report._refused_files(initialised)
            whose = refused.get("governance.hold")
            queued = refused.get("governance.purge_queue")
        if not sticky:
            assert cli.main(["hold", "all", "--reason", "matter 8", *owner]) == cli.EXIT_OK
    finally:
        gov.chmod(0o700)
    capsys.readouterr()
    if sticky:
        (fail,) = checks
        holds = governance._holds_file(root).name
        assert (
            fail.detail
            == f"{gov} is a sticky folder and {holds} is another account's: a hold cannot replace it"
        )
        assert fail.fix is not None and doctor.is_persons_fix(fail.fix) and whose is not None, (fail, whose)
    else:
        assert checks == [] and whose is None and queued is None, (checks, whose, queued)
    # a sticky folder this account owns: its owner replaces any file in it, another account's included
    gov.chmod(0o1777)
    try:
        with monkeypatch.context() as other:
            other.setattr(governance, "_holds_file", lambda _root: Path("/etc/hosts"))  # root's file
            assert governance.sticky_blocker(root) is None
            other.setattr(governance.os, "getuid", lambda: Path("/etc/hosts").stat().st_uid + 1)
            assert governance.sticky_blocker(root) is not None  # another account's sticky folder
    finally:
        gov.chmod(0o700)


def test_a_fifo_where_the_audit_trail_belongs_fails_status_and_stops_a_hold_without_a_hang(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 24 B63: a fifo at governance/audit.jsonl hung status (A79's write-only open waits for a
    reader that never comes), and ``hold`` with it. Status FAILs governance.audit with the words and the
    person's fix state_dir.files gives a state file that is not a file; a hold stops at once with one error
    line and changes nothing."""
    import signal  # noqa: PLC0415

    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    audit = governance.audit_path(root)
    audit.parent.mkdir(parents=True, exist_ok=True)
    audit.unlink(missing_ok=True)
    os.mkfifo(audit)

    def hung(*_: object) -> None:
        raise TimeoutError("hung on the fifo")

    old = signal.signal(signal.SIGALRM, hung)
    signal.alarm(20)
    try:
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
        held = cli.main(["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg])
        err = capsys.readouterr().err
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert rc == cli.EXIT_FAILED, out
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.audit ")]
    moved = f"(fix: the person moves {doctor._shell_path(audit)} aside, keeping a copy)"
    assert f"{audit} is a fifo, not a file: the audit trail belongs there {moved}" in failed, failed
    assert held == cli.EXIT_FAILED
    (line,) = [ln for ln in err.splitlines() if ln.startswith("error: ")]
    # status's (D41), as every state file that is not a file is said (B13 round 26 E18, E43; ruling 13)
    assert line == f"error: state: {audit} is a fifo, not a file: the audit trail belongs there {moved}", line
    assert governance.state_holds(root) == ()
    audit.unlink()


@pytest.mark.parametrize("what", ["a socket", "a folder", "a symlink loop", "a symlink to a folder"])
def test_anything_not_a_file_at_the_audit_trail_stops_a_hold_with_statuss_line_not_a_traceback(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """B13 round 25 D41: B63 refused only the fifo's ENXIO, so a folder (EISDIR) or a socket (EOPNOTSUPP) at
    governance/audit.jsonl ended ``hold`` and its release on a traceback. Each is refused, before holds.json
    changes, with the line status's governance.audit FAIL gives, word for word."""
    import socket  # noqa: PLC0415

    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    audit = governance.audit_path(root)
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    held = governance.state_holds(root)
    audit.unlink()
    sock = None
    if what == "a socket":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        here = Path.cwd()
        os.chdir(audit.parent)  # a tmp path is longer than AF_UNIX takes
        try:
            sock.bind(audit.name)
        finally:
            os.chdir(here)
    elif what == "a folder":
        audit.mkdir()
    elif what == "a symlink loop":
        audit.symlink_to(audit)
    else:
        (root / "elsewhere").mkdir()
        audit.symlink_to(root / "elsewhere")
    try:
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
        (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.audit ")]
        released = cli.main(["hold", "all", "--release", "--owner", "Contoso Legal", "--config", cfg])
        err = capsys.readouterr().err
    finally:
        if sock is not None:
            sock.close()
    moved = f"(fix: the person moves {doctor._shell_path(audit)} aside, keeping a copy)"
    words = f"{audit} is {what}, not a file: the audit trail belongs there {moved}"
    assert rc == cli.EXIT_FAILED and failed.endswith(f" — {words}"), failed
    assert released == cli.EXIT_FAILED and err.splitlines() == [f"error: state: {words}"], err
    assert governance.state_holds(root) == held  # nothing changed
    # the list reads holds.json alone: a broken audit trail never hides the holds (B13 round 26 E43)
    assert cli.main(["hold", "--list", "--config", cfg]) == cli.EXIT_OK
    assert "1 active hold" in capsys.readouterr().out


def test_a_link_to_a_file_at_the_audit_trail_still_appends(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 25 D41's verifier: a symlink at audit.jsonl to a regular file works, and status passes it;
    refusing it would be a regression."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    audit = governance.audit_path(root)
    audit.parent.mkdir(parents=True, exist_ok=True)
    real = root / "audit-real.jsonl"
    real.write_text("", encoding="utf-8")
    real.chmod(0o600)
    audit.unlink(missing_ok=True)
    audit.symlink_to(real)
    assert cli.main(["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]) == 0
    assert real.read_text(encoding="utf-8").count("\n") >= 1
    capsys.readouterr()


@pytest.mark.parametrize("where", ["heartbeat", "lock", "holds", "heartbeat, no manifest", "lock holder"])
def test_a_fifo_at_a_state_file_status_reads_never_hangs_it(
    initialised: Config, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    """B13 round 25 D46: B63 hardened only the audit trail; a fifo at heartbeat.json (read by manifest_lost
    with no manifest, by read_heartbeat with one), at the lock (is_held's probe) or at governance/holds.json
    hung status on a plain blocking open, and inside the lock every later sync. Status returns, and a
    completed pass writes a regular heartbeat.json over the fifo."""
    import signal  # noqa: PLC0415

    cfg = _synced(initialised)
    sp = initialised.state_paths
    root = expand(sp.root)
    target = {
        "heartbeat": expand(sp.heartbeat),
        "heartbeat, no manifest": expand(sp.heartbeat),
        "lock": expand(sp.lock),
        "holds": governance._holds_file(root),
        "lock holder": lock_mod._holder_path(expand(sp.lock)),
    }[where]
    if where == "heartbeat, no manifest":
        db = expand(sp.db)
        for name in ("", "-wal", "-shm"):
            db.with_name(db.name + name).unlink(missing_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    os.mkfifo(target)

    def hung(*_: object) -> None:
        raise TimeoutError(f"hung on the fifo at {where}")

    old = signal.signal(signal.SIGALRM, hung)
    signal.alarm(30)
    try:
        capsys.readouterr()
        rc = cli.main(["status", "--config", cfg])
        capsys.readouterr()
        if where == "heartbeat":
            with pytest.raises(ValueError, match="not a regular file"):
                read_heartbeat(target)
            write_heartbeat(
                target,
                "contoso",
                run_id=9,
                pass_kind=None,
                enumeration_complete=True,
                ok=True,
                auth_state="ok",
                now_iso="2026-10-23T00:00:00Z",
            )
            assert stat.S_ISREG(target.lstat().st_mode) and read_heartbeat(target)["contoso"]["run_id"] == 9
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert rc in (cli.EXIT_OK, cli.EXIT_FAILED, cli.EXIT_STATE), rc
    target.unlink(missing_ok=True)


def _make_not_a_file(path: Path, what: str) -> Any:
    """Put ``what`` (status's words for it) at ``path``; a socket's object, to close, or None."""
    import socket  # noqa: PLC0415

    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    if what == "a folder":
        path.mkdir()
    elif what == "a fifo":
        os.mkfifo(path)
    elif what == "a socket":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        here = Path.cwd()
        os.chdir(path.parent)  # a tmp path is longer than AF_UNIX takes
        try:
            sock.bind(path.name)
        finally:
            os.chdir(here)
        return sock
    elif what == "a symlink to nothing":
        path.symlink_to(path.parent / "gone" / path.name)
    elif what == "a symlink to a file":
        real = path.with_name(path.name + ".real")
        real.write_text("", encoding="utf-8")
        path.symlink_to(real)
    elif what == "a symlink loop":
        path.symlink_to(path)
    elif what == "a link through a file":
        afile = path.parent / "afile"
        afile.write_text("", encoding="utf-8")
        path.symlink_to(afile / path.name)
    else:
        raise AssertionError(what)
    return None


@pytest.mark.parametrize(
    ("where", "what"),
    [
        ("lock", "a folder"),
        ("lock", "a fifo"),
        ("lock", "a socket"),
        ("lock", "a symlink to nothing"),
        ("lock", "a symlink to a file"),
        ("lock", "a symlink loop"),
        ("heartbeat", "a folder"),
        ("holds", "a folder"),
        ("holds", "a fifo"),
        ("queue", "a folder"),
        ("suppressed", "a fifo"),
        # B13 round 27 P131, P132, P133 (ruling 15): every link kind at every governance file
        ("holds", "a symlink to nothing"),
        ("queue", "a symlink to nothing"),
        ("suppressed", "a symlink to nothing"),
        ("audit", "a symlink to nothing"),
        ("holds", "a link through a file"),
        ("queue", "a link through a file"),
        ("suppressed", "a link through a file"),
        ("audit", "a link through a file"),
        ("holds", "a symlink loop"),
        ("queue", "a symlink loop"),
        ("suppressed", "a symlink loop"),
        ("audit", "a symlink loop"),
    ],
)
def test_a_state_file_that_is_not_a_file_is_the_persons_in_status_and_every_command(
    initialised: Config, capsys: pytest.CaptureFixture[str], where: str, what: str
) -> None:
    """B13 round 26 E38, E39, E43 (ruling 13): a folder, fifo or link at the lock read "lock — free" while
    every sync ended on a traceback; a folder at heartbeat.json was a warn promising the next pass rewrites
    it, which no rename can; a fifo or folder at holds.json crashed the whole governance check as "a fault
    in agentsync". Each is the person's: status FAILs it in the words every command that opens it refuses
    with (sync, curate, hold, its release, purge), with its fix and a NEXT, exit 1, no traceback, no wait on
    a fifo, and nothing written; status's other lines still print. Following the fix leads to a clean sync."""
    import signal  # noqa: PLC0415

    cfg = _synced(initialised)
    sp = initialised.state_paths
    root = expand(sp.root)
    gov = governance.governance_dir(root)
    path, role, check = {
        "lock": (expand(sp.lock), "the lock", "lock"),
        "heartbeat": (expand(sp.heartbeat), "the heartbeat", "heartbeat"),
        "holds": (gov / "holds.json", "the hold list", "governance.hold"),
        "queue": (gov / "purge-queue.json", "the purge queue", "governance.purge_queue"),
        "suppressed": (gov / "suppressed.json", "the suppression list", "governance.suppressed"),
        "audit": (gov / "audit.jsonl", "the audit trail", "governance.audit"),
    }[where]
    sock = _make_not_a_file(path, what)
    if what == "a link through a file":  # a file where a folder on its way belongs: no target (P132)
        what = "a symlink to nothing"
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)

    def hung(*_: object) -> None:
        raise TimeoutError(f"hung on {what} at {where}")

    old = signal.signal(signal.SIGALRM, hung)
    signal.alarm(60)
    try:
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
        words = f"{path} is {what}, not a file: {role} belongs there"
        (failed,) = [ln for ln in out if ln.startswith(f"[FAIL] {check} ")]
        # the hold list's move aside then puts the list back, so following it never leaves no holds (I87)
        # the queue's and the suppression list's say what the move aside leaves (B13 round 29 C172)
        tail = (
            f", {governance.HOLD_LIST_PUT_BACK})"
            if where == "holds"
            else governance._what_the_move_leaves(role) + ")"
        )
        assert words in failed and f"keeping a copy{tail}" in failed, failed
        assert rc == cli.EXIT_FAILED, out
        assert not [ln for ln in out if "check crashed" in ln or "Error" in ln], out
        assert any(ln.startswith("last runs: ") for ln in out), out  # the rest still prints
        if where == "lock":  # never "free" (E38)
            assert not [ln for ln in out if ln.endswith("— free") or ln == "lock: free"], out
        assert not [ln for ln in out if "report it" in ln or "unreadable" in ln], out
        line = "error: state: " + failed.split(" — ", 1)[1]
        commands = [
            ["sync"],
            ["curate"],
            ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal"],
            ["hold", "all", "--release", "--owner", "Contoso Legal"],
            ["purge", "--queue"],
        ]
        if where == "holds":
            commands.append(["hold", "--list"])
        for argv in commands:
            capsys.readouterr()
            assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
            said = capsys.readouterr()
            assert said.err.splitlines() == [line], (argv, said.err)
            assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")], (argv, said.out)
        assert governance.state_holds(root) == () if where != "holds" else True
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
        if sock is not None:
            sock.close()
    file = {"lock": "lock", "heartbeat": "heartbeat", "holds": "holds"}.get(where, "governance")
    (stop,) = stops.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(rf"\S+ sync-stop file={file} rc=1 owner=person kind=misplaced", stop), stop
    path.rename(path.with_name(path.name + ".kept"))  # the person's fix, followed
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()


@pytest.mark.parametrize("dangles", ["into a gone folder", "into a folder that is there"])
def test_a_hold_list_behind_a_link_to_nothing_is_never_read_as_no_holds(
    initialised: Config, capsys: pytest.CaptureFixture[str], dangles: str
) -> None:
    """B13 round 27 P131 (ruling 15): with a hold on all and a DLP purge queued, holds.json moved aside and
    a link to nothing put in its place passed status, `hold --list` showed nothing, and `purge --queue`
    erased the page under the hold, history and all. The link is the person's: status FAILs it, and
    `hold --list`, `purge --queue` and `purge docs=` refuse in status's words with a NEXT; the page and its
    commit stay."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    repo = initialised.docs_repo
    page = "mirror/source/projects/sample.txt.md"
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    dlp = governance.PurgeSelector.parse(f"docs={page}", source_id=None)
    assert governance.enqueue_purge(root, dlp, governance.PurgeReason.DLP_REMEDIATION)
    holds = governance._holds_file(root)
    holds.rename(root / "holds.kept")
    there = holds.parent / "elsewhere"
    if dangles == "into a folder that is there":
        there.mkdir()
    holds.symlink_to(there / "holds.json")
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    words = f"{holds} is a symlink to nothing, not a file: the hold list belongs there"
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    back = f"aside, keeping a copy, {governance.HOLD_LIST_PUT_BACK})"  # B13 round 28 I87; round 29 C151
    assert rc == cli.EXIT_FAILED and words in failed and back in failed, out
    assert not [ln for ln in out if "purge --queue" in ln], "no purge is invited over the hold list"
    line = "error: state: " + failed.split(" — ", 1)[1]
    for argv in (["hold", "--list"], ["purge", "--queue"], ["purge", f"docs={page}"]):
        capsys.readouterr()
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
        said = capsys.readouterr()
        assert said.err.splitlines() == [line], (argv, said.err)
        assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")], (argv, said.out)
    assert (repo / page).is_file() and git(repo, "log", "--all", "--oneline", "--", page).strip()
    assert not there.joinpath("holds.json").exists(), "nothing created through the link"


@pytest.mark.parametrize("what", ["a regular file", "a link to a regular file", "nothing"])
def test_a_working_hold_list_still_passes(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """P131's verifier: the judge of a link to nothing never newly FAILs a working setup. "nothing" is a
    hold list never written (a fresh install); one removed after a hold is the lost hold of B13 round 28 I87,
    which the audit trail keeps in force."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    if what != "nothing":
        hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
        assert cli.main(hold) == 0
    holds = governance._holds_file(root)
    if what == "a link to a regular file":
        holds.rename(root / "holds.real")
        holds.symlink_to(root / "holds.real")
    elif what == "nothing":
        assert not holds.exists()
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("[FAIL] governance")], out
    assert cli.main(["hold", "--list", "--config", cfg]) == cli.EXIT_OK


def test_a_loop_at_the_governance_folder_never_sends_the_person_to_a_file_under_it(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """P133's verifier: with governance/ itself a symlink loop every file under it opens with ELOOP; no
    line may tell the person to move holds.json, purge-queue.json or suppressed.json aside, a move that
    fails under a looping folder."""
    cfg = _synced(initialised)
    gov = governance.governance_dir(expand(initialised.state_paths.root))
    if gov.exists():
        gov.rename(gov.with_name("governance.kept"))
    gov.symlink_to(gov)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    said = list(out)
    for argv in (["sync"], ["hold", "--list"], ["purge", "--queue"]):
        cli.main([*argv, "--config", cfg])
        both = capsys.readouterr()
        said += both.out.splitlines() + both.err.splitlines()
    for name in ("holds.json", "purge-queue.json", "suppressed.json", "audit.jsonl"):
        assert not [ln for ln in said if f"{name} aside" in ln], (name, said)


def _hold_and_queue_dlp(initialised: Config, capsys: pytest.CaptureFixture[str]) -> tuple[str, Path, str]:
    """A synced setup with a hold on all and a DLP purge of the sample page queued (the cycle's reason for
    a committed credential): the config path, the state folder and the page."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    dlp = governance.PurgeSelector.parse(f"docs={page}", source_id=None)
    assert governance.enqueue_purge(root, dlp, governance.PurgeReason.DLP_REMEDIATION)
    capsys.readouterr()
    return cfg, root, page


def _page_kept(config: Config, page: str) -> bool:
    repo = config.docs_repo
    return (repo / page).is_file() and bool(git(repo, "log", "--all", "--oneline", "--", page).strip())


@pytest.mark.parametrize("how", ["a link to nothing, moved aside", "damaged JSON, moved aside", "no holds"])
def test_a_hold_the_audit_trail_records_stays_in_force_when_the_hold_list_loses_it(
    initialised: Config, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """B13 round 28 I87 (ruling 19): following status's own fix for an unreadable hold list (move it aside)
    left no holds.json, status then invited `purge --queue`, and the run erased the page under the hold on
    all, history and all; a hand-written ``{"holds": []}`` did the same. A hold the audit trail records as
    set and not released stays in force: status shows it and FAILs the lost list as the person's, every
    purge refuses, and the records owner's release (with no set first) lets the queued purge run."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    holds = governance._holds_file(root)
    if how == "a link to nothing, moved aside":
        holds.rename(root / "holds.real")
        holds.symlink_to(root / "gone" / "holds.json")
        _rc, out = _status(cfg, capsys)
        assert [ln for ln in out if ln.startswith("[FAIL] governance.hold ")], out
        holds.rename(root / "holds.kept")  # the fix, followed
    elif how == "damaged JSON, moved aside":
        holds.write_text("{", encoding="utf-8")
        _rc, out = _status(cfg, capsys)
        (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
        assert "is not the hold list agentsync can read" in failed and "remove it" not in failed, failed
        assert not [ln for ln in out if "check crashed" in ln], out
        holds.rename(root / "holds.kept")
    else:
        holds.write_text('{"holds": []}\n', encoding="utf-8")
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED, out
    assert any(ln.startswith("HOLD: hold all (audit): lost from the hold list") for ln in out), out
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert "no longer lists the hold on all set by Contoso Legal" in failed, failed
    assert "(fix: the person puts the hold list back" in failed, failed
    assert not [ln for ln in out if "purge --queue" in ln], "no purge is invited under a lost hold"
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_FAILED
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert _page_kept(initialised, page)
    capsys.readouterr()
    release = ["hold", "all", "--release", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(release) == cli.EXIT_OK, capsys.readouterr()
    assert governance.read_audit(root)[-1]["action"] == "hold-released"
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()
    assert not (initialised.docs_repo / page).exists()


@pytest.mark.parametrize("state", ["lost", "unread"])
def test_a_lost_hold_is_said_as_lost_and_the_sync_waits_on_it(
    initialised: Config, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    """B13 round 29 C107, C174 (ruling 27): with a hold lost from a hold list that reads, the sync said
    nothing, and status and doctor said the hold list "cannot be read". The sync waits on status's
    governance.hold FAIL (no owner, no purge invited), and the queue's words say a hold the hold list lost is
    in force; a list that really cannot be read keeps "cannot be read"."""
    cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    holds = governance._holds_file(root)
    holds.write_text('{"holds": []}\n' if state == "lost" else "{", encoding="utf-8")
    assert governance.hold_list_state(root) == state
    if state == "lost":
        step = loop.next_step(initialised)
        assert governance.LOST_HOLD_WAIT in step.waits and "governance.hold" in step.checks, step
        assert not [w for w in step.waits if "purge --queue" in w or "Contoso Legal" in w], step.waits
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
        said = capsys.readouterr().out
        assert f"WAITING ON YOU: {governance.LOST_HOLD_WAIT}" in said, said
        assert "Contoso Legal" not in said and "purge --queue" not in said, said
    _rc, out = _status(cfg, capsys)
    (warn,) = [ln for ln in out if ln.startswith("[warn] governance.purge_queue ")]
    (line,) = [ln for ln in out if ln.startswith("queued purges: ")]
    words = governance.HOLD_LOST_WAIT if state == "lost" else governance.HOLD_UNREAD_WAIT
    assert f"; {words}: the governance.hold line says why" in warn and f"({words}: see " in line, out
    if state == "lost":
        assert "cannot be read" not in warn and "cannot be read" not in line, out
        # B13 round 30 C305, C314, C355: status's own wait names its FAIL line below, never "run status"
        waits = [ln for ln in out if ln.startswith("WAITING ON YOU: ")]
        assert not [w for w in waits if "agentsync status" in w], waits
        (wait,) = [w for w in waits if w == f"WAITING ON YOU: {governance.LOST_HOLD_WAIT_STATUS}"]
        assert "governance.hold [FAIL] line below" in wait, wait
        failed = next(i for i, ln in enumerate(out) if ln.startswith("[FAIL] governance.hold "))
        assert out.index(wait) < failed, out


def test_a_lost_holds_wait_names_the_governance_folder_when_it_is_missing_c613(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 32 C613 (ruling 64): with the whole governance folder moved aside under a hold, the lost-hold
    WAITING ON YOU line still said "the hold list lost a hold that the audit trail or the hold record keeps",
    with no hold list or audit trail on disk, beside a FAIL that names the folder. The wait takes the folder's
    form, status its own (no "run status"), the tail byte for byte; with the folder there, the hold list's."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    holds = governance._holds_file(root)
    holds.write_text('{"holds": []}\n', encoding="utf-8")  # the folder there: the hold list's form
    assert governance.lost_hold_wait(root) == governance.LOST_HOLD_WAIT
    capsys.readouterr()
    governance.governance_dir(root).rename(root / "governance.kept")
    assert governance.lost_hold_wait(root) == governance.LOST_HOLD_WAIT_GOVGONE
    tail, status_tail = (
        w.split(": ", 1)[1] for w in (governance.LOST_HOLD_WAIT, governance.LOST_HOLD_WAIT_STATUS)
    )
    assert governance.LOST_HOLD_WAIT_GOVGONE.endswith(tail), "the report's Loop line swaps this tail (C508)"
    assert governance.LOST_HOLD_WAIT_GOVGONE_STATUS.endswith(status_tail)
    assert governance.LOST_HOLD_WAIT_GOVGONE in loop.next_step(initialised).waits
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert f"WAITING ON YOU: {governance.LOST_HOLD_WAIT_GOVGONE}" in said and "the hold list lost" not in said
    _rc, out = _status(cfg, capsys)
    waits = [ln for ln in out if ln.startswith("WAITING ON YOU: ")]
    assert not [w for w in waits if "agentsync status" in w or "the hold list lost" in w], waits
    (wait,) = [w for w in waits if w == f"WAITING ON YOU: {governance.LOST_HOLD_WAIT_GOVGONE_STATUS}"]
    failed = next(i for i, ln in enumerate(out) if ln.startswith("[FAIL] governance.hold "))
    assert out.index(wait) < failed, out


def test_a_lost_holds_fail_names_the_record_that_keeps_it(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 29 C174 (ruling 27): the lost hold's FAIL named "(audit.jsonl, heartbeat.json)" even with
    governance/ moved aside, where no audit.jsonl is. It names the record that keeps the hold, in the frame
    `set by <owner>[ at <iso>]`."""
    cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    governance._holds_file(root).write_text('{"holds": []}\n', encoding="utf-8")
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert "no longer lists the hold on all set by Contoso Legal at " in failed, failed
    assert "(kept by audit.jsonl and hold-record.json), and no release is recorded" in failed, failed
    governance.governance_dir(root).rename(root / "governance.away")
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert "the hold on all set by the records owner (kept by hold-record.json), and no" in failed, failed
    assert "audit.jsonl" not in failed, failed


def test_beside_a_governance_folder_that_is_not_one_the_listing_note_points_at_its_fail(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 29 C130, C152's loop half (ruling 27): with a file at governance/, the heartbeat's
    incomplete-listing warn pointed at "each WAITING ON YOU line about" the source, which nothing printed,
    and the loop's queue read raised. The loop reads the unreadable queue as none, and the warn names the
    governance.hold FAIL that stops every sync."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    beats = initialised.state_paths.heartbeat
    data = json.loads(beats.read_text(encoding="utf-8"))
    sid = _local_id(initialised)
    data[sid]["consecutive_incomplete"] = 5
    beats.write_text(json.dumps(data), encoding="utf-8")
    gov = governance.governance_dir(root)
    gov.mkdir(exist_ok=True)
    gov.rename(tmp_path / "governance.real")
    gov.write_text("not a folder\n", encoding="utf-8")
    loop.next_step(initialised)  # the queue's read is no queue, never a raise (C152)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (warn,) = [ln for ln in out if ln.startswith(f"[warn] heartbeat.{sid} ")]
    assert warn.endswith(f"({doctor.LISTING_STATE_GOVDIR_NOTE})"), warn
    assert not [ln for ln in out if "WAITING ON YOU line about" in ln], out


def _listing_incomplete(config: Config) -> str:
    """Mark the local source's listing incomplete for 5 passes in heartbeat.json; its id."""
    beats = config.state_paths.heartbeat
    data = json.loads(beats.read_text(encoding="utf-8"))
    sid = _local_id(config)
    data[sid]["consecutive_incomplete"] = 5
    beats.write_text(json.dumps(data), encoding="utf-8")
    return sid


@pytest.mark.parametrize(
    ("name", "damage", "role", "check"),
    [
        ("holds.json", "folder", "the hold list", "governance.hold"),
        ("audit.jsonl", "folder", "the audit trail", "governance.audit"),
        ("purge-queue.json", "folder", "the purge queue", "governance.purge_queue"),
        ("suppressed.json", "folder", "the suppression list", "governance.suppressed"),
        ("hold-record.json", "folder", "the hold record", "governance.hold"),
        ("purge-record.json", "folder", "the purge record", "governance.suppressed"),
        ("holds.json", "damaged", "the hold list", "governance.hold"),
        ("purge-queue.json", "damaged", "the purge queue", "governance.purge_queue"),
        ("suppressed.json", "lost", "the suppression list", "governance.suppressed"),
    ],
)
def test_beside_a_governance_file_the_sync_stops_on_the_listing_note_points_at_its_fail(
    initialised: Config, capsys: pytest.CaptureFixture[str], name: str, damage: str, role: str, check: str
) -> None:
    """B13 round 30 C321: with a governance file that is not a file or cannot be read, the incomplete-listing
    warn sent the person to "the WAITING ON YOU line about" the source, whose empty-folder exclude clears
    nothing: the sync stops on the file first. Keyed on the sync's own guard, never the loop's error (an
    audit trail or a suppression list that is not a file raises none there), it names the file by its role
    and the FAIL that says what to do, that file's own check."""
    cfg = _erased(initialised, capsys)[0] if damage == "lost" else _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _listing_incomplete(initialised)
    at = root / name if name.endswith("-record.json") else governance.governance_dir(root) / name
    at.parent.mkdir(exist_ok=True)
    at.unlink(missing_ok=True)
    if damage == "folder":
        at.mkdir()
    elif damage == "lost":  # an older copy, which lost the erasure the audit trail records (C172)
        at.write_text('{"items": [], "globs": [], "paths": [], "canonical": []}\n', encoding="utf-8")
    else:
        at.write_text("{", encoding="utf-8")
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    said = {
        "folder": "is not a file",
        "damaged": "cannot be read",
        "lost": "has lost a purge the audit trail records",
    }[damage]
    (warn,) = [ln for ln in out if ln.startswith(f"[warn] heartbeat.{sid} ")]
    assert f"(as of its last walk: {role} {said}; no sync lists it again until the person fixes it; " in warn
    assert warn.endswith(f"; the {check} [FAIL] line says what to do first)"), warn
    assert [ln for ln in out if ln.startswith(f"[FAIL] {check} ")], out
    assert not [ln for ln in out if "WAITING ON YOU line about" in ln], out
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) != cli.EXIT_OK


def test_beside_a_hold_the_hold_list_lost_the_listing_note_keeps_its_waiting_on_you_line(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C321's other side: a hold the hold list lost FAILs governance.hold, but the sync still
    runs and waits on it, so the incomplete-listing warn keeps its own fix, never the note that no sync lists
    the source."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    governance._holds_file(root).write_text('{"holds": []}\n', encoding="utf-8")
    assert governance.hold_list_state(root) == "lost"
    sid = _listing_incomplete(initialised)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (warn,) = [ln for ln in out if ln.startswith(f"[warn] heartbeat.{sid} ")]
    assert "(fix: " in warn and "no sync lists it again" not in warn, warn
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK


def test_a_folder_at_the_hold_list_on_a_mac_that_never_kept_one_puts_back_only_if_it_listed_a_hold(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 29 C151, C142, C126 (ruling 28): with no hold ever set, a folder at holds.json was fixed by
    "then puts the hold list back from a copy they trust", a copy that never was. The put-back is
    conditional, one string, in status's FAIL and the sync's error alike."""
    cfg = _synced(initialised)
    holds = governance._holds_file(expand(initialised.state_paths.root))
    holds.parent.mkdir(exist_ok=True)
    holds.mkdir()
    want = f"moves {doctor._shell_path(holds)} aside, keeping a copy, {governance.HOLD_LIST_PUT_BACK})"
    # no pronoun, which read as the folder just moved aside (B13 round 30 C316, C333; ruling 42)
    assert governance.HOLD_LIST_PUT_BACK == (
        "then, if the hold list had listed any hold, puts the hold list back from a copy they trust"
    )
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert want in failed, failed
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert want in capsys.readouterr().err


@pytest.mark.parametrize("purged", [False, True])
def test_a_governance_folder_that_is_a_file_says_a_purge_is_lost_only_if_one_was_run_c530(
    initialised: Config, capsys: pytest.CaptureFixture[str], purged: bool
) -> None:
    """B13 round 31 C530 (ruling 60): with no purge record, governance/'s fix said "an erasure, DLP or label
    purge run earlier is lost with the folder too: the person runs each again by hand" on a Mac that never
    purged. An absent record never proves no purge ran, so the loss is said only of a purge that was ever run
    here, with the records owner to ask; a record that names a purge keeps its words."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    if purged:
        erase = ["purge", "path=projects/sample.txt", "--source", "source", "--reason", "erasure-request"]
        assert cli.main([*erase, "--config", cfg]) == cli.EXIT_OK
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
        assert governance.recorded_purges(root)
    else:
        governance.hold_record_file(root).write_text('{"holds": []}\n', encoding="utf-8")
        assert not governance.purge_record_file(root).exists()
    gov = governance.governance_dir(root)
    if gov.exists():
        gov.rename(root / "governance.away")
    gov.write_text("not a folder\n", encoding="utf-8")  # the person's, where governance/ belongs
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    err = capsys.readouterr().err
    conditional = "so if an erasure, DLP or label purge was ever run here it is lost with the folder too"
    # B13 round 33 C730: as the hold half and _purges_rewritten ask whether one was or ran
    owner = (
        "the person checks with the records owner whether one ran, and runs each such purge again by hand "
        "before the next"
    )
    for said in (failed, err):
        assert "run earlier is lost" not in said and "none is lost" not in said, said
        if purged:
            assert "the purges run earlier stay recorded in purge-record.json" in said, said
            assert conditional not in said, said
        else:
            assert conditional in said and owner in said, said
            # the hold half's loss conditional too, the records owner kept (B13 round 32 C632)
            assert "so if a hold was ever set here it is lost with the folder" in said, said
            assert "checks with the records owner whether one was" in said, said


def test_both_side_files_not_files_are_named_both_in_statuss_cannot_read_line(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 29 C141: with folders at both the -wal and the -shm, status's cannot-read line named only the
    write-ahead log, under two FAIL lines. It names both, in the words the listing note uses, from one
    helper."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    for name in ("-wal", "-shm"):
        side = db.with_name(db.name + name)
        side.unlink(missing_ok=True)
        side.mkdir()
    what, n = doctor.sides_not_files_words(doctor.sides_not_a_file_at(db))
    assert n == 2 and what == "the state file's write-ahead log and shared-memory file are not files"
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    text = "\n".join(out)
    assert f"{what}; the state_dir.files lines say why" in text, out
    assert "write-ahead log is not a file; the state_dir.files line says why" not in text, out


def test_a_heartbeat_that_is_not_utf8_is_named_in_its_warn(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 29 C139: a heartbeat.json that is not UTF-8 gave doctor's heartbeat warn a bare codec message
    naming no file. read_heartbeat names the file; the next pass still writes a new one."""
    cfg = _synced(initialised)
    hb = expand(initialised.state_paths.heartbeat)
    hb.write_bytes(b'{"a":\xff}')
    with pytest.raises(ValueError, match="not UTF-8") as raised:
        read_heartbeat(hb)
    assert str(hb) in str(raised.value)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert [ln for ln in out if ln.startswith("[warn] heartbeat") and "heartbeat.json" in ln], out
    assert not [ln for ln in out if "codec can't decode" in ln], out
    write_heartbeat(
        hb, "source", run_id=9, pass_kind=PassKind.FULL, enumeration_complete=True, ok=True,
        auth_state="n/a", now_iso="2026-10-02T00:00:00Z",
    )  # fmt: skip
    assert read_heartbeat(hb)["source"]["run_id"] == 9


def _gone_volume(gov: Path) -> Path:
    """governance/ moved to a "volume", linked back, and the volume gone (an unmount): the moved folder."""
    vol = gov.parent / "volume"
    vol.mkdir()
    gov.rename(vol / "governance")
    gov.symlink_to(vol / "governance")
    vol.rename(gov.parent / "volume.gone")
    return gov.parent / "volume.gone" / "governance"


def test_a_governance_folder_linked_to_a_gone_volume_never_reads_as_no_holds(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 28 I88 (ruling 19): with governance/ a link to a gone volume, status passed with no HOLD
    line, `hold --list` said 0, `purge docs=` erased the page under a hold on all and then raised
    FileExistsError with no audit line. governance/ is judged by its own lstat: status FAILs it as the
    person's and invites no purge, and every command refuses in its words with a NEXT; the page, its history
    and the audit trail are kept."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    gov = governance.governance_dir(root)
    moved = _gone_volume(gov)
    lines = len(moved.joinpath("audit.jsonl").read_text(encoding="utf-8").splitlines())
    rc, out = _status(cfg, capsys)
    words = f"{gov} is a symlink to nothing, not a folder: agentsync's governance folder belongs there"
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert rc == cli.EXIT_FAILED and words in failed and "put" in failed.split("(fix: ", 1)[1], out
    assert not [ln for ln in out if "purge --queue" in ln or "check crashed" in ln], out
    line = "error: state: " + failed.split(" — ", 1)[1]
    for argv in (["hold", "--list"], ["purge", "--queue"], ["purge", f"docs={page}"], ["sync"], ["init"]):
        capsys.readouterr()
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
        said = capsys.readouterr()
        assert line in said.err.splitlines(), (argv, said.err)
        assert "Traceback" not in said.err and "FileExistsError" not in said.err, said.err
        assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")], (argv, said.out)
    assert _page_kept(initialised, page)
    assert len(moved.joinpath("audit.jsonl").read_text(encoding="utf-8").splitlines()) == lines


def test_a_governance_folder_linked_to_a_working_folder_still_holds(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """I88's pass: governance/ linked to a folder that is there is a working setup: no FAIL, and the hold
    is honored."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.real")
    gov.symlink_to(root / "governance.real")
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("[FAIL] governance")], out
    assert any(ln.startswith("HOLD: hold all (state)") for ln in out), out
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert "purge suspended by legal/records hold" in capsys.readouterr().err
    assert _page_kept(initialised, page)


@pytest.mark.parametrize("what", ["a symlink loop", "a file", "a fifo"])
def test_a_governance_folder_that_is_not_a_folder_is_one_persons_fail_naming_it(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """B13 round 28 I89 (ruling 19): governance/ as a loop, a file or a fifo read "check crashed ... a fault
    in agentsync to report", each command named a different file under it, and init exited 0. One person's
    FAIL names governance/ itself, every command (init too) refuses in its words, and its fix puts the real
    folder back, never a bare move aside: one followed with a hold on all set lost the page."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.real")
    if what == "a symlink loop":
        gov.symlink_to(gov)
    elif what == "a file":
        gov.write_text("not a folder\n", encoding="utf-8")
    else:
        os.mkfifo(gov)
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert rc == cli.EXIT_FAILED and f"{gov} is {what}, not a folder" in failed, out
    assert "puts the real governance folder (the one holding holds.json and audit.jsonl) back" in failed
    said = list(out)
    for argv in (["sync"], ["init"], ["hold", "--list"], ["purge", "--queue"], ["compact-history"]):
        capsys.readouterr()
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
        both = capsys.readouterr()
        assert f"{gov} is {what}, not a folder" in both.err, (argv, both.err)
        said += both.out.splitlines() + both.err.splitlines()
    for bad in ("check crashed", "fault in agentsync", "remove it by hand", "holds.json aside"):
        assert not [ln for ln in said if bad in ln], (bad, said)
    for name in ("holds.json", "purge-queue.json", "suppressed.json", "audit.jsonl"):
        assert not [ln for ln in said if f"governance/{name} is " in ln], (name, said)
    # its second branch, followed: the thing moved aside, the real folder still away. hold-record.json
    # keeps the hold on all in force, so the page is never erased
    gov.rename(root / "governance.odd")
    rc, out = _status(cfg, capsys)
    # only the hold record keeps it now, the audit trail away with the real folder (B13 round 30 C313)
    assert any(ln.startswith("HOLD: hold all (record): lost from the hold list") for ln in out), out
    assert not [ln for ln in out if "purge --queue" in ln], out
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert _page_kept(initialised, page)
    # its first branch: the real folder back, and the hold is the list's own again
    (root / "governance.real").rename(gov)
    rc, out = _status(cfg, capsys)
    assert any(ln.startswith("HOLD: hold all (state)") for ln in out), out
    assert not [ln for ln in out if ln.startswith("[FAIL] governance")], out


def _record(root: Path) -> list[str] | None:
    path = governance.hold_record_file(root)
    return json.loads(path.read_text(encoding="utf-8"))["holds"] if path.exists() else None


@pytest.mark.parametrize("order", ["hold, then the new start", "the new start, then a hold"])
def test_a_hold_stays_in_force_after_the_new_start_and_the_governance_folders_fix(
    initialised: Config, capsys: pytest.CaptureFixture[str], order: str
) -> None:
    """B13 round 29 C199 (ruling 24): the hold record lived in heartbeat.json, which the new start moves
    aside, and the governance folder's fix still said a hold "stays in force from heartbeat.json's record";
    followed, status showed no hold and `purge docs=` erased the page under a hold on all, history and all.
    The record is its own file, hold-record.json, which neither move takes: the hold stays in force."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    heartbeat = expand(initialised.state_paths.heartbeat)
    if order == "hold, then the new start":
        assert cli.main(hold) == cli.EXIT_OK
        heartbeat.rename(root / "heartbeat.kept")
    else:
        heartbeat.rename(root / "heartbeat.kept")
        assert cli.main(hold) == cli.EXIT_OK
    assert _record(root) == ["all"] and not heartbeat.exists()
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.real")
    gov.write_text("not a folder\n", encoding="utf-8")
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert "(a hold set earlier stays in force from hold-record.json's record; " in failed, failed
    gov.rename(root / "governance.odd")  # the fix's second branch, followed
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED and any(ln.startswith("HOLD: hold all (record)") for ln in out), out
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert "purge suspended by legal/records hold" in capsys.readouterr().err
    assert _page_kept(initialised, page)


def test_the_governance_folders_fix_promises_no_record_that_is_not_there(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C199's control: with no hold record naming a scope, the governance folder's fix never says a hold
    stays in force from it; it says a hold ever set here is lost with the folder, and to ask the records owner
    whether one was first (B13 round 32 C632: only the loss conditional)."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    gov = governance.governance_dir(root)
    gov.mkdir(exist_ok=True)
    gov.rename(root / "governance.real")
    gov.write_text("not a folder\n", encoding="utf-8")
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert "stays in force" not in failed, failed
    held = "so if a hold was ever set here it is lost with the folder: the person checks with the records "
    assert f"{held}owner whether one was, and sets each such hold again" in failed, failed
    assert "a hold set earlier is lost" not in failed, failed


@pytest.mark.parametrize("what", ["a folder", "damaged JSON"])
def test_a_hold_record_that_cannot_be_read_is_the_persons_never_no_holds(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """C199's new state file under ruling 13 and 19: hold-record.json that is not a file or is damaged is
    the person's FAIL in status, every purge refuses, and the sync refuses over one that is not a file,
    never read as a record of no holds."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    record = governance.hold_record_file(root)
    record.unlink()
    if what == "a folder":
        record.mkdir()
    else:
        record.write_text("{", encoding="utf-8")
    governance.governance_dir(root).rename(root / "governance.away")
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    # the person's, each hold set again first (B13 round 30 C382)
    first = "(fix: the person (the records or legal owner) first sets each hold it named again with "
    assert rc == cli.EXIT_FAILED and str(record) in failed and "(fix: the person " in failed, out
    assert first in failed, failed
    assert not [ln for ln in out if "purge --queue" in ln or "check crashed" in ln], out
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert "Traceback" not in capsys.readouterr().err
    assert _page_kept(initialised, page)


@pytest.mark.parametrize("what", ["a folder", "damaged JSON"])
@pytest.mark.parametrize(
    ("name", "role"),
    [(governance.HOLD_RECORD_NAME, "hold-record"), (governance.PURGE_RECORD_NAME, "purge-record")],
)
def test_a_sync_stopped_on_the_hold_record_or_the_purge_record_records_it_as_itself(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str, name: str, role: str
) -> None:
    """B13 round 30 C367 (ruling 41): a sync stopped on hold-record.json logged ``file=state-folder``, which
    the report read as "agentsync's state folder, which was not where or what it should be", over a state
    folder that was fine. The hold record, and the purge record beside it, are named as themselves."""
    cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    path = root / name
    path.unlink(missing_ok=True)
    if what == "a folder":
        path.mkdir()
    else:
        path.write_text("{", encoding="utf-8")
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert str(path) in capsys.readouterr().err
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(rf"\S+ sync-stop file={role} rc=1 owner=person kind=misplaced", line), line


@pytest.mark.parametrize("what", ["the wrong shape", pytest.param("refused", marks=_REFUSED)])
def test_a_hold_record_that_cannot_be_read_hides_no_hold_the_hold_list_lists(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """B13 round 30 C349 (ruling 41): beside a holds.json that reads fine, a hold record of the wrong shape
    or at mode 0 dropped the hold on all from status (no [ok] line, no HOLD: line) and the queue said "not
    run while the hold list cannot be read"; at mode 0 status also lost its own tail and its pointer. The
    holds the list lists stay listed, the queue waits in the hold record's own words, and the pointer names
    the governance.hold FAIL."""
    cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
    record = governance.hold_record_file(root)
    if what == "refused":
        record.chmod(0)
    else:
        record.write_text('{"holds": "all"}', encoding="utf-8")
    try:
        _rc, out = _status(cfg, capsys)
    finally:
        record.chmod(0o600)
    assert [ln for ln in out if ln.startswith("[ok  ] governance.hold ") and "hold all (state)" in ln], out
    assert [ln for ln in out if ln.startswith("HOLD: hold all (state): matter 8")], out
    assert [ln for ln in out if ln.startswith("[FAIL] governance.hold ") and "hold-record.json" in ln], out
    wait = governance.HOLD_RECORD_UNREAD_WAIT
    (warn,) = [ln for ln in out if ln.startswith("[warn] governance.purge_queue ")]
    assert f"; {wait}: the governance.hold line says why" in warn, warn
    assert f"queued purges: 1 ({wait}: see governance.hold)" in out, out
    assert not [ln for ln in out if governance.HOLD_UNREAD_WAIT in ln], out
    if what == "refused":
        said = (
            "hold-record.json cannot be opened: Permission denied; the governance.hold [FAIL] line says why"
        )
        assert f"status: some of the state could not be read: {said}" in out, out


def test_an_unreadable_hold_record_hides_no_hold_the_audit_trail_keeps(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C349's review: with holds.json listing one source's hold, the hold on all kept only by the
    audit trail, and a hold record of "{", lost_holds raised before it returned the trail's holds, so status
    listed only the list's, its governance.hold check none of them, and STATE.md only "the hold record cannot
    be read". Each names the hold on all now, read without the record, and a purge still refuses."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    one = ["hold", "contoso-alpha", "--reason", "matter 9", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(one) == cli.EXIT_OK
    holds = governance._holds_file(root)
    data = json.loads(holds.read_text(encoding="utf-8"))
    data["holds"] = [h for h in data["holds"] if h["scope"] != "all"]
    holds.write_text(json.dumps(data), encoding="utf-8")
    governance.hold_record_file(root).write_text("{", encoding="utf-8")
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert [ln for ln in out if ln.startswith("HOLD: hold all (audit): lost from the hold list")], out
    assert [ln for ln in out if ln.startswith("HOLD: hold contoso-alpha (state): matter 9")], out
    lost = "no longer lists the hold on all set by Contoso Legal"
    assert [ln for ln in out if ln.startswith("[FAIL] governance.hold ") and lost in ln], out
    assert [ln for ln in out if ln.startswith("[FAIL] governance.hold ") and "hold-record.json" in ln], out
    assert not [ln for ln in out if "no hold set" in ln], out
    run_cycle(initialised, mode=CycleMode.RECONCILE)
    text = _state_md(initialised)
    assert "- HOLD `all`: lost from the hold list (set by Contoso Legal" in text, text
    assert "- HOLD `contoso-alpha`: matter 9 (set by Contoso Legal" in text, text
    assert "- the hold record cannot be read; purge and compaction stay suspended" in text, text
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert _page_kept(initialised, page)


def test_a_governance_folder_gone_under_a_hold_is_named_and_put_back_whole(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C313 (ruling 42): with the whole governance folder moved aside under a hold, the FAIL
    named only holds.json, its fix put back the hold list alone, leaving the audit trail missing, and the
    HOLD line said "(audit)" with no audit trail on disk. The hold only the record keeps has the origin
    ``record``, the FAIL names the folder, and its fix puts the folder back whole."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.kept")
    rc, out = _status(cfg, capsys)
    assert any(ln.startswith("HOLD: hold all (record): lost from the hold list") for ln in out), out
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    head = (
        f"{gov}/ is missing (the folder where agentsync keeps any hold list, its audit trail, the purge queue"
    )
    assert rc == cli.EXIT_FAILED and head in failed, failed
    assert "no longer lists the hold on all set by the records owner (kept by hold-record.json)" in failed
    whole = f"(fix: the person puts agentsync's governance folder ({doctor._shell_path(gov)}) back whole"
    assert whole in failed and "puts the hold list back" not in failed, failed
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert _page_kept(initialised, page)


def _erased(initialised: Config, capsys: pytest.CaptureFixture[str]) -> tuple[str, Path, str]:
    """A synced Mac whose sample page was erased on request: the config path, the state folder, the page."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    purge = ["purge", f"docs={page}", "--reason", "erasure-request", "--config", cfg]
    assert cli.main(purge) == cli.EXIT_OK
    capsys.readouterr()
    return cfg, root, page


ACCEPT_LOST_FIX = (
    "accepts each loss with `~/.local/bin/agentsync purge --accept-lost <at>` "
    "(`--dry-run` first), <at> being the time status names for it, while its items stay out by their id and "
    "by the one source path agentsync's audit trail keeps for each item still listed when it was purged, and "
    "a copy under another name of content agentsync's audit trail fingerprints stays out, but a new file at "
    "another path the list held (an item's older name, or its name in other letter case, or the name of an "
    "item no longer listed when it was purged) is no longer kept out"
)
OLDER_COPY_LOST = (
    "a purge whose summary line holds no content fingerprints (an older build's) loses its guard against a "
    "copy of its content under another name"
)
GLOB_LOST = "a purge by a source-path glob loses its guard against a new file under that glob"
ACCEPT_PATH_KEPT = (
    "the one source path agentsync's audit trail keeps for each item still listed when it was purged"
)
ACCEPT_BY_PATH = f"its items stay out by their id and by {ACCEPT_PATH_KEPT}"
ACCEPT_PATH_LOST = (
    "a new file at another path the list held (an item's older name, or its name in other letter case, or "
    "the name of an item no longer listed when it was purged) is no longer kept out"
)
ACCEPT_KEPT = (
    f"{ACCEPT_BY_PATH}, and a copy of its content under another name by the content "
    "fingerprints in agentsync's audit trail"
)
ACCEPT_OLDER_LOST = (
    "an older build's purge fingerprints no content, so a copy of its content under another name is no "
    "longer kept out"
)
ACCEPT_GLOB_LOST = "a new file under its source-path glob is no longer kept out"


@pytest.mark.parametrize("how", ["moved aside", "an older copy", "damaged, then moved aside"])
def test_a_suppression_list_that_lost_an_erased_item_keeps_it_out_and_stops_the_sync(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """B13 round 29 C172 (ruling 28): suppressed.json moved aside, as its damaged FAIL's bare fix said, read
    as no suppressions, and the next sync published the erased page again. The audit trail's purge lines
    keep the item out by its id and path; status FAILs the list for the purge it lost and the sync refuses.
    B13 round 30 C401, C344 (ruling 33): the purge run again by hand finds nothing (the first one erased
    it), so it rebuilt nothing and clears nothing, where it cleared the FAIL and a copy under a new id and
    path was published; the audit trail's content hashes keep that copy out, and the one way past is
    `purge --accept-lost <at>`, previewed with --dry-run, which both FAILs name beside the copy."""
    cfg, root, page = _erased(initialised, capsys)
    listed = governance._suppress_file(root)
    if how == "damaged, then moved aside":
        listed.write_text('{"items": 5}', encoding="utf-8")
        _rc, out = _status(cfg, capsys)
        (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
        tail = (
            f"keeping a copy: the items it suppressed stay out by their id and by {ACCEPT_PATH_KEPT}, "
            "but the next sync refuses until each purge it recorded is put back: with no copy, the person "
            f"{ACCEPT_LOST_FIX}, and {OLDER_COPY_LOST}, and {GLOB_LOST} (a purge run "
            "again by hand clears its record only when it finds the content again)"
        )
        assert tail in failed, failed
    if how == "an older copy":
        listed.write_text('{"items": [], "globs": [], "paths": [], "canonical": []}\n', encoding="utf-8")
    else:
        listed.rename(root / "suppressed.kept")
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert rc == cli.EXIT_FAILED and "no longer lists what 1 purge the audit trail records" in failed, out
    # the trail keeps a path only for an item the manifest still listed when it was purged (C537's review)
    kept = f"the sync keeps the erased items out by their id and by {ACCEPT_PATH_KEPT}, but cannot "
    assert kept in failed, failed
    assert "(the erasure-request purge at " in failed and "(fix: the person puts " in failed, failed
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert "no longer lists what 1 purge" in capsys.readouterr().err
    # the lost list's own kind in the stop record (B13 round 30; ruling 40)
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"\S+ sync-stop file=governance rc=1 owner=person kind=lost-list", line), line
    assert not (initialised.docs_repo / page).exists()
    fix = (
        f"(fix: the person puts {doctor._shell_path(listed)} back from a copy they trust; or, with no copy, "
        f"{ACCEPT_LOST_FIX}; a purge run again by hand clears its record only when it finds the content "
        "again, and the next sync refuses until then)"
    )
    assert fix in failed, failed
    # the cycle itself keeps the item out by the audit trail, past the guard
    run_cycle(initialised, mode=CycleMode.RECONCILE)
    assert not (initialised.docs_repo / page).exists()
    # the purge run again by hand finds nothing: it rebuilt nothing, so the FAIL stays
    purge = ["purge", f"docs={page}", "--reason", "erasure-request", "--config", cfg]
    assert cli.main(purge) == cli.EXIT_OK
    assert "VERIFIED · 0 items" in capsys.readouterr().out
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED and [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    # the audited way out, the first record's time: one audit line, nothing else written
    (first,) = governance.lost_suppressions(root)  # the rerun's own record suppressed nothing, so lost none
    audit = governance.audit_path(root)
    before = audit.read_bytes()
    accept = ["purge", "--accept-lost", first["at"], "--config", cfg]
    capsys.readouterr()
    assert cli.main([*accept, "--dry-run"]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert (
        f"dry run: would accept the suppression list's loss of the erasure-request purge at {first['at']}"
        in said
    )
    # C537, C577: the purge this build ran fingerprints its content, so no copy guard is said to be lost
    assert f"({ACCEPT_KEPT}; {ACCEPT_PATH_LOST}); nothing written" in said, said
    assert ACCEPT_OLDER_LOST not in said and ACCEPT_GLOB_LOST not in said, said
    assert audit.read_bytes() == before
    assert cli.main(accept) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert said.rstrip().endswith(f"(audited): {ACCEPT_KEPT}; {ACCEPT_PATH_LOST}"), said
    added = audit.read_bytes()[len(before) :].decode().splitlines()
    assert len(added) == 1, added
    line = json.loads(added[0])
    assert line["action"] == "suppression-lost-accepted" and line["at_of"] == first["at"], line
    assert line["selector_sha256"] == first["selector_sha256"] and line["reason"] == "erasure-request", line
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")], out
    # a copy of its content under a new id and path, made after the accept, stays out by the trail's hashes
    copy = local_source_dir / "other" / "contoso-copy.txt"
    copy.parent.mkdir()
    copy.write_bytes((local_source_dir / "projects" / "sample.txt").read_bytes())
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert not (initialised.docs_repo / page).exists()
    assert not (initialised.docs_repo / "mirror" / "source" / "other").exists()


def test_accept_lost_takes_a_time_status_names_goes_alone_and_a_refused_audit_trail_clears_nothing(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C344 (ruling 33): `purge --accept-lost <at>` takes the time of a record the list lost,
    nothing else (no selector, no queue, no free text); one that names no lost record is refused, and an
    audit trail this account cannot append to refuses the act and clears nothing (A79)."""
    cfg, root, _page = _erased(initialised, capsys)
    governance._suppress_file(root).rename(root / "suppressed.kept")
    (lost,) = governance.lost_suppressions(root)
    extras = (
        ["--queue"],
        ["docs=mirror/x.md"],
        ["--forget", "id=contoso-0001"],
        ["--push"],
        ["--source", "source"],
        ["--reason", "operator"],
    )
    for extra in extras:  # C344's review: no other option is silently ignored
        assert cli.main(["purge", "--accept-lost", lost["at"], *extra, "--config", cfg]) == cli.EXIT_USAGE, (
            extra
        )
    assert cli.main(["purge", "--accept-lost", "2001-01-01T00:00:00Z", "--config", cfg]) == cli.EXIT_FAILED
    assert "no purge at 2001-01-01T00:00:00Z is one the suppression list lost" in capsys.readouterr().err
    audit = governance.audit_path(root)
    before = audit.read_bytes()
    audit.chmod(0o400)
    try:
        assert cli.main(["purge", "--accept-lost", lost["at"], "--config", cfg]) == cli.EXIT_FAILED
    finally:
        audit.chmod(0o600)
    assert audit.read_bytes() == before and governance.lost_suppressions(root) == [lost]


def test_accept_lost_names_how_many_records_a_shared_time_names_and_what_a_glob_record_gives_up(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C344's review: purges an older build timed to the second (the queue's run in one second) share one
    time, so one accept cleared both unsaid. A purge's time is to the microsecond now; where an older time
    still names two records, the dry run and the act say how many. A path-glob record's glob is kept only by
    its fingerprint, so its FAIL, dry run and act say a new file under it is no longer kept out."""
    cfg, root, _page = _erased(initialised, capsys)
    (summary,) = [r for r in governance.read_audit(root) if r["action"] == "purge-summary"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", summary["at"]), summary
    at = "2026-10-01T00:00:00Z"
    for n, kind in ((1, "stable-id"), (2, "path-glob")):
        item = {"action": "purge", "at": at, "reason": "dlp-remediation", "source_id": "source"}
        governance.append_audit(
            root, {**item, "path_sha256": None, "stable_id_sha256": governance._sha(f"c{n}")}
        )
        line = {"action": "purge-summary", "at": at, "reason": "dlp-remediation", "verified": True}
        governance.append_audit(
            root, {**line, "selector_kind": kind, "selector_sha256": governance._sha(f"s{n}")}
        )
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert governance.accept_lost_words(glob=True, unhashed=True) in failed, failed
    assert f", and {GLOB_LOST}" in failed, failed
    capsys.readouterr()
    assert cli.main(["purge", "--accept-lost", at, "--dry-run", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert "loss of 2 purges, as that time names 2 records (the dlp-remediation purge at " in said, said
    assert f"; {ACCEPT_GLOB_LOST}" in said, said
    assert cli.main(["purge", "--accept-lost", at, "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert "loss of 2 purges" in said and f"; {ACCEPT_GLOB_LOST}" in said, said
    assert governance.lost_suppressions(root) == []


def test_a_lost_glob_purge_whose_glob_the_list_still_holds_gives_up_no_glob_guard(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling 33's review: a list put back from a copy taken between two purges of one source-path glob
    still holds the glob, so the later purge's record is lost by its items alone. Its FAIL, dry run and act
    said accepting it gave up the glob's guard against a new file under it, which the list still keeps; the
    words follow what the FAIL's detail judges lost."""
    cfg, root, _page = _erased(initialised, capsys)
    glob = governance.PurgeSelector(source_id="source", path_glob="contoso/*")
    governance._add_suppressions(root, [], [("source", "contoso/*")])
    at = "2026-10-01T00:00:00Z"
    item = {"action": "purge", "at": at, "reason": "dlp-remediation", "source_id": "source"}
    governance.append_audit(root, {**item, "path_sha256": None, "stable_id_sha256": governance._sha("c1")})
    line = {"action": "purge-summary", "at": at, "reason": "dlp-remediation", "verified": True}
    line |= {"selector_kind": "path-glob", "selector_sha256": glob.fingerprint()}
    governance.append_audit(root, line)
    (lost,) = governance.lost_suppressions(root)
    assert lost["at"] == at
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert governance.accept_lost_words(unhashed=True) in failed and "source-path glob" not in failed, failed
    capsys.readouterr()
    for extra in (["--dry-run"], []):
        assert cli.main(["purge", "--accept-lost", at, *extra, "--config", cfg]) == cli.EXIT_OK
        said = capsys.readouterr().out
        assert "loss of the dlp-remediation purge at " in said and "source-path glob" not in said, said
    assert governance.lost_suppressions(root) == []


def test_accepting_an_older_builds_purge_names_the_copy_guard_it_gives_up(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C537, C577 (ruling 47): only a purge whose audit line holds no content fingerprints, as an
    older build wrote, loses its guard against a copy under another name when accepted; its FAIL, dry run and
    act say so, and do not say the audit trail's fingerprints keep its copy out."""
    cfg, root, _page = _erased(initialised, capsys)
    at = "2026-10-01T00:00:00Z"
    item = {"action": "purge", "at": at, "reason": "dlp-remediation", "source_id": "source"}
    governance.append_audit(root, {**item, "path_sha256": None, "stable_id_sha256": governance._sha("c1")})
    line = {"action": "purge-summary", "at": at, "reason": "dlp-remediation", "verified": True}
    governance.append_audit(
        root, {**line, "selector_kind": "stable-id", "selector_sha256": governance._sha("s1")}
    )
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert f"{ACCEPT_LOST_FIX}, and {OLDER_COPY_LOST}; a purge run again by hand" in failed, failed
    assert "source-path glob" not in failed, failed
    # the detail names what is lost: the path guard and an older build's unhashed content (B13 round 32 C641)
    hashes = "the content hashes of a purge whose summary line holds none (an older build's)"
    assert f"cannot rebuild {governance.SUPPRESSED_PATH_GUARD}, {hashes} (fix: " in failed, failed
    capsys.readouterr()
    for extra in (["--dry-run"], []):
        assert cli.main(["purge", "--accept-lost", at, *extra, "--config", cfg]) == cli.EXIT_OK
        said = capsys.readouterr().out
        assert f"{ACCEPT_BY_PATH}; {ACCEPT_PATH_LOST}; {ACCEPT_OLDER_LOST}" in said, said
        assert "fingerprints in agentsync's audit trail" not in said, said
    assert governance.lost_suppressions(root) == []


def test_accepting_a_lost_glob_purge_keeps_a_copy_out_and_publishes_a_new_file_under_the_glob(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C537, C577 (ruling 47): a source-path glob purge this build ran, its list moved aside,
    gives up on accepting only its glob's guard against a new file under it: a copy of its content under
    another name, made after the accept, stays out by the audit trail's fingerprints, while a new file under
    the glob is published. Its FAIL and act say just that."""
    (local_source_dir / "projects" / "contoso-memo-1.txt").write_text("Memo one for Contoso.\n")
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    purge = ["purge", "path=projects/contoso-memo-*", "--source", "source", "--reason", "erasure-request"]
    assert cli.main([*purge, "--config", cfg]) == cli.EXIT_OK
    governance._suppress_file(root).rename(root / "suppressed.kept")
    (lost,) = governance.lost_suppressions(root)
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert f"{ACCEPT_LOST_FIX}, and {GLOB_LOST}; a purge run again by hand" in failed, failed
    assert OLDER_COPY_LOST not in failed, failed
    capsys.readouterr()
    assert cli.main(["purge", "--accept-lost", lost["at"], "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert said.rstrip().endswith(f"(audited): {ACCEPT_KEPT}; {ACCEPT_PATH_LOST}; {ACCEPT_GLOB_LOST}"), said
    copy = local_source_dir / "other" / "contoso-copy.txt"
    copy.parent.mkdir()
    copy.write_bytes((local_source_dir / "projects" / "contoso-memo-1.txt").read_bytes())
    (local_source_dir / "projects" / "contoso-memo-2.txt").write_text("Memo two for Contoso.\n")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    mirror = initialised.docs_repo / "mirror" / "source"
    assert not (mirror / "other").exists()
    assert not (mirror / "projects" / "contoso-memo-1.txt.md").exists()
    assert (mirror / "projects" / "contoso-memo-2.txt.md").exists()


def test_accepting_a_lost_purge_says_a_new_file_at_an_items_older_name_is_no_longer_kept_out(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """C537's review (ruling 47): the list's path guard holds an item's older names, while the audit trail
    keeps one exact path per item, its name when purged. After a rename, a purge, the list moved aside and
    the accept, the words said the items stayed out by their path, yet a new file at the older name, other
    bytes, is published. The FAIL, the dry run and the act say that guard is given up, and it is."""
    old = local_source_dir / "projects" / "contoso-memo.txt"
    old.write_text("Memo for Contoso.\n", encoding="utf-8")
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    renamed = old.with_name("contoso-renamed.txt")
    old.rename(renamed)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    page = "mirror/source/projects/contoso-renamed.txt.md"
    assert cli.main(["purge", f"docs={page}", "--reason", "erasure-request", "--config", cfg]) == cli.EXIT_OK
    governance._suppress_file(root).rename(root / "suppressed.kept")
    (lost,) = governance.lost_suppressions(root)
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert f"{ACCEPT_LOST_FIX}; a purge run again by hand" in failed, failed
    accept = ["purge", "--accept-lost", lost["at"], "--config", cfg]
    for run in ([*accept, "--dry-run"], accept):
        assert cli.main(run) == cli.EXIT_OK
        said = capsys.readouterr().out
        assert f"{ACCEPT_KEPT}; {ACCEPT_PATH_LOST}" in said, said
    renamed.unlink()
    old.write_text("Memo for Contoso, edited and sent again.\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    mirror = initialised.docs_repo / "mirror" / "source" / "projects"
    assert (mirror / "contoso-memo.txt.md").exists() and not (mirror / "contoso-renamed.txt.md").exists()


def test_purge_help_says_accepting_a_lost_suppression_keeps_a_fingerprinted_copy_out(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 31 C577 (ruling 47): `purge --help` said accepting lost the guard against a copy under
    another name for every purge; the audit trail's fingerprints keep it out for any this build ran."""
    monkeypatch.setenv("COLUMNS", "400")
    assert cli.main(["purge", "--help"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    help_ = (
        "with an audit line for each: its items, and a copy of content agentsync's audit trail or "
        "purge-record.json fingerprints, stay out, but a new file at an item's older name or in other letter "
        "case does not; an older build's "
        "purge, which fingerprints no content, loses its copy guard, a source-path glob purge its glob guard"
    )
    assert help_ in out and "no longer kept out" not in out, out


def test_purge_help_says_forget_looks_the_entry_up_and_accept_lost_takes_every_record_c610(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 32 C610, C650, C640 (ruling 69): --forget's help still took only an entry "a run looked up
    and found nothing for", so the person ran `purge --queue` first, which runs every other queued purge,
    though forget looks the entry up itself since C565; --accept-lost's named one purge where a time an older
    build wrote can name several, each accepted with its own audit line."""
    monkeypatch.setenv("COLUMNS", "400")
    assert cli.main(["purge", "--help"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    forget = (
        "with --queue: take off the queue the upstream-deleted or label-escalation entry id=<queued id> "
        "(with --source) whose id reaches nothing in the docs history: looked up here unless a queue run "
        "already found nothing for it, so no run is needed first; refused while it reaches a page or a hold "
        "covers its source; with an audit line; nothing is erased"
    )
    assert forget in out and "a run looked up and found nothing for" not in out, out
    accept = (
        "accept what the suppression list lost of every purge status names by this time (an older build's "
        "purges can share one), with an audit line for each: its items,"
    )
    assert accept in out, out


def test_purge_help_says_folder_lost_is_judged_by_the_trails_content_c784(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 33 C784, C779, C745, C758, C766 (ruling 80): --folder-lost's help said it goes `only while
    agentsync's governance folder is missing`, while the status FAIL names it with the folder re-created, and
    the act takes it there, so a person who read the help left out the flag and was refused. The help names
    purge-record.json, the first time and the refusal; the docstring agrees; and --accept-lost's help credits
    both stores."""
    monkeypatch.setenv("COLUMNS", "400")
    assert cli.main(["purge", "--help"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    folder_lost = (
        "with --accept-lost, your word that no copy is left of an audit trail that has lost purge lines "
        "purge-record.json keeps (the governance folder missing, or re-created by a later write with a new "
        f"trail): the first time, it {governance.FOLDER_LOST_SAID}; refused while the trail has lost nothing "
        "and records no such loss"
    )
    assert folder_lost in out, out
    assert "only while agentsync's governance folder is missing" not in out, out
    assert "agentsync's audit trail or purge-record.json fingerprints, stay out" in out, out
    doc = " ".join((governance.accept_lost_suppression.__doc__ or "").split())
    assert "with the folder there it is refused" not in doc, doc
    assert "judged by content: governance/ missing, or re-created by a later write with a new trail" in doc, (
        doc
    )
    assert "a later acceptance needs no ``folder_lost``, and one given it writes no second line" in doc, doc
    assert "holds no such line" in doc, doc


def test_a_purge_run_again_that_finds_its_content_again_clears_its_lost_record(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C401's control (ruling 33): a verified run of the same selector that found content again
    put it back on the list, and clears the earlier record."""
    (local_source_dir / "projects" / "contoso-memo-1.txt").write_text("Memo one for Contoso.\n")
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    purge = ["purge", "path=projects/contoso-memo-*", "--source", "source", "--reason", "erasure-request"]
    assert cli.main([*purge, "--config", cfg]) == cli.EXIT_OK
    governance._suppress_file(root).rename(root / "suppressed.kept")
    assert len(governance.lost_suppressions(root)) == 1
    (local_source_dir / "projects" / "contoso-memo-2.txt").write_text("Memo two for Contoso.\n")
    run_cycle(initialised, mode=CycleMode.RECONCILE)  # past the guard: the glob is gone with the list
    assert (initialised.docs_repo / "mirror" / "source" / "projects" / "contoso-memo-2.txt.md").exists()
    assert cli.main([*purge, "--config", cfg]) == cli.EXIT_OK
    assert "VERIFIED · 1 item" in capsys.readouterr().out
    assert governance.lost_suppressions(root) == []
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK


def test_a_lost_glob_stops_the_sync_though_the_list_holds_another(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C383, C403 (ruling 33): a path-glob purge counted as kept while the list held any glob
    at all, so a list put back holding only another purge's glob read as losing nothing, and a new file
    under the lost glob was published. Each audited glob is judged by its own fingerprint; an entry no purge
    could have written (an empty glob, a source id that is not one) is skipped, never read as a glob held or
    as a reason to judge nothing."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    for glob in ("legal/*", "misc/*"):
        purge = [
            "purge",
            f"path={glob}",
            "--source",
            "source",
            "--reason",
            "erasure-request",
            "--config",
            cfg,
        ]
        assert cli.main(purge) == cli.EXIT_OK
    listed = governance._suppress_file(root)
    data = json.loads(listed.read_text(encoding="utf-8"))
    assert data["globs"] == [["source", "legal/*"], ["source", "misc/*"]]
    assert governance.lost_suppressions(root) == []
    data["globs"] = [["source", "misc/*"]]
    listed.write_text(json.dumps(data), encoding="utf-8")
    (lost,) = governance.lost_suppressions(root)
    legal = governance.PurgeSelector(source_id="source", path_glob="legal/*").fingerprint()
    assert lost["selector_sha256"] == legal, lost
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    # the path guard and the glob, never the hashes of a purge this build fingerprints (B13 round 32 C641)
    guard = f"cannot rebuild {governance.SUPPRESSED_PATH_GUARD}, and a source-path glob ("
    assert rc == cli.EXIT_FAILED and guard in failed, failed
    assert "content hashes" not in failed.split("(fix: ")[0], failed
    (local_source_dir / "legal").mkdir()
    (local_source_dir / "legal" / "new-brief.txt").write_text("A Contoso brief.\n")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert not (initialised.docs_repo / "mirror" / "source" / "legal").exists()
    # hand-edited entries agentsync never writes are skipped: every audited glob is lost, and the sync stops
    data["globs"] = [["", ""], ["Bad Id!", "legal/*"]]
    listed.write_text(json.dumps(data), encoding="utf-8")
    assert len(governance.lost_suppressions(root)) == 2
    assert governance.suppressions_lost(root) is not None
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert not (initialised.docs_repo / "mirror" / "source" / "legal").exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_a_list_that_kept_the_ids_but_lost_the_content_hashes_is_lost(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str], legacy: bool
) -> None:
    """B13 round 30 C402 (ruling 33): only the ids were compared, so a list rewritten to keep them but drop
    the content hashes read as losing nothing, and a copy under another id and path was published. The
    purge-summary line records the sha256 of each hash it put on the list (``canonical_sha256s``), and a
    hash the list lost is lost; the cycle keeps the copy out by those, past the guard. A line an older build
    wrote has no such field and skips that test."""
    cfg, root, _page = _erased(initialised, capsys)
    listed = governance._suppress_file(root)
    data = json.loads(listed.read_text(encoding="utf-8"))
    (summary,) = [r for r in governance.read_audit(root) if r["action"] == "purge-summary"]
    assert data["canonical"] and summary["canonical_sha256s"] == sorted(
        governance._sha(h) for h in data["canonical"]
    )
    data["canonical"] = []
    listed.write_text(json.dumps(data), encoding="utf-8")
    copy = local_source_dir / "other" / "contoso-copy.txt"
    copy.parent.mkdir()
    copy.write_bytes((local_source_dir / "projects" / "sample.txt").read_bytes())
    if legacy:
        audit = governance.audit_path(root)
        lines = [json.loads(ln) for ln in audit.read_text(encoding="utf-8").splitlines()]
        for rec in lines:
            rec.pop("canonical_sha256s", None)
        audit.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in lines), encoding="utf-8")
        governance.purge_record_file(root).unlink()  # an older build wrote no purge record (C381)
        assert governance.lost_suppressions(root) == []
        return
    (lost,) = governance.lost_suppressions(root)
    assert lost["at"] == summary["at"]
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED and [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    run_cycle(initialised, mode=CycleMode.RECONCILE)  # past the guard: the audit trail's hashes hold
    assert not (initialised.docs_repo / "mirror" / "source" / "other").exists()


def test_a_purge_queue_that_lost_a_queued_purge_stops_the_sync_until_it_runs(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C172's queue half: purge-queue.json damaged, then moved aside as its fix said, dropped a queued label
    escalation with no word, and the page stayed published. Status FAILs the queue for the purge the audit
    trail records as queued and not done, the sync refuses, and the purge run by hand clears it."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    queue = governance._queue_file(root)
    queue.write_text('{"queue": 5}', encoding="utf-8")
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    assert "each purge it held is run by hand, with its own selector and reason" in failed, failed
    queue.rename(root / "queue.kept")
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    assert rc == cli.EXIT_FAILED and "no longer holds 1 purge the audit trail records as queued" in failed
    # no "no purge queued" beside the FAIL of the queue that lost one (B13 round 30 C345; ruling 40)
    assert not [ln for ln in out if ln.startswith("[ok") and " governance.purge_queue " in ln], out
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()
    # the lost list's own kind, never misplaced: the file is where and what it should be (ruling 40)
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"\S+ sync-stop file=governance rc=1 owner=person kind=lost-list", line), line
    purge = ["purge", f"id={sid}", "--source", "source", "--reason", "erasure-request", "--config", cfg]
    assert cli.main(purge) == cli.EXIT_OK
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")], out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert not (initialised.docs_repo / page).exists()


def test_a_purge_record_that_cannot_be_read_never_hides_a_lost_queued_purge(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C539 (ruling 46): with purge-record.json damaged, status printed the record's
    governance.suppressed FAIL beside "[ok] governance.purge_queue — no purge queued", since queue_lost
    swallowed the record's error into None, though the queue had lost an erasure. The loss is judged from
    the audit trail alone, the entry FAILed with its redo; with nothing lost, one [info] line, no ok."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    record = governance.purge_record_file(root)
    record.write_text("{", encoding="utf-8")
    # nothing queued or lost: one [info] line, never "no purge queued" nor a second FAIL of the record
    _rc, out = _status(cfg, capsys)
    assert [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ") and str(record) in ln], out
    (only,) = [ln for ln in out if " governance.purge_queue " in ln]
    # no audit trail on disk: nothing is judged from one that is not there (B13 round 33 C733)
    assert not governance.audit_path(root).exists()
    assert only.startswith("[info] ") and "agentsync's audit trail is not on disk, so nothing shows" in only
    # the record's clause first, so no `either` comes before the negative it would pair with (C831)
    record_first = "the purge record cannot be read, and the governance.suppressed line says why; "
    assert only.split(" — ", 1)[1].startswith(record_first), only
    assert "either" not in only, only
    assert " alone" not in only and "which shows" not in only and " no longer holds " not in only, only
    # one line in the trail: the words that read it
    governance.append_audit(root, {"action": "note", "at": "2026-10-01T00:00:00Z"})
    _rc, out = _status(cfg, capsys)
    (only,) = [ln for ln in out if " governance.purge_queue " in ln]
    assert only.startswith("[info] ") and "judged from agentsync's audit trail alone" in only, only
    assert " no longer holds " not in only, only
    # a trail there that cannot be read shows nothing either (C733's review; ruling 77)
    audit = governance.audit_path(root)
    keep_trail = audit.read_bytes()
    audit.write_bytes(b"\xff\n")
    _rc, out = _status(cfg, capsys)
    (only,) = [ln for ln in out if " governance.purge_queue " in ln]
    assert only.startswith("[info] ") and "agentsync's audit trail cannot be read either" in only, only
    assert only.split(" — ", 1)[1].startswith(record_first), only
    assert " alone" not in only and "which shows" not in only, only
    audit.write_bytes(keep_trail)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    governance._queue_file(root).rename(root / "queue.kept")
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    assert "no longer holds 1 purge the audit trail records as queued" in failed, failed
    assert f"`{cli.loop.BIN} purge id={sid} --source source --reason erasure-request`" in failed, failed
    assert not [ln for ln in out if " governance.purge_queue " in ln and not ln.startswith("[FAIL]")], out
    # the record's own error still stops the sync first, in its own kind, never the lost list's
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    assert " kind=lost-list" not in line, line


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize("how", ["damaged", "refused"])
def test_a_purge_record_that_cannot_be_read_never_hides_a_lost_suppression_c768(
    initialised: Config, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """B13 round 33 C768 (ruling 86): an erasure, the list moved aside, purge-record.json unread: status
    FAILed only the record, and the sync's next stop, on the loss, came as a surprise once the record was
    fixed. Both FAILs print at once on governance.suppressed, the record's first; the sync still refuses on
    the record, then on the loss, and the page is never published."""
    cfg, root, page = _erased(initialised, capsys)
    list_file = governance._suppress_file(root)
    list_file.rename(list_file.with_suffix(".kept"))
    record = governance.purge_record_file(root)
    keep = record.read_bytes()
    if how == "damaged":
        record.write_text("{", encoding="utf-8")
    else:
        record.chmod(0o000)
    try:
        rc, out = _status(cfg, capsys)
        failed = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
        assert rc == cli.EXIT_FAILED and len(failed) == 2, out
        assert str(record) in failed[0], failed
        assert "the audit trail records suppressed (the erasure-request purge at " in failed[1], failed
        assert governance.TRAIL_LOST_HEAD not in failed[1], failed
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        err = capsys.readouterr().err
        assert str(record) in err and " no longer lists what " not in err, err
        (lost,) = governance.lost_suppressions(root)
        assert cli.main(["purge", "--accept-lost", lost["at"], "--config", cfg]) == cli.EXIT_FAILED
        assert str(record) in capsys.readouterr().err
    finally:
        record.chmod(0o600)
    assert not [r for r in governance.read_audit(root) if r.get("action") == "suppression-lost-accepted"]
    if how == "damaged":
        record.write_bytes(keep)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert " no longer lists what 1 purge the audit trail records suppressed (" in capsys.readouterr().err
    assert not (initialised.docs_repo / page).exists()


def test_a_purge_record_this_account_cannot_open_stops_the_sync_on_its_chmod_before_a_lost_queue(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C539's review: with this account's own purge-record.json at mode 0000 and the queue
    lost, the guard judged the loss from the trail and the sync stopped as the person's lost list, with no
    chmod. It stops on the record in its own refused kind with the chmod, status still FAILs the lost entry,
    and after the chmod the stop is the lost list's."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    governance._queue_file(root).rename(root / "queue.kept")
    record = governance.purge_record_file(root)
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    record.chmod(0)
    try:
        _rc, out = _status(cfg, capsys)
        (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
        assert "no longer holds 1 purge the audit trail records as queued" in failed, failed
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        said = capsys.readouterr()
        assert "chmod 600 " in said.err and "purge-record.json" in said.err, said.err
        assert "this account cannot open a state file" in said.out, said.out
        (line,) = stops.read_text(encoding="utf-8").splitlines()
        assert re.fullmatch(r"\S+ sync-stop file=purge-record rc=1 owner=agent kind=refused", line), line
    finally:
        record.chmod(0o600)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()
    last = stops.read_text(encoding="utf-8").splitlines()[-1]
    assert re.fullmatch(r"\S+ sync-stop file=governance rc=1 owner=person kind=lost-list", last), last


def test_every_reader_of_a_lost_queue_judges_it_from_the_trail_past_an_unreadable_purge_record(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C539's review: only status's guard read past an unreadable purge record, so the setup
    report's count, the dry runs and a hand purge missed the lost queue; a hand `purge path=` under a 0000
    record wrote no purge-covered line and the entry never closed. Every reader replays the trail alone."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    governance._queue_file(root).rename(root / "queue.kept")
    record = governance.purge_record_file(root)
    kept = record.read_bytes()
    record.write_text("{", encoding="utf-8")
    assert [r["reason"] for r in governance.lost_queued(root)] == ["erasure-request"]
    assert setup_report._lost_queue_line(initialised).startswith(
        "- 1 purge recorded in the audit trail is not"
    )
    assert governance.lost_queue_count_line(root) is not None
    record.write_bytes(kept)
    record.chmod(0)
    try:
        hand = ["purge", "path=projects/sample.txt", "--source", "source", "--reason", "erasure-request"]
        assert cli.main([*hand, "--config", cfg]) == cli.EXIT_OK
        assert "VERIFIED · 1 item" in capsys.readouterr().out
        covered = [r for r in governance.read_audit(root) if r["action"] == "purge-covered"]
        assert [r["selector_sha256"] for r in covered] == [selector.fingerprint()], covered
    finally:
        record.chmod(0o600)
    assert governance.lost_queued(root) == []
    assert _lost_queue_line(cfg, capsys) is None


def test_a_kept_queued_purge_beside_an_unreadable_purge_record_is_never_ok(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C539's review: with only a kept upstream deletion queued and the purge record damaged,
    status printed `[ok  ] governance.purge_queue — 1 upstream deletion stays queued ...`. The kept line is
    [info], judged from the trail alone, one line, never ` no longer holds `."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.UPSTREAM_DELETED)
    _rc, out = _status(cfg, capsys)
    (ok,) = [ln for ln in out if re.match(r"\[.{4}\] governance\.purge_queue ", ln)]
    assert ok.startswith("[ok  ] ") and "stays queued" in ok, ok
    governance.purge_record_file(root).write_text("{", encoding="utf-8")
    _rc, out = _status(cfg, capsys)
    (only,) = [ln for ln in out if re.match(r"\[.{4}\] governance\.purge_queue ", ln)]
    assert only.startswith("[info] ") and "stays queued" in only, only
    assert "judged from agentsync's audit trail alone, which shows no queued purge the queue lost" in only, (
        only
    )
    assert " no longer holds " not in only, only


def test_an_upstream_deletion_run_of_a_selector_leaves_its_queued_erasure_open(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C172's review: a verified upstream-deleted purge of a selector closed every queued entry of it in the
    audit replay, though an erasure request of the same item stays queued (it is not suppressed by that run);
    a queue rewritten as empty then read as losing nothing, and the sync was not refused. A sync publishes
    the page again first: with the page gone, its erasure is done as the queue's own run would have done it
    (B13 round 31 C561)."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    sel = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, sel, governance.PurgeReason.ERASURE_REQUEST)
    hand = ["purge", f"id={sid}", "--source", "source", "--reason", "upstream-deleted", "--config", cfg]
    assert cli.main(hand) == cli.EXIT_OK
    assert [q.reason for q in governance.pending_purges(root)] == [governance.PurgeReason.ERASURE_REQUEST]
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    governance._queue_file(root).write_text('{"queue": []}\n', encoding="utf-8")
    assert [r["reason"] for r in governance.lost_queued(root)] == ["erasure-request"]
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED


def _lost_queue_line(cfg: str, capsys: pytest.CaptureFixture[str]) -> str | None:
    """Status's governance.purge_queue FAIL line, or None."""
    _rc, out = _status(cfg, capsys)
    failed = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    return failed[0] if failed else None


def test_a_lost_queued_id_purge_names_its_rebuilt_command_and_only_a_purge_of_that_item_clears_it(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C370, C312 (ruling 35): with the queue file gone and no copy, the FAIL named only
    "upstream-deleted at <iso>" and a `purge <selector>` no output gave the id of; both dry runs said
    nothing. The FAIL names the entry's reason, time, kind and source and the exact command, its id rebuilt
    from the manifest by fingerprint; both dry runs name the lost entry; the named command clears it; and
    the audit trail and the purge record never hold the id."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.UPSTREAM_DELETED)
    governance._queue_file(root).rename(root / "queue.away")
    (rec,) = governance.lost_queued(root)
    failed = _lost_queue_line(cfg, capsys)
    assert failed is not None
    entry = f"the upstream-deleted purge at {rec['at']}, a stable-id selector of source source"
    command = (
        f"~/.local/bin/agentsync purge {shlex.quote(f'id={sid}')} --source source --reason upstream-deleted"
    )
    assert f"as queued and not done ({entry})" in failed, failed
    assert f"(for the upstream-deleted purge at {rec['at']}: `{command}`)" in failed, failed
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert (
        f"1 purge recorded in the audit trail is not in the queue file ({entry}; see status's "
        "governance.purge_queue line)"
    ) in said, said
    other = ["purge", "path=projects/none-*", "--source", "source", "--reason", "upstream-deleted"]
    assert cli.main([*other, "--dry-run", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert f"  lost from the queue: {entry}: this purge does not clear it; `{command}`" in said, said
    assert cli.main([*other, "--config", cfg]) == cli.EXIT_OK  # a path= purge that erases nothing of that id
    assert "VERIFIED · 0 items" in capsys.readouterr().out
    assert governance.lost_queued(root) == [rec] and _lost_queue_line(cfg, capsys) is not None
    redo = shlex.split(command)[1:]
    assert cli.main([*redo, "--dry-run", "--config", cfg]) == cli.EXIT_OK
    assert f"  lost from the queue: {entry}: this purge clears it" in capsys.readouterr().out
    assert _lost_queue_line(cfg, capsys) is not None  # a dry run writes nothing
    assert cli.main([*redo, "--config", cfg]) == cli.EXIT_OK
    assert _lost_queue_line(cfg, capsys) is None
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    for kept in (governance.audit_path(root), governance.purge_record_file(root)):
        assert sid not in kept.read_text(encoding="utf-8"), kept


def test_an_operator_purge_is_named_the_operator_purge_never_the_purge_operator_c511(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C511 (ruling 47): a purge was named by its bare reason word before its time, so an
    operator purge read as a person: `loss of the purge operator at <at>` in both accept-lost lines,
    `(operator at <at>)` in the governance.suppressed FAIL and `for operator at <at>:` in the
    governance.purge_queue FAIL's redo. Each now reads `the operator purge at <at>`, the `<at>` whole."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    assert cli.main(["purge", f"docs={page}", "--reason", "operator", "--config", cfg]) == cli.EXIT_OK
    governance._suppress_file(root).rename(root / "suppressed.kept")
    (lost,) = governance.lost_suppressions(root)
    named = f"the operator purge at {lost['at']}"
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    assert f"the audit trail records suppressed ({named}): " in failed and "operator at" not in failed, failed
    accept = ["purge", "--accept-lost", lost["at"], "--config", cfg]
    for run, head in (([*accept, "--dry-run"], "dry run: would accept"), (accept, "accepted")):
        assert cli.main(run) == cli.EXIT_OK
        said = capsys.readouterr().out
        assert f"{head} the suppression list's loss of {named} (" in said and "purge operator" not in said, (
            said
        )
    # the queue FAIL's redo names its purge the same way
    sid = _stable_id(initialised, "projects/sample.md")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.OPERATOR)
    governance._queue_file(root).rename(root / "queue.away")
    (rec,) = governance.lost_queued(root)
    failed = _lost_queue_line(cfg, capsys)
    assert failed is not None
    command = f"~/.local/bin/agentsync purge {shlex.quote(f'id={sid}')} --source source --reason operator"
    assert f"(for the operator purge at {rec['at']}: `{command}`)" in failed, failed
    # its detail names the lost purge the same way, never `(operator at <at>, ...` (C511's review)
    named = f"the operator purge at {rec['at']}, a stable-id selector of source source"
    assert f"as queued and not done ({named})" in failed, failed
    assert "for operator at" not in failed and "(operator at" not in failed, failed


def test_a_hand_path_purge_that_erased_a_lost_queued_items_id_covers_it(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C370 (ruling 35): a deletion queued by id, the queue file then lost: a hand `purge
    path=` erased that very item (VERIFIED, 1 item) and the sync still refused, as only a summary of the
    same selector closed the record. A verified hand purge covers each lost record whose id it erased by its
    source, with a purge-covered line that names no id; an upstream-deleted run never covers an erasure."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    for reason in (governance.PurgeReason.UPSTREAM_DELETED, governance.PurgeReason.ERASURE_REQUEST):
        assert governance.enqueue_purge(root, selector, reason)
    governance._queue_file(root).rename(root / "queue.away")
    by_path = ["purge", "path=projects/sample.txt", "--source", "source", "--reason", "upstream-deleted"]
    assert cli.main([*by_path, "--dry-run", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    at = {r["reason"]: r["at"] for r in governance.lost_queued(root)}
    head = "  lost from the queue: the {} purge at {}, a stable-id selector of source source: this purge "
    assert head.format("upstream-deleted", at["upstream-deleted"]) + "clears it\n" in said, said
    # an upstream-deleted run suppresses nothing, so it never covers an erasure: it clears it only while the
    # item stays gone (C561), which the preview says (B13 round 32 C649)
    erasure = head.format("erasure-request", at["erasure-request"])
    assert erasure + "clears it only while the item stays gone, " in said, said
    by_path[-1] = "erasure-request"
    assert cli.main([*by_path, "--config", cfg]) == cli.EXIT_OK
    assert "VERIFIED · 1 item" in capsys.readouterr().out
    covered = [r for r in governance.read_audit(root) if r["action"] == "purge-covered"]
    assert sorted(r["reason"] for r in covered) == ["erasure-request", "upstream-deleted"], covered
    assert {r["selector_sha256"] for r in covered} == {selector.fingerprint()}
    assert governance.lost_queued(root) == []
    assert _lost_queue_line(cfg, capsys) is None
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert sid not in governance.audit_path(root).read_text(encoding="utf-8")


def test_a_lost_queued_ids_rebuild_creates_no_side_file_beside_a_manifest_this_account_cannot_write(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C370's review: the stable id of a lost queued purge was rebuilt by a plain ``mode=ro``
    open of the manifest, so status, the queue's dry run and a hand purge's dry run each left a 0400 -wal and
    -shm beside a 0400 manifest (the round 20 X78 regression). The manifest is read so nothing is created,
    and the id is still rebuilt."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    db = expand(initialised.state_paths.db)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    governance._queue_file(root).rename(root / "queue.away")
    side = [db.with_name(db.name + suffix) for suffix in ("-wal", "-shm")]
    assert not any(p.exists() for p in side), side
    db.chmod(0o400)
    try:
        failed = _lost_queue_line(cfg, capsys)
        assert failed is not None and f"`~/.local/bin/agentsync purge {shlex.quote(f'id={sid}')} " in failed
        assert not any(p.exists() for p in side), "status"
        cli.main(["purge", "--queue", "--dry-run", "--config", cfg])
        assert not any(p.exists() for p in side), "purge --queue --dry-run"
        other = ["purge", "path=projects/none-*", "--source", "source", "--reason", "erasure-request"]
        cli.main([*other, "--dry-run", "--config", cfg])
        assert not any(p.exists() for p in side), "purge --dry-run"
    finally:
        db.chmod(0o600)


def test_a_docs_purge_narrowed_to_another_source_clears_no_lost_queued_id(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C370's review: a docs glob matches before the source does, so `purge docs=<page>
    --source other` listed the page's item under its own source and closed a lost queued id of it, which
    :func:`governance._covers` refuses for a queued entry. A purge narrowed to another source clears no lost
    record of this one, and its dry run says so."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.DLP_REMEDIATION)
    governance._queue_file(root).rename(root / "queue.away")
    (rec,) = governance.lost_queued(root)
    entry = f"the dlp-remediation purge at {rec['at']}, a stable-id selector of source source"
    narrowed = [
        "purge",
        "docs=mirror/source/projects/sample.txt.md",
        "--source",
        "other",
        "--reason",
        "dlp-remediation",
    ]
    capsys.readouterr()
    cli.main([*narrowed, "--dry-run", "--config", cfg])
    said = capsys.readouterr().out
    assert f"  lost from the queue: {entry}: this purge does not clear it; `" in said, said
    cli.main([*narrowed, "--config", cfg])
    capsys.readouterr()
    assert governance.lost_queued(root) == [rec]
    assert _lost_queue_line(cfg, capsys) is not None


@pytest.mark.parametrize("hand", ["path=projects/sample.txt", "id"])
def test_a_lost_queued_dlp_entry_whose_page_a_hand_purge_erased_no_longer_stops_the_sync(
    initialised: Config, capsys: pytest.CaptureFixture[str], hand: str
) -> None:
    """B13 round 31 C561 (ruling 46): a DLP entry queued, a hand `purge --reason upstream-deleted` of its page
    (VERIFIED, 1 item) then the queue lost with no copy: no manifest row, page or store held the id, and the
    redo asked for `purge id=<that id>`, so every sync stopped for good. The purge's line carries the hash of
    the id the entry's line keeps, the manifest no longer names it, so it is done, as the queue's own 0-item
    run would have dropped it; neither the audit trail nor the purge record holds the id or a selector."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.DLP_REMEDIATION)
    by = f"id={sid}" if hand == "id" else hand
    purge = ["purge", by, "--source", "source", "--reason", "upstream-deleted", "--config", cfg]
    assert cli.main(purge) == cli.EXIT_OK
    assert "VERIFIED · 1 item" in capsys.readouterr().out
    assert [q.reason for q in governance.pending_purges(root)] == [governance.PurgeReason.DLP_REMEDIATION]
    governance._queue_file(root).rename(root / "queue.away")
    assert governance.lost_queued(root) == []
    assert _lost_queue_line(cfg, capsys) is None
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    for kept in (governance.audit_path(root), governance.purge_record_file(root)):
        text = kept.read_text(encoding="utf-8")
        assert sid not in text and "sample.txt" not in text, kept


def test_a_lost_queued_dlp_entry_whose_page_came_back_after_the_purge_stays_open_with_its_id(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C561's verifier: the hand upstream-deleted purge erased the page, then a sync before the
    queue's loss published it again, the DLP entry still owed. The record stays open: its redo names the
    rebuilt id and the sync refuses."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.DLP_REMEDIATION)
    purge = ["purge", "path=projects/sample.txt", "--source", "source", "--reason", "upstream-deleted"]
    assert cli.main([*purge, "--config", cfg]) == cli.EXIT_OK
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert _stable_id(initialised, "projects/sample.txt") == sid
    governance._queue_file(root).rename(root / "queue.away")
    assert [r["reason"] for r in governance.lost_queued(root)] == ["dlp-remediation"]
    failed = _lost_queue_line(cfg, capsys)
    redo = (
        f"`~/.local/bin/agentsync purge {shlex.quote(f'id={sid}')} --source source --reason dlp-remediation`"
    )
    assert failed is not None and redo in failed, failed
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED


def test_reading_a_lost_queue_an_erasure_closed_writes_neither_the_audit_trail_nor_the_manifest(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C561 (ruling 46): the replay that reads a lost record done reads the manifest without a
    write and writes no line, so status and the setup report's count leave the audit trail, the purge record
    and the manifest as they were, byte for byte."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    db = expand(initialised.state_paths.db)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    hand = ["purge", f"id={sid}", "--source", "source", "--reason", "upstream-deleted", "--config", cfg]
    assert cli.main(hand) == cli.EXIT_OK
    governance._queue_file(root).rename(root / "queue.away")
    kept = (governance.audit_path(root), governance.purge_record_file(root), db)
    before = [p.read_bytes() for p in kept]
    side = sorted(p.name for p in db.parent.iterdir())
    capsys.readouterr()
    assert _lost_queue_line(cfg, capsys) is None
    assert setup_report._lost_queue_line(initialised) == ""
    assert governance.queue_lost(root) is None
    assert [p.read_bytes() for p in kept] == before
    assert sorted(p.name for p in db.parent.iterdir()) == side


def test_a_zero_item_hand_purge_of_a_queued_id_reopens_it_so_a_later_queue_loss_is_refused(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C350 (ruling 35): a 0-item verified hand purge of a queued id left it queued (it took
    nothing off) while the replay read its summary as done; a queue then rewritten as empty lost it with no
    refusal. The hand purge reopens each same-selector entry it leaves queued; the queue's own 0-item run,
    which takes its entry off, still leaves nothing lost."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    selector = governance.PurgeSelector(stable_id="contoso-vol:4242", source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    hand = ["purge", "id=contoso-vol:4242", "--source", "source", "--reason", "erasure-request"]
    assert cli.main([*hand, "--config", cfg]) == cli.EXIT_OK
    assert "VERIFIED · 0 items" in capsys.readouterr().out
    assert [q.reason for q in governance.pending_purges(root)] == [governance.PurgeReason.ERASURE_REQUEST]
    reopened = governance.read_audit(root)[-1]
    assert reopened["action"] == "purge-enqueued" and reopened["reopened_by"] == "purge-summary", reopened
    assert "contoso-vol" not in governance.audit_path(root).read_text(encoding="utf-8")
    governance._queue_file(root).write_text('{"queue": []}\n', encoding="utf-8")
    assert [r["reason"] for r in governance.lost_queued(root)] == ["erasure-request"]
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    # the control: the queue's own 0-item run takes the entry off, and its summary closes it
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    assert governance.pending_purges(root) == [] and governance.lost_queued(root) == []


def test_a_queue_run_reopens_a_same_selector_entry_it_leaves_queued(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C350's queue half (ruling 35): an upstream deletion of a listed file stays queued while
    the run erases the same item for an erasure request; the erasure's summary closed the deletion's record
    in the replay, so a later loss of the queue went unrefused. The run reopens it."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    for reason in (governance.PurgeReason.UPSTREAM_DELETED, governance.PurgeReason.ERASURE_REQUEST):
        assert governance.enqueue_purge(root, selector, reason)
    cli.main(["purge", "--queue", "--config", cfg])  # its exit is the kept deletion's, not this test's
    assert "purge stable-id (erasure-request): VERIFIED · 1 item" in capsys.readouterr().out
    assert [q.reason for q in governance.pending_purges(root)] == [governance.PurgeReason.UPSTREAM_DELETED]
    governance._queue_file(root).write_text('{"queue": []}\n', encoding="utf-8")
    assert [r["reason"] for r in governance.lost_queued(root)] == ["upstream-deleted"]
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED


def test_a_refused_purge_covered_line_is_one_error_before_the_queue_is_rewritten(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 30 C389 (ruling 35): an erasure docs= entry and a DLP id= entry it covers; the audit trail
    refused the run's purge-covered line. purge() had already taken the DLP entry off the file, the run died
    with a bare OSError, and the next sync refused for a purge done. The run writes the line before the
    queue, and a refused one is one error line: both entries stay queued and nothing reads as lost."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    sid = _stable_id(initialised, "projects/sample.txt")
    erasure = governance.PurgeSelector(docs_glob=page)
    assert governance.enqueue_purge(root, erasure, governance.PurgeReason.ERASURE_REQUEST)
    dlp = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, dlp, governance.PurgeReason.DLP_REMEDIATION)
    real = governance.append_audit

    def refusing(state_dir: Path, record: Mapping[str, object]) -> None:
        if record.get("action") == "purge-covered":
            raise OSError(errno.EROFS, os.strerror(errno.EROFS))
        real(state_dir, record)

    monkeypatch.setattr(governance, "append_audit", refusing)
    queue = governance._queue_file(root)
    before = queue.read_bytes()
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_FAILED
    err = capsys.readouterr().err.splitlines()
    assert err == [
        f"error: no audit line: the trail refused a purge-covered line: [Errno 30] {os.strerror(30)}"
    ], err
    assert queue.read_bytes() == before
    assert governance.lost_queued(root) == []
    assert not (initialised.docs_repo / page).exists()
    monkeypatch.setattr(governance, "append_audit", real)
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK  # the trail back: both leave
    assert governance.pending_purges(root) == [] and governance.lost_queued(root) == []
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK


def test_a_hand_purge_that_covers_a_queued_one_leaves_no_lost_entry(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C172's control: a hand `purge docs=` that did a queued purge takes it off the queue with a
    purge-covered line, so the queue never reads as having lost it, and the sync runs."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    purge = ["purge", f"docs={page}", "--reason", "erasure-request", "--config", cfg]
    assert cli.main(purge) == cli.EXIT_OK
    assert governance.pending_purges(root) == []
    assert governance.read_audit(root)[-1]["action"] == "purge-covered"
    assert governance.lost_queued(root) == [] and governance.lost_suppressions(root) == []
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK


def test_setting_or_releasing_another_hold_keeps_a_lost_hold_in_the_record(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 29 C170: with governance/ moved aside, `hold <other>` rewrote the record as that scope
    alone, and `purge docs=` then erased the page under the hold on all. Each write keeps the hold list's
    holds and every lost one; a release drops only its own scope."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    governance.governance_dir(root).rename(root / "governance.away")
    other = ["hold", "contoso-other", "--reason", "hr", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(other) == cli.EXIT_OK
    assert _record(root) == ["all", "contoso-other"]
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED and any(ln.startswith("HOLD: hold all (record)") for ln in out), out
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    release = ["hold", "contoso-other", "--release", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(release) == cli.EXIT_OK
    assert _record(root) == ["all"]
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert _page_kept(initialised, page)
    assert cli.main(["hold", "all", "--release", "--owner", "Contoso Legal", "--config", cfg]) == cli.EXIT_OK
    assert _record(root) == []
    capsys.readouterr()
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()


def test_a_source_named_holds_keeps_its_heartbeat_entry_under_a_hold(tmp_path: Path) -> None:
    """B13 round 29 C200, C171: heartbeat.json's record key "holds" is also a valid source id; under a hold
    each pass replaced that source's entry with the record, so it read as never run, and with it the only
    source a lost manifest read as a first start. The record is its own file; the entry stays."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    hb = state / "heartbeat.json"
    write_heartbeat(
        hb, "holds", run_id=1, pass_kind=PassKind.FULL, enumeration_complete=True, ok=True,
        auth_state="n/a", now_iso="2026-10-01T00:00:00Z",
    )  # fmt: skip
    governance.set_hold(state, "all", reason="matter 8", owner="Contoso Legal")
    governance.record_holds(state)  # a pass's re-record
    write_heartbeat(
        hb, "holds", run_id=2, pass_kind=PassKind.FULL, enumeration_complete=True, ok=True,
        auth_state="n/a", now_iso="2026-10-02T00:00:00Z",
    )  # fmt: skip
    governance.record_holds(state)
    entry = read_heartbeat(hb)["holds"]
    assert entry["run_id"] == 2 and entry["last_success_at"] == "2026-10-02T00:00:00Z", entry
    assert governance.recorded_hold_scopes(state) == {"all"}
    assert manifest_mod.lost_words(state / "manifest.sqlite") is not None


@pytest.mark.parametrize("record", [None, []])
def test_round_28s_record_in_heartbeat_json_is_read_until_the_record_file_replaces_it(
    tmp_path: Path, record: list[str] | None
) -> None:
    """C200's migration: a heartbeat a round 28 build wrote holds the record as a "holds" list; with no
    hold-record.json it still keeps a hold the governance folder lost, and the next pass moves it to the
    file and drops the list. An empty record file beside it reads as empty: the list never brings back a
    released hold."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    hb = state / "heartbeat.json"
    hb.write_text(json.dumps({"holds": ["all"], "inbox": {"run_id": 1}}), encoding="utf-8")
    if record is not None:
        governance.hold_record_file(state).write_text(json.dumps({"holds": record}), encoding="utf-8")
        assert governance.lost_holds(state) == []
        return
    assert [h.scope for h in governance.lost_holds(state)] == ["all"]
    governance.record_holds(state)
    assert _record(state) == ["all"]
    write_heartbeat(
        hb, "inbox", run_id=2, pass_kind=PassKind.FULL, enumeration_complete=True, ok=True,
        auth_state="n/a", now_iso="2026-10-02T00:00:00Z",
    )  # fmt: skip
    assert "holds" not in json.loads(hb.read_text(encoding="utf-8"))


def test_the_hold_record_never_writes_over_a_passs_heartbeat_and_waits_its_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 29 C175: record_holds read heartbeat.json and replaced it with no lock while a pass wrote
    its entries, so a pass's update was lost. The record is its own file and touches no heartbeat entry, and
    its read, merge and replace run under a short blocking flock, so a hold waits for another's write and is
    never refused."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    hb = state / "heartbeat.json"
    for src in ("contoso-docs", "fabrikam-mail"):
        write_heartbeat(
            hb, src, run_id=1, pass_kind=PassKind.FULL, enumeration_complete=True, ok=True,
            auth_state="n/a", now_iso="2026-10-01T00:00:00Z",
        )  # fmt: skip
    governance.set_hold(state, "all", reason="matter 8", owner="Contoso Legal")
    real = governance._record_scopes

    def interleaved(state_dir: Path) -> frozenset[str] | None:
        for src in ("contoso-docs", "fabrikam-mail"):  # a pass between the record's read and its replace
            write_heartbeat(
                hb, src, run_id=2, pass_kind=PassKind.FULL, enumeration_complete=True, ok=True,
                auth_state="n/a", now_iso="2026-10-02T00:00:00Z",
            )  # fmt: skip
        return real(state_dir)

    governance.hold_record_file(state).unlink()
    monkeypatch.setattr(governance, "_record_scopes", interleaved)
    governance.record_holds(state)
    monkeypatch.undo()
    beats = read_heartbeat(hb)
    assert {k: v["run_id"] for k, v in beats.items()} == {"contoso-docs": 2, "fabrikam-mail": 2}
    assert _record(state) == ["all"]
    done = threading.Event()

    def other_hold() -> None:
        governance.set_hold(state, "contoso-other", reason="hr", owner="Contoso Legal")
        done.set()

    with governance._record_lock(state):
        worker = threading.Thread(target=other_hold)
        worker.start()
        assert not done.wait(0.3) and _record(state) == ["all"]
    worker.join(10)
    assert done.is_set() and _record(state) == ["all", "contoso-other"]


@pytest.mark.parametrize("shape", ["a file", "a link to nothing"])
def test_a_glob_purge_stays_out_from_the_purge_record_when_the_governance_folder_is_lost(
    initialised: Config, capsys: pytest.CaptureFixture[str], shape: str
) -> None:
    """B13 round 30 C381 (ruling 34): an erasure by a source-path glob, then governance/ moved aside and its
    fix's second branch followed: status said nothing, the sync exited 0 and published the erased page again,
    since the suppression list, the queue and the audit trail all lived in the folder. purge-record.json, 0600
    beside hold-record.json, keeps the purge lines: the folder's fix says so, status FAILs the list as lost,
    never no purges, and the sync refuses with the page still out."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = initialised.docs_repo / "mirror/source/projects/sample.txt.md"
    purge = ["purge", "path=projects/*", "--source", "source", "--reason", "erasure-request", "--config", cfg]
    assert cli.main(purge) == cli.EXIT_OK and not page.exists()
    record = governance.purge_record_file(root)
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    glob = governance.PurgeSelector(source_id="source", path_glob="projects/*").fingerprint()
    kept = governance.recorded_purges(root)
    assert any(r["action"] == "purge-summary" and r["selector_sha256"] == glob for r in kept), kept
    assert "projects" not in record.read_text(encoding="utf-8")  # hashes only
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.lost")
    if shape == "a file":
        gov.write_text("not a folder\n", encoding="utf-8")
    else:
        gov.symlink_to(root / "gone-volume" / "governance")
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert "the purges run earlier stay recorded in purge-record.json" in failed, failed
    gov.unlink()  # the fix's second branch, followed
    rc, out = _status(cfg, capsys)
    (lost,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
    # the folder gone, the audit trail with it: purge-record.json keeps it (B13 round 32 C606; ruling 63)
    assert (
        rc == cli.EXIT_FAILED and "no longer lists what 1 purge suppressed, kept by purge-record.json" in lost
    )
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert not page.exists()
    assert not _page_kept(initialised, "mirror/source/projects/sample.txt.md")


@pytest.mark.parametrize("what", ["damaged JSON", "a folder", "mode 0000"])
def test_a_purge_record_that_cannot_be_read_is_the_persons_never_no_purges(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """C381's new state file under rulings 13 and 19: purge-record.json that is damaged, not a file or shut
    to this account is its owner's FAIL in status and doctor, the sync refuses, and with governance/ gone it
    never reads as a record of no purges: the erased page stays out."""
    cfg, root, page = _erased(initialised, capsys)
    record = governance.purge_record_file(root)
    assert governance.recorded_purges(root)
    governance.governance_dir(root).rename(root / "governance.away")
    if what == "damaged JSON":
        record.write_text("{", encoding="utf-8")
    elif what == "a folder":
        record.unlink()
        record.mkdir()
    else:
        record.chmod(0)
    try:
        with pytest.raises(AgentSyncError):  # what keeps an erased item out never reads past it
            governance.audited_suppressions(root)
        assert (
            governance.lost_suppressions(root) == []
        )  # judged from the trail, here gone with its folder (C768)
        for command in ("status", "doctor"):
            rc = cli.main([command, "--config", cfg])
            out = capsys.readouterr().out.splitlines()
            (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")]
            assert rc == cli.EXIT_FAILED and str(record) in failed, out
            if what == "mode 0000":
                assert "(fix: chmod 600 " in failed and "purge-record.json')" in failed, failed
            else:
                assert "(fix: the person " in failed and "the purge record" in failed, failed
                assert (
                    "no purge is recorded in the audit trail, so if the record kept a purge it is lost with "
                    "it: the person checks with the records owner whether one ran, and runs each such erasure"
                    in failed
                )
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        assert "Traceback" not in capsys.readouterr().err
        assert not (initialised.docs_repo / page).exists()
        # beside governance/ as a file, whose fix says the record's own line says why, that line is there
        gov = governance.governance_dir(root)
        gov.write_text("not a folder\n", encoding="utf-8")
        _rc, out = _status(cfg, capsys)
        (folder,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
        assert "purge-record.json cannot be read, and its own line says why" in folder, folder
        assert [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ") and str(record) in ln], out
        gov.unlink()
        # a hold only adds protection: it runs beside a purge record that cannot be read (C382's review)
        hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
        assert cli.main(hold) == cli.EXIT_OK
    finally:
        if what == "mode 0000":
            record.chmod(0o600)


def test_the_purge_record_never_shrinks_and_an_older_install_gets_it_at_a_passs_end(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C381's backfill: an install that purged before purge-record.json existed gets it from the audit trail
    at its next pass's end, and a trail that later loses lines never shrinks it."""
    cfg, root, page = _erased(initialised, capsys)
    record = governance.purge_record_file(root)
    kept = governance.recorded_purges(root)
    record.unlink()  # a purge an older build ran
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert governance.recorded_purges(root) == kept and stat.S_IMODE(record.stat().st_mode) == 0o600
    governance.audit_path(root).write_text("", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK  # the list still holds it: nothing lost
    assert governance.recorded_purges(root) == kept  # and the pass's write kept every line
    assert not (initialised.docs_repo / page).exists()


@pytest.mark.parametrize("what", ["damaged JSON", "[]", "a folder"])
def test_the_hold_records_fix_sets_each_hold_again_first_and_a_hold_runs_over_it(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """B13 round 30 C382 (ruling 34): after governance/'s fix, hold-record.json was the only record of a hold
    on all; damaged, its fix said restore it or move it aside, and `hold` itself refused over it, so the move
    aside came first and `purge docs=` erased the page. The fix sets each hold again first, `hold` runs while
    the record cannot be read, and the "writes it again" clause is said only when a record names a hold."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.real")
    gov.write_text("not a folder\n", encoding="utf-8")
    gov.rename(root / "governance.odd")  # governance/'s fix, second branch: the record alone keeps the hold
    record = governance.hold_record_file(root)
    assert _record(root) == ["all"]
    if what == "a folder":
        record.unlink()
        record.mkdir()
    else:
        record.write_text("{" if what == "damaged JSON" else "[]", encoding="utf-8")
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    first = (
        "(fix: the person (the records or legal owner) first sets each hold it named again with "
        "`~/.local/bin/agentsync hold <scope> --reason <why> --owner <name>`; then the person "
    )
    assert first in failed and "writes it again" not in failed, failed
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert cli.main(hold) == cli.EXIT_OK  # the fix's first step, over the broken record
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert "; the next hold, release or sync writes it again from the hold list and the audit trail" in failed
    record.rename(root / "hold-record.kept")  # then the move aside, followed
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert "purge suspended by legal/records hold" in capsys.readouterr().err
    assert _page_kept(initialised, page)


@pytest.mark.parametrize("command", ["sync", "hold", "release", "purge"])
def test_round_28s_hold_record_moves_at_a_writing_command_and_never_at_status(
    initialised: Config, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    """B13 round 30 C351 with C352 (ruling 34): a Mac upgraded from round 28 kept its hold record in
    heartbeat.json only; status's governance fix named hold-record.json, which was not there, and a lost
    manifest's fix moved heartbeat.json aside, taking the record. The record moves to hold-record.json at the
    start of sync, hold, release and purge, before any guard (each refuses here, over governance/ as a file),
    never at status or doctor, which write nothing; until then every fix names heartbeat.json."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    record = governance.hold_record_file(root)
    record.unlink()  # round 28's: the record lives in heartbeat.json alone
    heartbeat = expand(initialised.state_paths.heartbeat)
    data = json.loads(heartbeat.read_text(encoding="utf-8"))
    heartbeat.write_text(json.dumps({**data, "holds": ["all"]}), encoding="utf-8")
    gov = governance.governance_dir(root)
    gov.rename(root / "governance.real")
    gov.write_text("not a folder\n", encoding="utf-8")
    db = expand(initialised.state_paths.db)
    db.rename(root / "manifest.kept")  # a lost manifest, whose fix moves heartbeat.json aside
    capsys.readouterr()
    gone = root / "gone-volume" / "manifest.sqlite"
    db.symlink_to(gone)  # a link to nothing in a missing folder: "rm the link first" (C351's review)
    _rc, out = _status(cfg, capsys)
    (lost,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert "(fix: the person runs `~/.local/bin/agentsync sync` once first, which moves" in lost, lost
    assert "; then removes the link first: rm " not in lost and not os.path.lexists(record), lost
    # one "first", the sync's, which leads the link's step (B13 round 31 C543)
    assert "; then removes the link: rm " in lost and "link first" not in lost, lost
    db.unlink()
    for reader in ("status", "doctor"):
        assert cli.main([reader, "--config", cfg]) == cli.EXIT_FAILED
        out = capsys.readouterr().out.splitlines()
        assert not os.path.lexists(record), reader  # status and doctor write nothing
        (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
        assert "stays in force from heartbeat.json's record" in failed, failed
        (lost,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
        assert "(fix: the person runs `~/.local/bin/agentsync sync` once first, which moves" in lost, lost
    argv = {
        "sync": ["sync"],
        "hold": ["hold", "contoso-other", "--reason", "matter 9", "--owner", "Contoso Legal"],
        "release": ["hold", "all", "--release", "--owner", "Contoso Legal"],
        "purge": ["purge", f"docs={page}"],
    }[command]
    assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED  # each refuses, after the carry
    assert _record(root) == ["all"]
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] governance.hold ")]
    assert "stays in force from hold-record.json's record" in failed, failed
    assert not [ln for ln in out if "agentsync sync` once first" in ln], out
    heartbeat.rename(root / "heartbeat.kept")  # the lost manifest's fix, then governance/'s, followed
    gov.rename(root / "governance.odd")
    db.parent.joinpath("manifest.kept").rename(db)
    assert [h.scope for h in governance.lost_holds(root, [])] == ["all"]
    assert cli.main(["purge", f"docs={page}", "--config", cfg]) == cli.EXIT_FAILED
    assert _page_kept(initialised, page)


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("holds.json", "[]"),
        ("holds.json", "null"),
        ("holds.json", '{"holds": "all"}'),
        ("holds.json", '{"holds": ["all"]}'),
        ("holds.json", ""),
        ("holds.json", '{"holds": [{"scope": "all", '),
        ("purge-queue.json", '{"queue": "x"}'),
        ("suppressed.json", '{"items": "x"}'),
    ],
)
def test_a_damaged_or_wrong_shaped_governance_file_is_the_persons_never_a_traceback(
    initialised: Config, capsys: pytest.CaptureFixture[str], name: str, body: str
) -> None:
    """B13 round 28 I90 (ruling 19): a hold list of the wrong shape raised AttributeError or TypeError out
    of every command, sync included, and status said "check crashed"; a damaged one said "fix or remove it
    by hand" while sync exited 0, and the hold list removed by hand let `purge --queue` erase the held page.
    Each command now refuses with exit 1 in status's own words and no traceback; the page and its history
    are kept, and no line says "check crashed" or "remove"."""
    cfg, root, page = _hold_and_queue_dlp(initialised, capsys)
    path = governance.governance_dir(root) / name
    path.write_text(body, encoding="utf-8")
    rc, out = _status(cfg, capsys)
    role = governance.GOVERNANCE_ROLES[name]
    failed = [
        ln for ln in out if f"{path} is not {role} agentsync can read" in ln and ln.startswith("[FAIL]")
    ]
    assert rc == cli.EXIT_FAILED and len(failed) == 1, out
    assert not [ln for ln in out if "check crashed" in ln or "remove it" in ln or "Error:" in ln], out
    line = "error: state: " + failed[0].split(" — ", 1)[1]
    argvs = [
        ["hold", "--list"],
        ["sync"],
        ["purge", "--queue", "--dry-run"],
        ["purge", "--queue"],
        ["purge", f"docs={page}"],
        ["compact-history"],
    ]
    for argv in argvs:
        capsys.readouterr()
        rc = cli.main([*argv, "--config", cfg])
        said = capsys.readouterr()
        if name != "holds.json" and argv[0] == "hold":
            assert rc == cli.EXIT_OK, said  # the list reads the holds alone
            continue
        assert rc == cli.EXIT_FAILED, (argv, said)
        assert line in said.err.splitlines(), (argv, said.err)
        assert "Traceback" not in said.err and "remove it" not in said.err, said.err
    assert _page_kept(initialised, page)


def test_a_hold_on_all_invites_no_purge_queue_and_the_warn_names_each_reason(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 28 I91 (ruling 19): under a hold on all, status, the sync and the purge queue's warn each
    invited `purge --queue` (and its preview), which then refused; the warn called a queued DLP purge
    "confirmed upstream deletions / label escalations". No line names `purge --queue`, a note says the purge
    waits on the hold and names its release, and the warn counts each reason actually queued."""
    cfg, _root, _page = _hold_and_queue_dlp(initialised, capsys)
    _rc, out = _status(cfg, capsys)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    out += capsys.readouterr().out.splitlines()
    checks = cli._governance_checks(initialised)

    # no invitation: `purge --queue` is named only after the release (B13 round 29 C132, ruling 32)
    def invites(text: str) -> bool:
        return "purge --queue" in text and "releases it" not in text.split("purge --queue", 1)[0]

    assert not [ln for ln in out if invites(ln) or "--dry-run" in ln], out
    assert not [c for c in checks if invites((c.fix or "") + c.detail)], checks
    release = "`~/.local/bin/agentsync hold all --release --owner <name>`"
    assert any(ln.startswith("queued purges held: 1 (") and release in ln for ln in out), out
    (warn,) = [c for c in checks if c.name == "governance.purge_queue"]
    assert "(1 dlp-remediation: a published credential)" in warn.detail and warn.fix is None, warn
    assert "confirmed upstream deletions" not in warn.detail


def test_a_hold_on_one_source_still_lets_another_sources_queued_purge_run(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """I91's other side: a hold on one source holds only that source's entries; the wait for another
    source's queued purge stays, and `purge --queue` runs it."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    page = "mirror/source/projects/sample.txt.md"
    hold = ["hold", "inbox", "--reason", "matter 9", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    sel = governance.PurgeSelector.parse(f"docs={page}", source_id="source")
    assert governance.enqueue_purge(root, sel, governance.PurgeReason.DLP_REMEDIATION)
    assert any("purge --queue" in w for w in loop.next_step(initialised).waits)
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()
    assert not (initialised.docs_repo / page).exists()


@pytest.mark.parametrize("what", ["a folder", "a fifo"])
def test_the_lock_refuses_anything_not_a_file_with_its_path_never_a_traceback(
    tmp_path: Path, what: str
) -> None:
    """B13 round 26 E38: the acquire's open of a folder raised IsADirectoryError and a fifo's flock
    OSError(EOPNOTSUPP), each a traceback in any command no guard covers; both are LockNotAFileError, an
    OSError naming the lock, which the CLI words as status's lock FAIL."""
    path = tmp_path / "agentsync.lock"
    _make_not_a_file(path, what)
    with pytest.raises(LockNotAFileError) as caught:
        lock_mod.SingleWriterLock(path, "poll").acquire()
    assert caught.value.filename == str(path)


def test_a_link_to_a_folder_at_heartbeat_json_stays_a_warn_the_next_pass_clears(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 26 E39's verifier: a pass's rename replaces a link to a folder at heartbeat.json (the link,
    not its target), so its warn's promise is true there, and only a real folder FAILs."""
    cfg = _synced(initialised)
    hb = expand(initialised.state_paths.heartbeat)
    hb.unlink()
    (hb.parent / "elsewhere").mkdir()
    hb.symlink_to(hb.parent / "elsewhere")
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_OK, out
    assert any(
        ln.startswith("[warn] heartbeat ") and "the next completed pass rewrites it" in ln for ln in out
    )
    assert not [ln for ln in out if ln.startswith("[FAIL] heartbeat ")], out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert stat.S_ISREG(hb.lstat().st_mode)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith(("[warn] heartbeat ", "[FAIL] heartbeat "))], out


@pytest.mark.parametrize("what", ["a symlink loop", "a link through a file"])
def test_a_link_at_heartbeat_json_that_reaches_no_file_is_rewritten_by_the_next_pass(
    initialised: Config, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """B13 round 27 P134 (ruling 15): a loop or a link through a file at heartbeat.json was a status FAIL
    "could not read ... report it" for good, and every sync ended 0 leaving the link. It is the warn whose
    promise is true: the next completed pass rewrites it, a regular file, and status passes it."""
    cfg = _synced(initialised)
    hb = expand(initialised.state_paths.heartbeat)
    hb.unlink()
    _make_not_a_file(hb, what)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_OK, out
    assert any(
        ln.startswith("[warn] heartbeat ") and ln.endswith("the next completed pass rewrites it")
        for ln in out
    ), out
    assert not [ln for ln in out if ln.startswith("[FAIL] heartbeat ") or "report it" in ln], out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert stat.S_ISREG(hb.lstat().st_mode)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_OK and not [
        ln for ln in out if ln.startswith(("[warn] heartbeat ", "[FAIL] heartbeat "))
    ]


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 folder")
@pytest.mark.parametrize("where", ["heartbeat", "holds", "queue", "suppressed", "audit"])
def test_a_shut_folder_at_a_state_file_takes_its_chmod_then_the_move_in_status_and_every_command(
    initialised: Config, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    """B13 round 27 P135 (ruling 15): a 0000 folder at heartbeat.json or a governance file got status's
    agent chmod 700 alone (the open's EACCES came before any kind), after which the next sync still stopped,
    and the governance commands the person's move aside with no chmod first, which macOS refuses. Status and
    every command say the same: the chmod first, then the move aside; followed, the next sync runs clean."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    gov = governance.governance_dir(expand(sp.root))
    path, check = {
        "heartbeat": (expand(sp.heartbeat), "heartbeat"),
        "holds": (gov / "holds.json", "governance.hold"),
        "queue": (gov / "purge-queue.json", "governance.purge_queue"),
        "suppressed": (gov / "suppressed.json", "governance.suppressed"),
        "audit": (gov / "audit.jsonl", "governance.audit"),
    }[where]
    _make_not_a_file(path, "a folder")
    path.chmod(0o000)
    try:
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
        (failed,) = [ln for ln in out if ln.startswith(f"[FAIL] {check} ")]
        first = f"the person runs chmod 700 {doctor._shell_path(path)} first, which is reversible"
        assert rc == cli.EXIT_FAILED and first in failed and "aside, keeping a copy" in failed, failed
        line = "error: state: " + failed.split(" — ", 1)[1]
        for argv in (["sync"], ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal"]):
            capsys.readouterr()
            assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
            assert capsys.readouterr().err.splitlines() == [line], argv
        path.chmod(0o700)  # the words, followed: the chmod, then the move aside
        path.rename(path.with_name(path.name + ".kept"))
    finally:
        if path.exists():
            path.chmod(0o700)
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()


@pytest.mark.parametrize(
    "argv",
    [["checkpoint"], ["accept-deletions", "source"], ["reconcile"], ["materialise"]],
    ids=["checkpoint", "accept-deletions", "reconcile", "materialise"],
)
@pytest.mark.parametrize("where", ["heartbeat folder", "holds folder", "holds fifo"])
def test_every_cycle_command_runs_syncs_guard_of_a_state_file_that_is_not_a_file(
    initialised: Config, capsys: pytest.CaptureFixture[str], argv: list[str], where: str
) -> None:
    """B13 round 27 P43, P136 (one defect; ruling 15): reconcile, accept-deletions, materialise and the
    checkpoint alias ran their cycle over a folder at heartbeat.json or a folder or fifo at holds.json and
    exited 0 with WARNINGs, where sync refuses. Each refuses with status's line and the command's NEXT, exit
    1, records no sync stop and leaves the folder."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    path = expand(sp.heartbeat) if where == "heartbeat folder" else governance._holds_file(expand(sp.root))
    _make_not_a_file(path, where.split()[1].replace("folder", "a folder").replace("fifo", "a fifo"))
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    before = stops.read_text(encoding="utf-8") if stops.exists() else ""
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith(("[FAIL] heartbeat ", "[FAIL] governance.hold "))]
    capsys.readouterr()
    assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
    said = capsys.readouterr()
    warned = (
        [f"warning: `agentsync checkpoint` is deprecated: run `{loop.BIN} sync`"]
        if argv == ["checkpoint"]
        else []
    )
    assert said.err.splitlines() == [*warned, "error: state: " + failed.split(" — ", 1)[1]], said.err
    assert said.out.splitlines()[-1] == loop.NEXT_PREFIX + cli.STATE_MISPLACED_COMMAND_STEP, said.out
    assert (stops.read_text(encoding="utf-8") if stops.exists() else "") == before
    assert path.is_dir() if "folder" in where else stat.S_ISFIFO(path.lstat().st_mode)


@pytest.mark.parametrize("started_by", ["other", "launchd", None])
def test_a_stale_lock_names_a_crash_log_only_where_one_is(
    initialised: Config, started_by: str | None
) -> None:
    """B13 round 26 E12: after an interactive sync was killed, the stale-lock warn told the person to read
    Library/Logs/agentsync/*.err.log, which did not exist. The fix comes from the holder sidecar of the same
    pid: the job's own err.log when it is there; none for a sync started elsewhere; with no sidecar, the log
    folder's err.logs only when there are any."""
    lock = expand(initialised.state_paths.lock)
    lock.parent.mkdir(parents=True, exist_ok=True)
    info = lock_mod.LockInfo(pid=999_999, boot_time=1, started_at="2026-10-23T00:00:00Z", label="poll")
    lock.write_text(info.render() + "\n", encoding="utf-8")
    if started_by is not None:
        holder = {"pid": 999_999, "label": "poll", "started_by": started_by}
        lock_mod._holder_path(lock).write_text(json.dumps(holder), encoding="utf-8")
    log_dir = expand(initialised.log_dir)
    assert not log_dir.exists() or not list(log_dir.glob("*.err.log"))
    (stale,) = doctor._check_lock(initialised)
    assert not stale.ok and "ended without releasing it" in stale.detail, stale
    assert stale.fix is None, stale  # no log there to read
    if started_by == "other":
        return
    log_dir.mkdir(parents=True, exist_ok=True)
    err = log_dir / f"{initialised.launchd_label_prefix}.poll.err.log"
    err.write_text("Traceback\n", encoding="utf-8")
    (stale,) = doctor._check_lock(initialised)
    want = f"read the crash in {err}" if started_by == "launchd" else f"read the crash in {log_dir}/*.err.log"
    assert stale.fix == want, stale


def test_a_state_path_another_account_owns_gets_the_persons_chown(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """X73's reviewer: a lock or heartbeat file still another account's after a chown that was not
    recursive needs the person's ``sudo chown -R`` of the folder."""
    root = expand(sample_config.state_paths.root)
    lock = root / "agentsync.lock"
    lock.write_text("", encoding="utf-8")
    me = os.getuid()
    monkeypatch.setattr(doctor.os, "getuid", lambda: me + 1)
    assert doctor.state_path_fix(root, lock) == doctor.state_folder_fix(root) == doctor._persons_chown(root)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_lock_or_heartbeat_this_account_cannot_open_names_its_own_fix(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 21 Y43: agentsync.lock or heartbeat.json at 0000 gave status the generic "could not read ...
    report it" FAIL, while sync named the lock's ``chmod 600``; the trailing ``status: cannot read the state``
    line said "the state_dir lines say why" over state_dir lines that read [ok]; and the heartbeat added a
    timestamped WARNING. Each FAILs with ``doctor.state_path_fix``'s fix (another account's file: the
    person's chown), the pointer names the line that judges the file, and status logs no WARNING."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    root = Path(os.path.realpath(expand(initialised.state_paths.root)))
    for name, target in (
        ("lock", expand(initialised.state_paths.lock)),
        ("heartbeat", expand(initialised.state_paths.heartbeat)),
    ):
        assert target.exists(), target
        target.chmod(0)
        try:
            for theirs in (False, True):
                capsys.readouterr()
                with monkeypatch.context() as other:
                    if theirs:  # another account's file (a sudo sync's): the person's chown of the folder
                        me = os.getuid()
                        other.setattr(doctor.os, "getuid", lambda me=me: me + 1)
                    rc = cli.main(["status", "--config", cfg])
                    want = doctor.state_path_fix(root, Path(os.path.realpath(target)))
                    mine = f"chmod 600 {doctor._shell_path(target)}"
                    assert want == (doctor._persons_chown(root) if theirs else mine), want
                captured = capsys.readouterr()
                out = captured.out.splitlines()
                assert rc == cli.EXIT_FAILED, out
                (line,) = [ln for ln in out if ln.startswith(f"[FAIL] {name} ")]
                assert line.endswith(f"cannot be opened: Permission denied (fix: {want})"), line
                assert not any("report it" in ln for ln in out if ln.startswith("[FAIL] ")), out
                assert "WARNING" not in captured.err, captured.err
                state_fails = [ln for ln in out if re.match(r"\[FAIL\] state_dir(\.files)? ", ln)]
                assert state_fails or not any("state_dir lines say why" in ln for ln in out), out
                said = [ln for ln in out if "cannot read the state" in ln]
                assert said and all(f"the {name} [FAIL] line says why" in ln for ln in said), out
                # B13 round 25 D12: the file by its name, never "a file", beside a state file that reads
                named = f"{target.name} cannot be opened: Permission denied; the {name} [FAIL] line says why"
                assert all(ln.endswith(named) and "a file cannot be opened" not in ln for ln in said), said
        finally:
            target.chmod(0o600)


def test_source_statuses_warns_a_refused_heartbeat_only_for_a_caller_that_records_none(
    initialised: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 25 D47: no current caller takes the WARNING path (the cycle passes ``refused_said=True``,
    status ``quiet=True``); it is the default, kept so a new caller that records nothing fails loud. The
    docstring says so, and the default still warns."""
    _synced(initialised)
    beat = expand(initialised.state_paths.heartbeat)
    doc = cycle_mod.source_statuses.__doc__ or ""
    assert "which no current caller takes" in " ".join(doc.split()), doc
    beat.chmod(0)
    try:
        with Manifest(initialised.state_paths.db) as manifest, caplog.at_level(logging.DEBUG, "agentsync"):
            now = datetime.now(UTC)
            cycle_mod.source_statuses(initialised, manifest, now=now)
            loud = [r.levelno for r in caplog.records if "heartbeat unreadable" in r.getMessage()]
            caplog.clear()
            cycle_mod.source_statuses(initialised, manifest, now=now, refused_said=True)
            said = [r.levelno for r in caplog.records if "heartbeat unreadable" in r.getMessage()]
    finally:
        beat.chmod(0o600)
    assert loud == [logging.WARNING] and said == [logging.DEBUG], (loud, said)


@pytest.mark.parametrize("state", ["paused", "retired"])
def test_the_sources_line_marks_a_paused_or_retired_source_c3002(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    """B13 round 46 C3002: step 2's ``sources:`` line named a paused or retired folder bare, beside a NEXT
    saying no folder is synced yet. A source that is not live carries its state; live ids stay bare."""
    home = tmp_path / "home"
    folder = home / "Project Alpha"
    folder.mkdir(parents=True)
    extra = 'state = "retired"\nretired_reason = "moved to the archive"\n' if state == "retired" else ""
    table = local_source_table("project-alpha", folder) + (extra or 'state = "paused"\n')
    cfg = home / "sources.toml"
    cfg.write_text(
        f"[agentsync]\ndocs_repo = {toml_string(str(home / 'docs'))}\n"
        + inbox_source_table("inbox", home / "inbox")
        + table,
        encoding="utf-8",
    )
    monkeypatch.setenv(paths.CONFIG_ENV, str(cfg))
    assert load_config(cfg).source("project-alpha").state.value == state
    capsys.readouterr()
    assert cli.main(["init"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.rstrip("\n").splitlines()[-1] == f"sources: inbox, project-alpha ({state})", out


def test_status_and_add_source_over_a_fifo_config_exit_78_and_never_hang_c3307(
    tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 47 C3307 with C3254 and C3290: a FIFO at sources.toml hung status, sync and add-source in a
    plain open; each now refuses it as not a file and exits 78, under its own timeout."""
    import signal  # noqa: PLC0415

    cfg = tmp_path / "sources.toml"
    os.mkfifo(cfg)

    def hung(*_: object) -> None:
        raise TimeoutError("hung on the fifo config")

    for argv in (
        ["status", "--config", str(cfg)],
        ["sync", "--config", str(cfg)],
        ["add-source", str(local_source_dir), "--config", str(cfg)],
    ):
        old = signal.signal(signal.SIGALRM, hung)
        signal.alarm(20)
        try:
            capsys.readouterr()
            rc = cli.main(argv)
            err = capsys.readouterr().err
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        assert rc == cli.EXIT_CONFIG, (argv, rc, err)
        assert "not a file" in err, (argv, err)
    assert stat.S_ISFIFO(os.lstat(cfg).st_mode), "add-source wrote nothing over it"


@pytest.mark.parametrize(
    "kind",
    ["self link", "two-link loop", "link through a file", "link into a mode-000 folder", "dangling link"],
)
def test_status_sync_and_add_source_never_write_over_a_config_link_they_cannot_read_c3469(
    tmp_path: Path, local_source_dir: Path, kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 48 C3469, ruling 225: add-source decided a fresh config by ``exists()``, which follows the
    link, so it wrote a new sources.toml over a looping or dangling link the person had set up, and a link
    into a folder it could not search raised a traceback. Every one is now read by load_config: status, sync
    and add-source exit 78 naming the entry, the link is still a link, and a dangling one is told to mend its
    target, never to run add-source."""
    if os.geteuid() == 0:
        pytest.skip("root reads a mode-000 folder")
    good = tmp_path / "real.toml"
    good.write_text("", encoding="utf-8")
    cfg = tmp_path / "sources.toml"
    if kind == "self link":
        cfg.symlink_to(cfg)
    elif kind == "two-link loop":
        (tmp_path / "other.toml").symlink_to(cfg)
        cfg.symlink_to(tmp_path / "other.toml")
    elif kind == "link through a file":
        cfg.symlink_to(good / "sources.toml")
    elif kind == "link into a mode-000 folder":
        (tmp_path / "locked").mkdir()
        cfg.symlink_to(tmp_path / "locked" / "sources.toml")
        (tmp_path / "locked").chmod(0)
    else:
        cfg.symlink_to(tmp_path / "gone.toml")
    target = cfg.readlink()
    try:
        for argv in (
            ["status", "--config", str(cfg)],
            ["sync", "--config", str(cfg)],
            ["add-source", str(local_source_dir), "--config", str(cfg)],
            ["init", "--config", str(cfg)],  # B13 round 49 C3701: init takes the same lstat check
        ):
            capsys.readouterr()
            rc = cli.main(argv)
            err = capsys.readouterr().err
            assert rc == cli.EXIT_CONFIG, (argv, rc, err)
            if kind == "dangling link":
                assert (
                    f"a link to {target}, which is missing; restore its target or move the link aside" in err
                )
                assert "add-source" not in err, (argv, err)
            else:
                assert "cannot read: " in err, (argv, err)
            assert stat.S_ISLNK(os.lstat(cfg).st_mode) and cfg.readlink() == target, argv
    finally:
        if (tmp_path / "locked").exists():
            (tmp_path / "locked").chmod(0o700)
    assert not (tmp_path / "gone.toml").exists()


@pytest.mark.parametrize("verb", ["init", "add-source"])
def test_a_new_config_under_a_link_to_nothing_is_the_persons_to_move_c3678(
    tmp_path: Path, local_source_dir: Path, verb: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3678's own finding (ruling 237): in the default layout, ``~/agent-context`` a link to
    nothing, init and add-source wrote the template through ``_write_config``, whose ``mkdir`` raised
    FileExistsError, read as a bug in agentsync. The link is refused as ensure_repo refuses it, exit 1, the
    person's to move aside, and nothing is made at its target."""
    ctx = tmp_path / "agent-context"
    ctx.symlink_to(tmp_path / "contoso-gone")
    cfg = ctx / "sources.toml"
    argv = ["init", "--config", str(cfg)]
    if verb == "add-source":
        argv = ["add-source", str(local_source_dir), "--config", str(cfg)]
    capsys.readouterr()
    rc = cli.main(argv)
    out, err = capsys.readouterr()
    assert rc == cli.EXIT_FAILED, (rc, out, err)
    assert (
        f"{ctx}: a symlink to something that does not exist, where sources.toml or a folder above it "
        "belongs; the person moves it aside, keeping a copy"
    ) in err, err
    assert "This is a bug in agentsync" not in out + err
    assert ctx.is_symlink() and not (tmp_path / "contoso-gone").exists()


@pytest.mark.parametrize(
    "entry", ["link to nothing at the docs path", "link to nothing above it", "file above it"]
)
@pytest.mark.parametrize("verb", ["sync", "--json sync", "init", "add-source"])
def test_every_caller_of_ensure_repo_gives_its_refusal_as_exit_1_c3678(
    tmp_path: Path, verb: str, entry: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3678 with C3702 (ruling 237, makes worse True for an add-source precheck): ensure_repo's
    refusals of a link to nothing at or above the docs path (C3466) and of a file above it (C3702) had a test
    in test_gitops.py only. Every caller (sync, --json sync, init, add-source) exits 1 with ensure_repo's own
    line (--json: the failed document carries it), no bug line, the entry left as it was and nothing made at
    its target; add-source keeps its added-then-refused order: the `added source` block is printed and the
    table is in sources.toml, the contract install.sh's MARK and setup_report._added read."""
    ctx = tmp_path / "agent-context"
    repo = ctx / "docs"
    if entry == "link to nothing at the docs path":
        ctx.mkdir()
        repo.symlink_to(tmp_path / "contoso-gone")
        line = (
            f"{repo}: a symlink to something that does not exist, where the docs repo or a folder above it "
            "belongs; the person moves it aside, keeping a copy"
        )
    elif entry == "link to nothing above it":
        ctx.symlink_to(tmp_path / "contoso-gone")
        line = (
            f"{ctx}: a symlink to something that does not exist, where the docs repo or a folder above it "
            "belongs; the person moves it aside, keeping a copy"
        )
    else:
        ctx.write_text("Contoso notes\n", encoding="utf-8")
        line = (
            f"{repo} does not exist and {ctx}, a path above it, is not a folder; the person moves it aside, "
            "keeping a copy, or sets [agentsync] docs_repo to another path"
        )
    folder = tmp_path / "Contoso Plans"
    folder.mkdir()
    (folder / "plan.txt").write_text("plan\n", encoding="utf-8")
    cfg = tmp_path / "sources.toml"
    head = f"[agentsync]\ndocs_repo = {toml_string(str(repo))}\n"
    if verb in ("sync", "--json sync"):
        head += f'\n[[source]]\nid = "plans"\nkind = "local"\npath = {toml_string(str(folder))}\n'
    cfg.write_text(head, encoding="utf-8")
    argv = {
        "sync": ["sync", "--config", str(cfg)],
        "--json sync": ["sync", "--json", "--config", str(cfg)],
        "init": ["init", "--config", str(cfg)],
        "add-source": ["add-source", str(folder), "--config", str(cfg)],
    }[verb]
    capsys.readouterr()
    rc = cli.main(argv)
    out, err = capsys.readouterr()
    assert rc == cli.EXIT_FAILED, (rc, out, err)
    assert "This is a bug in agentsync" not in out + err
    if verb == "--json sync":
        docs = [json.loads(text) for text in err.splitlines()]  # the error document is stderr's
        assert [(d["status"], d["reason"], d["message"]) for d in docs] == [("error", "failed", line)], err
    else:
        assert line in err, err
    if entry == "file above it":
        assert ctx.read_text(encoding="utf-8") == "Contoso notes\n"
    else:
        assert (repo if entry.endswith("docs path") else ctx).is_symlink()
    assert not (tmp_path / "contoso-gone").exists()
    if verb == "add-source":
        assert "added source 'contoso-plans'" in out, out
        assert 'id = "contoso-plans"' in cfg.read_text(encoding="utf-8")


@pytest.mark.parametrize("entry", ["fifo with no reader", "fifo with a reader", "folder"])
def test_a_sync_stop_never_waits_on_or_writes_into_a_log_that_is_not_a_file_ruling_240(
    initialised: Config, entry: str
) -> None:
    """B13 round 49 ruling 240 (C3610's twin): cli._record_sync_stop opened sync-stops.log with a blocking
    open, so a FIFO at its name held the stop until a reader came, and wrote into whatever was there. It
    opens with O_NONBLOCK and writes only into a regular file, read back by fstat: the stop returns at once
    and the entry is left as it is; a regular file still takes the line."""
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    args = argparse.Namespace(config=str(initialised.config_path))
    said = "state: x (fix: chmod 600 x)"
    reader: int | None = None
    if entry == "folder":
        stops.mkdir()
    else:
        os.mkfifo(stops)
        if entry == "fifo with a reader":
            reader = os.open(stops, os.O_RDONLY | os.O_NONBLOCK)
    done = threading.Event()
    worker = threading.Thread(
        target=lambda: (cli._record_sync_stop(args, said, initialised.state_paths.lock), done.set()),
        daemon=True,
    )
    worker.start()
    try:
        assert done.wait(20), f"the stop waited on a {entry}"
        if reader is not None:
            with contextlib.suppress(BlockingIOError):
                assert os.read(reader, 4096) == b"", "nothing written into the fifo"
    finally:
        if reader is not None:
            os.close(reader)
    assert stops.is_dir() if entry == "folder" else stat.S_ISFIFO(os.lstat(stops).st_mode)
    if entry == "folder":
        assert list(stops.iterdir()) == []
    if entry == "folder":
        stops.rmdir()
    else:
        stops.unlink()
    cli._record_sync_stop(args, said, initialised.state_paths.lock)
    assert " sync-stop file=" in stops.read_text(encoding="utf-8")


@pytest.mark.parametrize("verb", ["init", "add-source"])
def test_init_and_add_source_refuse_a_config_in_a_folder_they_cannot_search_c3701(
    tmp_path: Path, local_source_dir: Path, verb: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3701 (turn; ruling 237): init decided a fresh config by ``exists()``, which raises in a
    folder this account cannot search, so an AGENTSYNC_CONFIG there gave `This is a bug in agentsync`. init
    and add-source now share one lstat check (``cli._config_absent``): both exit 78 with load_config's own
    `cannot read` words, as status and sync do, and write nothing."""
    if os.geteuid() == 0:
        pytest.skip("root searches a mode-000 folder")
    locked = tmp_path / "locked"
    locked.mkdir()
    cfg = locked / "sources.toml"
    cfg.write_text("", encoding="utf-8")
    argv = ["init", "--config", str(cfg)]
    if verb == "add-source":
        argv = ["add-source", str(local_source_dir), "--config", str(cfg)]
    locked.chmod(0)
    try:
        capsys.readouterr()
        rc = cli.main(argv)
        out, err = capsys.readouterr()
        statuses = []
        for other in (["status", "--config", str(cfg)], ["sync", "--config", str(cfg)]):
            statuses.append(cli.main(other))
        other_err = capsys.readouterr().err
    finally:
        locked.chmod(0o700)
    assert rc == cli.EXIT_CONFIG, (rc, out, err)
    assert f"{cfg}: cannot read: " in err and "Permission denied" in err, err
    assert "bug in agentsync" not in err + out, err
    assert statuses == [cli.EXIT_CONFIG, cli.EXIT_CONFIG]
    assert f"{cfg}: cannot read: " in other_err  # the same words every reader gives
    assert cfg.read_text(encoding="utf-8") == ""  # nothing written


@pytest.mark.parametrize(("char", "spelled"), [("\u200b", "\\342\\200\\213"), ("\x1b", "\\033")])
def test_add_sources_lines_spell_a_path_as_the_list_does_c3685(
    tmp_path: Path, char: str, spelled: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3685: add-source's `already configured` line printed the configured path raw, so a
    zero-width character or an ESC in a folder's name reached the terminal and the report as it was, while
    step 1's list escapes it. Each path in that line, and in the `added source` note, is spelled as
    doctor.list_spelling spells it (the list's spelling, no mark); the TOML echo and the JSON path stay
    raw."""
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "sources.toml"
    cfg.write_text(f"[agentsync]\ndocs_repo = {toml_string(str(home / 'docs'))}\n", encoding="utf-8")
    folder = tmp_path / f"Contoso{char}Plans"
    folder.mkdir()
    assert cli.main(["add-source", str(folder), "--config", str(cfg)]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(["add-source", str(folder), "--config", str(cfg)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    [line] = [ln for ln in out.splitlines() if ln.startswith("already configured: ")]
    assert f"Contoso{spelled}Plans" in line, line
    assert char not in line and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in line), line
    assert line.endswith(f" in {cfg}"), line


def test_a_sync_over_a_corrupt_heartbeat_warns_of_it_once_c3004(
    initialised: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 46 C3004 (makes worse True for keeping the sync's stderr off install.sh's output): a sync
    over a heartbeat.json holding damaged JSON logged ``heartbeat unreadable`` from the cycle's own read and
    ``is corrupt ...; rewriting it`` from write_heartbeat, one fact twice on stderr. The cycle's read is
    debug, so write_heartbeat's line is the one WARNING; the sync exits 0 and leaves valid JSON. A caller
    that records nothing still warns (the D47 test)."""
    _synced(initialised)
    beat = expand(initialised.state_paths.heartbeat)
    beat.write_text("{bad", encoding="utf-8")
    with caplog.at_level(logging.DEBUG, "agentsync"):
        assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    warned = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and "heartbeat" in r.getMessage()
    ]
    assert len(warned) == 1 and "is corrupt" in warned[0] and "rewriting it" in warned[0], warned
    assert warned[0].count(str(beat)) == 1, warned  # the path once, from read_heartbeat's error (C3216)
    debug = [r.levelno for r in caplog.records if "heartbeat unreadable" in r.getMessage()]
    assert debug and set(debug) == {logging.DEBUG}, debug
    assert isinstance(json.loads(beat.read_text(encoding="utf-8")), dict)
    # every source paused: no write_heartbeat runs, so the pass's own read says it, once (the review's find)
    cfg = initialised.config_path
    cfg.write_text(
        cfg.read_text(encoding="utf-8").replace("[[source]]\n", '[[source]]\nstate = "paused"\n'),
        encoding="utf-8",
    )
    assert all(not s.is_live for s in load_config(cfg).sources)
    beat.write_text("{bad", encoding="utf-8")
    caplog.clear()
    with caplog.at_level(logging.DEBUG, "agentsync"):
        assert cli.main(["sync", "--config", str(cfg)]) == cli.EXIT_OK
    warned = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and "heartbeat" in r.getMessage()
    ]
    assert len(warned) == 1 and "is corrupt" in warned[0], warned
    assert warned[0].count(str(beat)) == 1, warned
    assert "the next sync of a live source rewrites it" in warned[0], warned


def test_fail_steps_docstring_gives_no_stale_count_of_the_persons_kinds() -> None:
    """B13 round 25 D48: "the whole list (447 characters)" went stale when v33 made it 476; no count."""
    assert "447 characters" not in (cli._fail_step.__doc__ or "")
    assert len(doctor.PERSONS_KINDS) != 447


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a mode-400 file")
def test_a_lock_this_account_can_read_but_not_write_fails_status_with_the_fix_sync_names(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 24 B58: agentsync.lock at 0400 passed status ("lock — free", exit 0), whose reads open it
    read-only, while every sync's read-write open stopped on it and its NEXT sent the agent to a [FAIL] line
    status never printed. Status makes the sync's open (no create, no flock) and FAILs it with the fix sync's
    error: state: line names; another account's lock this account can write still passes."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    root = Path(os.path.realpath(expand(initialised.state_paths.root)))
    lock = expand(initialised.state_paths.lock)
    lock.chmod(0o400)
    before = (lock.stat().st_ino, lock.stat().st_mtime_ns)
    try:
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        said = capsys.readouterr()
        whose = setup_report._refused_files(initialised).get("lock")  # not an "unexpected" FAIL in the report
        with monkeypatch.context() as other:  # another account's (a sudo sync's): the person's chown
            me = os.getuid()
            other.setattr(doctor.os, "getuid", lambda me=me: me + 1)
            theirs = {r.name: r for r in doctor._check_lock(initialised)}["lock"]
            chown = doctor._persons_chown(root)
    finally:
        lock.chmod(0o600)
    fix = f"chmod 600 {doctor._shell_path(lock)}"
    assert rc == cli.EXIT_FAILED, out
    (line,) = [ln for ln in out if ln.startswith("[FAIL] lock ")]
    assert line.endswith(f"cannot be opened: Permission denied (fix: {fix})"), line
    assert f"(fix: {fix})" in said.err, said.err
    assert whose == setup_report._AGENTS, whose
    assert not theirs.ok and theirs.fix == chown, theirs
    # nothing locked, replaced or written: "st_size == 0 or" was always true, as the release empties the lock,
    # so a status that leaked a flock passed (B13 round 25 D49); an O_CREAT on a lock already there shows
    # nothing, so none is claimed
    assert SingleWriterLock.is_held(lock) is False
    assert (lock.stat().st_ino, lock.stat().st_mtime_ns) == before
    with monkeypatch.context() as other:  # another account's lock that this one can write: sync runs
        me = os.getuid()
        other.setattr(doctor.os, "getuid", lambda me=me: me + 1)
        assert {r.name: r for r in doctor._check_lock(initialised)}["lock"].ok
        # nor does the report list it, or another account's heartbeat a sync reads and replaces (lane P's
        # B105): by the open a sync makes, never the owner alone
        expand(initialised.state_paths.heartbeat).chmod(0o644)
        listed = setup_report._refused_files(initialised)
        assert "lock" not in listed and "heartbeat" not in listed, listed


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_governance_file_this_account_cannot_open_is_named_in_words_with_its_check(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 21 Y45: holds.json (or purge-queue.json) at 0000 made status say ``cannot read the state:
    GovernanceError: ...``, a Python class name the setup report copied into its Loop line: ``_unread_words``
    missed an AgentSyncError caused by a PermissionError. It says the file's name and the system's words, and
    points at the check whose line FAILs, never one that passed."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    root = expand(initialised.state_paths.root)
    for check, target, body in (
        ("governance.hold", governance._holds_file(root), '{"holds": []}\n'),
        ("governance.purge_queue", governance._queue_file(root), '{"queue": []}\n'),
    ):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        target.chmod(0)
        try:
            capsys.readouterr()
            rc, out = _status(cfg, capsys)
        finally:
            target.chmod(0o600)
        assert rc == cli.EXIT_FAILED, out
        said = [ln for ln in out if ln.startswith(cli.STATUS_PARTLY_UNREAD)]  # C937's partial-read head
        want = f"{target.name} cannot be opened: Permission denied; the {check} [FAIL] line says why"
        assert said and all(ln.endswith(want) for ln in said), said
        assert not any("Error:" in ln for ln in said), said
        (fail,) = [ln for ln in out if ln.startswith(f"[FAIL] {check} ")]
        assert fail.endswith(f"(fix: chmod 600 {doctor._shell_path(Path(os.path.realpath(target)))})"), fail
        target.unlink()


def test_a_foreground_sync_that_breaks_a_stale_lock_says_it_once(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 21 Y27: a sync over a lock file holding "not a lock body" printed a timestamped ``WARNING
    agentsync.ops.lock: ... breaking stale lock left by 'not a lock body'`` line and then its own note saying
    the same; the note alone is left."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    expand(initialised.state_paths.lock).write_text("not a lock body\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    captured = capsys.readouterr()
    assert "WARNING agentsync.ops.lock" not in captured.err and "not a lock body" not in captured.err, (
        captured
    )
    assert "  note: a stale lock from a dead run was broken; every source ran a full pass" in captured.out


def test_a_foreground_sync_that_breaks_a_stale_lock_and_then_stops_says_it_once(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 22 Z89: a foreground sync that broke a stale lock and then raised said nothing of the break
    below -vv: the note is in the report, which a raise never prints, the lock's own line is DEBUG for a run
    the job did not start, and release empties the file. It says so once on stderr, never "every source ran
    a full pass" (none may have run); the job's run, whose err.log keeps the WARNING, adds nothing."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    lock = expand(initialised.state_paths.lock)

    real_manifest = cycle_mod.Manifest

    def stop(db: Path) -> Manifest:  # each sync's second open, the cycle's, under the lock
        opened.append(db)
        if len(opened) % 2 == 0:
            raise KeyboardInterrupt
        return real_manifest(db)

    opened: list[Path] = []
    monkeypatch.setattr(cycle_mod, "Manifest", stop)
    note = "note: a stale lock from a dead run was broken; this sync stopped before it finished"
    lock.write_text("not a lock body\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == 130
    captured = capsys.readouterr()
    assert captured.err.count(note) == 1 and "interrupted" in captured.err, captured.err
    assert "every source ran a full pass" not in captured.err + captured.out, captured
    assert "WARNING agentsync.ops.lock" not in captured.err, captured.err
    # no stale lock, no note
    assert cli.main(["sync", "--config", cfg]) == 130
    assert note not in capsys.readouterr().err
    # the job's run: its err.log keeps the lock's WARNING, so no note
    monkeypatch.setattr(cli.launchd, "started_by_our_job", lambda c: True)
    lock.write_text("not a lock body\n", encoding="utf-8")
    assert cli.main(["sync", "--config", cfg]) == 130
    assert note not in capsys.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-000 folder")
def test_a_raise_after_the_lock_is_taken_releases_it_and_an_unsearchable_log_folder_syncs(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 23 A53, A81: the log rotation and the client's setup ran after the lock was taken but outside
    the try whose finally releases it, so ~/Library/Logs at 0000 ended a sync on a raw traceback and left the
    lock's body to the next sync, which broke it as stale and ran every source as a full pass."""
    cfg = str(initialised.config_path)
    lock = expand(initialised.state_paths.lock)
    above = expand(initialised.log_dir).parent
    above.mkdir(parents=True, exist_ok=True)
    above.chmod(0)
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    finally:
        above.chmod(0o700)
    assert lock.read_text(encoding="utf-8") == ""
    capsys.readouterr()
    stale = "a stale lock from a dead run was broken"
    for step in ("rotate_logs", "_make_client"):

        def broke(*_args: object, _step: str = step, **_kwargs: object) -> None:
            raise RuntimeError(f"{_step} broke")

        monkeypatch.setattr(cycle_mod, step, broke)
        with pytest.raises(RuntimeError, match=f"{step} broke"):
            cycle_mod.run_cycle(initialised, mode=CycleMode.POLL)
        monkeypatch.undo()
        assert lock.read_text(encoding="utf-8") == "", step
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
        captured = capsys.readouterr()
        assert stale not in captured.err + captured.out, (step, captured)


def test_a_manifest_a_sync_holds_is_no_fail(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    """The other side of T12: a manifest another process holds in a write transaction is no state_dir.manifest
    [FAIL]; neither is a healthy one. In WAL mode (the manifest's) a writer does not block the probe's read
    at all, so a rollback-journal copy under the same lock proves the busy half: its read raises SQLITE_BUSY
    (code 5), which is still no FAIL (B13 round 17 U70: the WAL case alone never saw a busy manifest)."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    db = initialised.state_paths.db
    assert doctor.manifest_unreadable(db) is None
    holder = sqlite3.connect(db, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        assert doctor.manifest_unreadable(db) is None
        assert doctor._check_manifest_readable(db) == []
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    copy = db.with_name("busy.sqlite")
    src, dst = sqlite3.connect(db), sqlite3.connect(copy)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")
    finally:
        src.close()
        dst.close()
    holder = sqlite3.connect(copy, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        probe = sqlite3.connect(f"file:{copy}?mode=ro", uri=True, timeout=0.5)
        try:
            with pytest.raises(sqlite3.OperationalError) as busy:
                probe.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            probe.close()
        assert busy.value.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY, busy.value  # the lock is real
        assert doctor.manifest_unreadable(copy) is None
        assert doctor._check_manifest_readable(copy) == []
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if "state_dir.manifest" in ln], out
    damaged = db.with_name("damaged.sqlite")
    damaged.write_bytes(db.read_bytes()[:100] + bytes(4096 - 100))  # the header, then no schema page
    exc = doctor.manifest_unreadable(damaged)
    assert exc is not None and exc.sqlite_errorcode == 11, exc
    empty = db.with_name("empty.sqlite")
    empty.write_bytes(b"")
    assert doctor.manifest_unreadable(empty) is None
    # an intact header over a damaged schema page: the probe reads the schema, as every open does (review)
    page_one = db.with_name("page-one.sqlite")
    broken = bytearray(db.read_bytes())
    broken[100:400] = b"\xff" * 300
    page_one.write_bytes(bytes(broken))
    exc = doctor.manifest_unreadable(page_one)
    assert exc is not None and doctor.unreadable_code(exc), exc


def _drop_block(cfg: Path, sid: str, retire: bool = False) -> None:
    """Delete (or retire, with a reason) the [[source]] block of ``sid`` in sources.toml, as a hand edit."""
    text = cfg.read_text(encoding="utf-8")
    head, *blocks = text.split("[[source]]")
    kept = []
    for b in blocks:
        if f'id = "{sid}"' not in b:
            kept.append(b)
        elif retire:
            kept.append(
                b.replace(
                    f'id = "{sid}"\n', f'id = "{sid}"\nstate = "retired"\nretired_reason = "moved"\n', 1
                )
            )
    cfg.write_text("[[source]]".join([head, *kept]), encoding="utf-8")


@pytest.mark.parametrize("retire", [False, True])
def test_a_mirrored_source_whose_block_is_deleted_fails_status_as_the_persons(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str], retire: bool
) -> None:
    """B13 round 15 S7: with a mirrored source's [[source]] block deleted from sources.toml, status and doctor
    reported no [FAIL] and status's NEXT sent the agent to a sync, while every sync refused the config (exit
    78) and printed no NEXT. Doctor's config.vanished_sources check fails in the sync's own words, and its fix
    is the person's, so status's NEXT says so. A block set to retired, before the sync that retires it, is
    still configured: no [FAIL], and that sync runs and tombstones its pages."""
    second = tmp_path / "beta"
    (second / "notes").mkdir(parents=True)
    (second / "notes" / "plan.txt").write_text("The plan.\n", encoding="utf-8")
    cfg = str(initialised.config_path)
    assert cli.main(["add-source", str(second), "--config", cfg]) == cli.EXIT_OK
    [beta] = [
        s.id for s in load_config(initialised.config_path).sources if s.path and Path(s.path).name == "beta"
    ]
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    _drop_block(initialised.config_path, beta, retire=retire)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    fails = [ln for ln in out if ln.startswith("[FAIL] config.vanished_sources")]
    if retire:
        assert not fails, out
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()
        with Manifest(initialised.state_paths.db) as m:
            assert not m.present_counts().get(beta), "the retiring sync tombstoned its pages"
        return
    assert rc == cli.EXIT_FAILED and len(fails) == 1, out
    assert f"source '{beta}' (1 file) is mirrored but no longer in sources.toml" in fails[0], fails
    # B13 round 17 U9, U25, U46: its folder is still here and add-source derives the same id for it
    root = canonical_source_root(second)
    add_back = f'; or add its folder again, under the same id: {loop.BIN} add-source "{root}"'
    assert fails[0].endswith(f"(fix: {cycle_mod.VANISHED_FIX}{add_back})"), fails
    assert out[0] == f"NEXT: the config.vanished_sources check failed: {PERSONS_STEP}", out[0]
    assert cli.main(["doctor", "--config", cfg]) == cli.EXIT_FAILED
    assert any(ln.startswith("[FAIL] config.vanished_sources") for ln in capsys.readouterr().out.splitlines())
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_CONFIG
    err = capsys.readouterr().err
    assert (
        f"source '{beta}' (1 file) is mirrored but no longer in sources.toml; retirement is explicit: " in err
    )
    assert f"put the [[source]] block back with {RETIRE_ADVICE}, or restore it" in err, err


@pytest.mark.parametrize("case", ["default-id", "custom-id", "root-gone", "renamed-id", "unreadable"])
def test_the_vanished_sources_fix_names_the_re_add_only_where_it_adds_the_same_id(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """B13 round 17 U9, U25, U46: step 1's NEXT offers to add a vanished source's folder again (one
    --source-local, which runs add-source and restores the same id), while step 2's [FAIL] fix named only
    putting the [[source]] block back. The fix now ends with the add-source command for the folder, by the
    rule install.sh's vanished_folders uses: the manifest's recorded root is a folder here and add-source
    derives the vanished id for it. A custom id (add-source would derive another, mirroring the folder twice
    and leaving the refusal) or a root that is gone keeps the block-only fix. The person's start stays.
    Review: an id renamed in sources.toml leaves its folder configured (add-source would only say so), and a
    root under a folder this process may not read must not drop the FAIL itself: both keep the plain fix."""
    gate = tmp_path / "gate"
    folder = gate / "Project Delta"
    (folder / "notes").mkdir(parents=True)
    (folder / "notes" / "plan.txt").write_text("The plan.\n", encoding="utf-8")
    cfg = str(initialised.config_path)
    assert cli.main(["add-source", str(folder), "--config", cfg]) == cli.EXIT_OK
    [sid] = [s.id for s in load_config(initialised.config_path).sources if s.path == folder]
    if case == "custom-id":
        text = initialised.config_path.read_text(encoding="utf-8")
        initialised.config_path.write_text(text.replace(f'id = "{sid}"', 'id = "delta-x"'), encoding="utf-8")
        sid = "delta-x"
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    if case == "renamed-id":
        text = initialised.config_path.read_text(encoding="utf-8")
        initialised.config_path.write_text(text.replace(f'id = "{sid}"', 'id = "delta-y"'), encoding="utf-8")
    else:
        _drop_block(initialised.config_path, sid, retire=False)
    if case == "root-gone":
        shutil.rmtree(folder)
    capsys.readouterr()
    if case == "unreadable":
        gate.chmod(0)
    try:
        rc, out = _status(cfg, capsys)
    finally:
        gate.chmod(0o700)
    [fail] = [ln for ln in out if ln.startswith("[FAIL] config.vanished_sources")]
    fix = fail.split(" (fix: ", 1)[1]
    assert rc == cli.EXIT_FAILED and fix.startswith("put the [[source]] block back "), fail
    assert doctor.is_persons_fix(fix)
    # B13 round 18 V7: the sync's refusal ends with the same add-back as doctor's fix, or with none
    if case != "unreadable":
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_CONFIG
        err = capsys.readouterr().err.strip()
        assert err.startswith("configuration error: ") and cycle_mod.VANISHED_ADVICE in err, err
        assert err.endswith(cycle_mod.VANISHED_ADVICE + fix.removeprefix(cycle_mod.VANISHED_FIX)[:-1]), err
    if case != "default-id":
        assert fix == f"{cycle_mod.VANISHED_FIX})" and "add-source" not in fix, fail
        return
    assert sid == "project-delta"
    cmd = f'{loop.BIN} add-source "{canonical_source_root(folder)}"'
    assert fix == f"{cycle_mod.VANISHED_FIX}; or add its folder again, under the same id: {cmd})", fail
    assert err.endswith(f"or restore it; or add its folder again, under the same id: {cmd}"), err
    # the command it names clears the refusal: the same id comes back, and the sync runs
    assert cli.main(["add-source", str(folder), "--config", cfg]) == cli.EXIT_OK
    assert sid in [s.id for s in load_config(initialised.config_path).sources]
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if "config.vanished_sources" in ln and ln.startswith("[FAIL]")], out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK


def test_the_vanished_sources_fix_offers_each_folder_and_says_which_when_not_all_have_one() -> None:
    """The several-source forms of the add-back clause (B13 round 17 U46: one --source-local per folder)."""
    a, b = Path("/Users/x/Project Delta"), Path("/Users/x/Gamma")
    both = doctor.vanished_fix([a, b], every=True)
    assert both.endswith(
        f'; or add their folders again, under the same id: {loop.BIN} add-source "{a}", '
        f'then {loop.BIN} add-source "{b}"'
    ), both
    assert doctor.vanished_fix([a], every=False).startswith(
        f"{cycle_mod.VANISHED_FIX}; or add the folder still here again, under the same id: "
    )
    assert doctor.vanished_fix([], every=False) == cycle_mod.VANISHED_FIX


def test_under_install_sh_the_vanished_sources_add_back_is_one_source_local_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B13 round 18 V7, V8: under install.sh (AGENTSYNC_NO_NEXT_HINT=1) the add-back names install.sh's own
    --source-local, as step 1's NEXT does, one run for every folder, each shown as install.sh's shown_arg
    shows it, so step 1's NEXT and the [FAIL] line beside it name one command; elsewhere add-source stays."""
    a, b = Path("/Users/x/Project Delta"), Path("/Users/x/Gamma")
    monkeypatch.setenv(cli.NO_NEXT_HINT_ENV, "1")
    assert doctor.vanished_fix([a, b], every=True) == (
        f"{cycle_mod.VANISHED_FIX}; or add their folders again, under the same id: {loop.INSTALL_SH} "
        f'--source-local "{a}" --source-local "{b}"'
    )
    monkeypatch.delenv(cli.NO_NEXT_HINT_ENV)
    assert f'{loop.BIN} add-source "{a}"' in doctor.vanished_fix([a], every=True)


@pytest.mark.parametrize(
    "folder",
    ['/Users/x/Q$1 `id` \\ "Plans"', "/Users/x/Plain Folder", "/Users/x/Hi! there", "/Users/x/T\tab"],
)
def test_the_add_backs_folder_is_shown_as_install_shs_shown_arg_shows_it(folder: str) -> None:
    """B13 round 18 V7, V8 (lane P's parity test): ``cycle._shown_arg`` is install.sh's ``shown_arg``, read
    from install.sh and run under /bin/bash: the same text, which a shell reads back as the folder."""
    text = (Path(__file__).parents[1] / "scripts" / "install.sh").read_text(encoding="utf-8")
    m = re.search(r"^shown_arg\(\) \{\n.*?^\}\n", text, re.M | re.S)
    q = re.search(r"^q_word\(\) \{\n.*?^\}\n", text, re.M | re.S)  # which shown_arg calls (ruling 203)
    assert m is not None and q is not None
    shown = subprocess.run(
        ["/bin/bash", "-c", q.group(0) + m.group(0) + 'shown_arg "$1"', "bash", folder],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    ).stdout
    if "!" not in folder and folder.isprintable():
        assert cycle_mod._shown_arg(folder) == shown
    for form in (shown, cycle_mod._shown_arg(folder)):
        back = subprocess.run(
            ["/bin/bash", "-c", f"printf %s {form}"], capture_output=True, text=True, check=True
        ).stdout
        assert back == folder, form


@pytest.mark.parametrize("func", ["shown_arg", "q_word"])
@pytest.mark.parametrize(
    "folder", ["/Users/x/Kaigi\u3000Shiryo", "/Users/x/Nel\u0085x", "/Users/x/\u65e5\u672c"]
)
def test_install_shs_shown_arg_writes_a_word_a_copy_keeps_under_utf8_c2944(folder: str, func: str) -> None:
    """B13 round 45 ruling 193, C2944: under en_US.UTF-8, bash 3.2's %q escaped one continuation byte of
    U+3000 or U+0085 and left the rest raw, so shown_arg's word was no UTF-8 text and a copy changed it.
    shown_arg writes its $'..' form under C: ASCII, strict UTF-8, read back by bash as the folder. B13 round
    46 ruling 203 (C3080 with C3089 and C3103): q_word, which shown_arg calls, writes every other word
    install.sh writes or prints with %q the same way, a CJK name too, and both give one word."""
    text = (Path(__file__).parents[1] / "scripts" / "install.sh").read_text(encoding="utf-8")
    m = re.search(r"^shown_arg\(\) \{\n.*?^\}\n", text, re.M | re.S)
    q = re.search(r"^q_word\(\) \{\n.*?^\}\n", text, re.M | re.S)
    assert m is not None and q is not None
    shown = subprocess.run(
        ["/bin/bash", "-c", q.group(0) + m.group(0) + func + ' "$1"', "bash", folder],
        capture_output=True,
        check=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "en_US.UTF-8", "LANG": "en_US.UTF-8"},
    ).stdout.decode("utf-8")
    assert shown.isascii() and shown.startswith("$'"), shown
    back = subprocess.run(["/bin/bash", "-c", f"printf %s {shown}"], capture_output=True, check=True).stdout
    assert back == folder.encode("utf-8"), shown


def test_the_vanished_source_check_says_nothing_before_the_first_sync(
    initialised: Config, tmp_path: Path
) -> None:
    """B13 round 15 S7: no manifest yet, no line (the manifest checks report one that cannot be read)."""
    fresh = dataclasses.replace(initialised, state_dir=tmp_path / "no-state")
    assert not fresh.state_paths.db.exists()
    assert doctor._check_vanished_sources(fresh) == []


def test_status_names_a_persons_fail_fix_as_theirs_and_sync_keeps_its_next(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 14 Q1, Q9, Q33: a synced folder renamed away made status's NEXT "do what the fix on its
    [FAIL] line below says" for a fix of "fix path in [[source]] ...", a sources.toml edit that v22 step 2 and
    install.sh's NEXT leave to the person. Its NEXT now names the fix as the person's; sync's NEXT is not
    status's (it mirrors the folders that are there and names the gone one in a WAITING ON YOU line)."""
    cfg = _synced(initialised)
    src = initialised.sources[0]
    assert src.path is not None
    root = Path(src.path).expanduser()
    root.rename(root.with_name(root.name + " renamed"))
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED
    fix = f'(fix: fix path in [[source]] id = "{src.id}"'
    assert any(fix in ln for ln in out if ln.startswith("[FAIL]"))
    assert out[0] == f"NEXT: the source.{src.id}.listable check failed: {PERSONS_STEP}", out[0]
    assert not any("do what the fix" in ln for ln in out)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    synced = capsys.readouterr().out.splitlines()
    assert not any("check failed" in ln for ln in synced if ln.startswith("NEXT: "))
    assert any(ln.startswith("WAITING ON YOU: ") and src.id in ln for ln in synced)


def test_status_puts_the_agents_own_fail_fix_before_a_persons(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 14 Q1: NEXT names only the first FAIL, so a check the agent fixes by a re-run (here one that
    ran out of time) comes before a person's fix in either order, and keeps "do what the fix ... says"."""
    cfg = _synced(initialised)
    capsys.readouterr()
    again = doctor.CheckResult(
        "pandoc", False, "timed out", doctor.Severity.ERROR, fix="run the same install.sh command again"
    )
    person = doctor.CheckResult(
        "source.x.listable", False, "gone", doctor.Severity.ERROR, fix='fix path in [[source]] id = "x"'
    )
    monkeypatch.setattr(cli, "_extra_checks", lambda config, *, offline=False: [])
    for fake in ([again], [person, again], [again, person]):

        def run(
            config: Config, *, fake: list[doctor.CheckResult] = fake, **_: object
        ) -> list[doctor.CheckResult]:
            return list(fake)

        monkeypatch.setattr(doctor, "run_checks", run)
        rc, out = _status(cfg, capsys)
        assert rc == cli.EXIT_FAILED
        assert out[0] == "NEXT: the pandoc check failed: do what the fix on its [FAIL] line below says", fake
    monkeypatch.setattr(
        doctor, "run_checks", lambda config, *, tcc_canary=True, loop_checks=None, loop_waits=None: [person]
    )
    assert _status(cfg, capsys)[1][0] == f"NEXT: the source.x.listable check failed: {PERSONS_STEP}"


@pytest.mark.parametrize(
    "case", ["rosetta", "native", "native-bad-cpu", "native-timeout", "configured", "not-absolute", "wheel"]
)
def test_status_names_the_pandoc_fix_that_is_the_persons_as_theirs(
    case: str, initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 15 S53, S47: the bundled pandoc on a Mac without Rosetta failed with "Rosetta is yours to
    install, not a setup step ...", and the operator's native copy with "replace or remove <that copy> ...",
    yet status's NEXT said "do what the fix on its [FAIL] line below says": an install the setup prompt does
    not let the agent make, and a delete of a program the operator installed. Both are the person's now. A
    native copy that ran out of time keeps the agent's re-run first, and its line names the copy as theirs
    only once the same line comes back. B13 round 17 U79, U80: a configured or not-absolute pandoc_path's
    fix is a [convert] edit only, the person's; the bundled pandoc's starts with the agent's install.sh
    re-run and names the [convert] edit as the person's after it, so it stays the agent's step."""
    cfg = _synced(initialised)
    copy = Path.home() / ".local/share/agentsync/pandoc/3.9-arm64/bin/pandoc"
    copy.parent.mkdir(parents=True)
    copy.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    copy.chmod(0o755)
    kind = {"rosetta": "wheel", "wheel": "wheel", "configured": "configured", "not-absolute": "configured"}
    route = (Path("bin/pandoc") if case == "not-absolute" else copy, kind.get(case, "native"))
    monkeypatch.setattr(doctor, "_pandoc_route", lambda config: route)
    real_run = doctor._run

    def run(argv: Sequence[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        if argv[0] != str(copy):
            return real_run(argv, timeout)
        if case == "native-timeout":
            raise subprocess.TimeoutExpired(list(argv), timeout)
        if case in ("native", "configured", "wheel"):
            return subprocess.CompletedProcess(list(argv), 3, "", "broken")
        raise OSError(doctor._EBADARCH, "Bad CPU type in executable")

    monkeypatch.setattr(doctor, "_run", run)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    [line] = [ln for ln in out if ln.startswith("[FAIL] pandoc")]
    assert rc == cli.EXIT_FAILED
    if case == "native-timeout":
        assert out[0] == "NEXT: the pandoc check failed: do what the fix on its [FAIL] line below says", line
        assert "if this line comes back: show the person this line: the native pandoc copy at " in line
        assert "is theirs to replace or remove" in line
    elif case == "wheel":
        assert out[0] == "NEXT: the pandoc check failed: do what the fix on its [FAIL] line below says", line
        assert f"(fix: run {doctor.INSTALL_SH} again (" in line
        assert "; if this line comes back after that, show the person this line: setting [convert] " in line
    else:
        assert out[0] == f"NEXT: the pandoc check failed: {PERSONS_STEP}", (out[0], line)
        assert not any("do what the fix" in ln for ln in out)


def test_a_refused_governance_value_leaves_the_loop_lines_archive_not_read_with_no_warning(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 18 V20: with a [governance] value that does not pass, status printed a raw timestamped
    ``WARNING agentsync.loop: loop: cannot read archive: ...`` line and the loop line's ``archive ?``. The
    [FAIL] governance.config line gives the words: the part says why it is not read, and no warning comes."""
    cfg = _synced(initialised)
    path = initialised.config_path
    path.write_text(path.read_text(encoding="utf-8") + '\n[governance]\nhistory_days = "thirty"\n', "utf-8")
    capsys.readouterr()
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_FAILED
    got = capsys.readouterr()
    [line] = [ln for ln in got.out.splitlines() if ln.startswith("loop: ")]
    assert line.endswith(" · archive not read (the configuration is refused)"), line
    assert "WARNING agentsync.loop" not in got.err and "archive ?" not in got.out, got.err


@pytest.mark.parametrize("breakage", ["governance", "schema"])
def test_status_prints_every_check_when_its_state_cannot_be_read(
    breakage: str, initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A broken [governance] or a newer-schema manifest is a FAIL line, never an empty status."""
    cfg = _synced(initialised)
    if breakage == "governance":
        path = initialised.config_path
        path.write_text(path.read_text(encoding="utf-8") + '\n[governance]\nhistory_days = "x"\n', "utf-8")
    else:
        with sqlite3.connect(initialised.state_paths.db) as conn:
            conn.execute("UPDATE meta SET value = '999' WHERE key = 'manifest_schema_version'")
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    checks = [ln for ln in out if re.match(r"\[(ok  |info|warn|FAIL)\] ", ln)]
    assert len(checks) > 15 and any(ln.startswith("loop: ") for ln in out), out
    if breakage == "governance":
        assert rc == cli.EXIT_FAILED and any(ln.startswith("[FAIL] governance.config") for ln in checks)
        said = f"{cli.STATUS_PARTLY_UNREAD}the configuration is refused: the governance.config [FAIL] line"
        assert any(ln.startswith(said) for ln in out)
        # B13 round 18 V10: only the lines that need [governance] go; the manifest's still print
        assert any(ln.startswith("last runs: ") for ln in out) and not any(
            ln.startswith("retention:") for ln in out
        )
    monkeypatch.setenv(loop.NO_NEXT_HINT_ENV, "1")
    assert cli.main(["doctor", "--config", cfg]) == rc
    alias = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("[")]
    assert [ln.split(" — ")[0] for ln in alias] == [ln.split(" — ")[0] for ln in checks], "ages may tick"


def test_the_doctor_alias_prints_no_status_or_policy_detail(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """install.sh copies doctor's output into install.out, whose tail setup-report embeds: no label names."""
    cfg = _synced(initialised)
    capsys.readouterr()
    queued = governance.QueuedPurge(
        governance.PurgeSelector(path_glob="*"), governance.PurgeReason.OPERATOR, ""
    )
    monkeypatch.setattr(governance, "pending_purges", lambda root: [queued])
    _status(cfg, capsys)
    for argv, env in ((["doctor"], None), (["doctor"], "1"), (["status"], "1")):
        if env is None:
            monkeypatch.delenv(loop.NO_NEXT_HINT_ENV, raising=False)
        else:
            monkeypatch.setenv(loop.NO_NEXT_HINT_ENV, env)
        cli.main([*argv, "--config", cfg])
        out = capsys.readouterr().out
        assert "exclude_label_names" not in out and "queued purges: " not in out, (argv, env)
        assert "(run " not in out, (argv, env)
        assert "[ok  ] " in out and "loop: skill " in out
    monkeypatch.delenv(loop.NO_NEXT_HINT_ENV, raising=False)
    cli.main(["policy", "show", "--config", cfg])
    out = capsys.readouterr().out
    assert "  exclude_label_names: -" in out
    assert "queued purges: 1 (preview with `~/.local/bin/agentsync purge --queue --dry-run` before" in out


def test_a_failed_skill_write_is_a_fail(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = str(initialised.config_path)
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_OK and any(
        re.match(r"\[info\] skill +— missing: the next sync writes it", ln) for ln in out
    )
    _synced(initialised)
    (path,) = skill.skill_paths()
    path.write_text("an older skill\n", encoding="utf-8")
    path.parent.chmod(0o500)
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, "a skill write failure never fails a sync"
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
        assert rc == cli.EXIT_FAILED
        assert out[0].startswith("NEXT: the agentsync-docs skill is missing or out of date")
        (fail,) = [ln for ln in out if ln.startswith("[FAIL] skill ")]
        assert "stale although a sync ran with this build" in fail and fail.endswith(
            "(fix: make that folder writable, then run `~/.local/bin/agentsync sync`)"
        )
        later = datetime.now(UTC) + timedelta(hours=1)
        monkeypatch.setattr(cli, "_build_installed_at", lambda: later)
        rc, out = _status(cfg, capsys)
        assert rc == cli.EXIT_OK, "a build installed after the last sync: that sync could not write it"
        assert any(re.match(r"\[info\] skill +— stale: the next sync writes it", ln) for ln in out)
    finally:
        path.parent.chmod(0o700)


def test_a_skill_copy_no_sync_wrote_is_never_a_fail(
    initialised: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Synced without CLAUDE_CONFIG_DIR, checked with it set: that copy is the next sync's to write."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    cfg = _synced(initialised)
    capsys.readouterr()
    extra = tmp_path / "other-config"
    extra.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(extra))
    monkeypatch.setattr(cli, "_build_installed_at", lambda: datetime.now(UTC) - timedelta(days=1))
    rc, out = _status(cfg, capsys)
    (line,) = [ln for ln in out if " skill " in ln and ln.startswith("[")]
    assert rc == cli.EXIT_OK and line.startswith("[info] skill "), line
    assert f"missing {extra / 'skills' / skill.SKILL_NAME / 'SKILL.md'}" in line
    assert str(skill.skill_paths()[0]) not in line, "only the copy that is off is named"


def test_status_with_no_folder_source_is_a_next_line_and_exit_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["init", "--config", str(cfg)]) == 0
    skill.write_skill(load_config(cfg).docs_repo)
    init_out = capsys.readouterr().out.splitlines()
    assert init_out[-1] == (
        "sources: no folder yet besides the inbox; run ~/.local/bin/agentsync add-source <folder>"
    )
    rc, out = _status(str(cfg), capsys)
    assert rc == cli.EXIT_OK and not any(ln.startswith("[FAIL]") for ln in out)
    assert out[0].startswith("NEXT: no folder is synced yet: ") and "add-source" in out[0]
    assert not [ln for ln in out if "source.inbox" in ln and not ln.startswith("[ok  ]")], out


def test_a_fresh_empty_inbox_raises_no_warning_in_status_or_doctor(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K05: the inbox every config now has is empty until a file is dropped in; after a complete
    sync neither status nor the doctor alias reports it as anything but OK."""
    cfg = _synced(initialised)
    capsys.readouterr()
    for verb in ("status", "doctor"):
        rc = cli.main([verb, "--config", cfg])
        out = capsys.readouterr().out.splitlines()
        (line,) = [ln for ln in out if ln.startswith("[") and " source.inbox.listable " in ln]
        assert line.startswith("[ok  ]") and "is empty" in line, (verb, line)
        assert rc == cli.EXIT_OK, (verb, out)


def test_status_warns_when_the_checkout_moved_past_the_installed_commit(
    initialised: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout = tmp_path / "checkout"
    (checkout / ".git" / "refs" / "heads").mkdir(parents=True)
    (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (checkout / ".git" / "packed-refs").write_text(
        f"# pack-refs\n{'b' * 40} refs/heads/main\n", encoding="utf-8"
    )
    stamp = tmp_path / "stamp"
    stamp.write_text(f"commit={'a' * 12} source={checkout}\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_install_stamp", lambda: stamp)
    cfg = str(initialised.config_path)
    rc, out = _status(cfg, capsys)
    (line,) = [ln for ln in out if " install.commit " in ln]
    assert rc == cli.EXIT_OK and line.startswith("[warn] install.commit ")
    assert f"installed from {'a' * 12}, but the checkout at {checkout} is at {'b' * 12}" in line
    assert line.endswith(f"(fix: re-run install.sh ({checkout}/scripts/install.sh))")
    (checkout / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n", encoding="utf-8")
    (line,) = [ln for ln in _status(cfg, capsys)[1] if " install.commit " in ln]
    assert line.startswith("[ok  ] install.commit ")
    monkeypatch.setattr(cli, "_install_stamp", lambda: tmp_path / "none")
    assert not [ln for ln in _status(cfg, capsys)[1] if " install.commit " in ln], "no stamp: no check"


def test_status_runs_the_tcc_canary_only_after_a_tcc_event_or_before_any_run(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[bool] = []
    real = doctor.run_checks

    def spy(
        config: Config,
        *,
        tcc_canary: bool = True,
        loop_checks: Sequence[str] | None = None,
        loop_waits: Mapping[str, int] | None = None,
    ) -> list[doctor.CheckResult]:
        seen.append(tcc_canary)
        return real(config, tcc_canary=tcc_canary, loop_checks=loop_checks, loop_waits=loop_waits)

    monkeypatch.setattr(doctor, "run_checks", spy)
    cfg = str(initialised.config_path)

    def canary() -> bool:
        _status(cfg, capsys)
        return seen[-1]

    assert canary() is False, "no LaunchAgent installed: nothing runs the launcher (KISS K11a)"
    stray = launchd.plist_path("com.agentsync.old-job")
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_bytes(b"")
    assert canary() is True, "nothing has run since install"
    initialised.log_dir.mkdir(parents=True, exist_ok=True)
    poll = initialised.log_dir / "com.agentsync.poll.err.log"
    poll.write_text(
        "2026-09-29T10:00:00Z agentsync-launcher[1]: CANARY_OK path=/x\n"
        "2026-09-29T10:00:05Z agentsync-launcher[1]: CHILD_EXIT rc=0\n",
        encoding="utf-8",
    )
    assert canary() is False, "the last run got past TCC"
    with poll.open("a", encoding="utf-8") as fh:
        fh.write("2026-09-29T11:00:00Z agentsync-launcher[2]: TCC_PENDING reason=canary path=/y\n")
    assert canary() is True
    (initialised.log_dir / "com.agentsync.reconcile.err.log").write_text(
        "2026-09-29T12:00:00Z agentsync-launcher[3]: CHILD_EXIT rc=0\n", encoding="utf-8"
    )
    assert canary() is False, "the newest event of either job decides"
    plist = launchd.plist_path("com.agentsync.poll")
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(b"")
    assert canary() is True, "installed after every logged event: nothing has run since install"


def test_status_exits_0_for_a_cloud_source_without_launchagents(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K11a: a OneDrive source, no LaunchAgent plist, no launcher and a shell-only HTTPS_PROXY:
    background sync is optional, so ``status`` exits 0, runs no canary and never names install-agent."""
    folder = Path.home() / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Projects"
    folder.mkdir(parents=True)
    (folder / "a.docx").write_bytes(b"x")
    cfg = str(initialised.config_path)
    assert cli.main(["add-source", str(folder), "--config", cfg]) == cli.EXIT_OK
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp.example:8080")
    monkeypatch.setattr(net, "system_proxy", lambda runner=None: net.SystemProxy())
    monkeypatch.setattr(doctor, "_launcher_canary", lambda *a: pytest.fail("the canary ran"))
    config = load_config(initialised.config_path)
    assert launchd.launcher_required(config) and not launchd.agents_installed(config)
    rc, out = _status(cfg, capsys)
    text = "\n".join(out)
    assert rc == cli.EXIT_OK, text
    assert "install-agent" not in text and "network.proxy.job" not in text and "[FAIL]" not in text


def test_a_denied_path_is_not_cleared_by_another_paths_canary_ok(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The launcher logs one canary line per path and keeps going after TCC_DENIED."""
    seen: list[bool] = []
    real = doctor.run_checks

    def spy(
        config: Config,
        *,
        tcc_canary: bool = True,
        loop_checks: Sequence[str] | None = None,
        loop_waits: Mapping[str, int] | None = None,
    ) -> list[doctor.CheckResult]:
        seen.append(tcc_canary)
        return real(config, tcc_canary=False, loop_checks=loop_checks, loop_waits=loop_waits)

    monkeypatch.setattr(doctor, "run_checks", spy)
    stray = launchd.plist_path("com.agentsync.old-job")  # background sync installed (KISS K11a)
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_bytes(b"")
    initialised.log_dir.mkdir(parents=True, exist_ok=True)
    poll = initialised.log_dir / "com.agentsync.poll.err.log"
    poll.write_text(
        '2026-09-29T09:00:00Z agentsync-launcher[1]: TCC_DENIED path="/b" errno=1\n'
        '2026-09-29T10:00:00Z agentsync-launcher[2]: TCC_DENIED path="/a" errno=1 error="x"\n'
        '2026-09-29T10:00:01Z agentsync-launcher[2]: CANARY_OK path="/b"\n',
        encoding="utf-8",
    )
    _, out = _status(str(initialised.config_path), capsys)
    assert seen[-1] is True
    launcher = [ln for ln in out if ln.startswith("launcher: ")]
    assert len(launcher) == 1 and 'TCC_DENIED path="/a"' in launcher[0], launcher
    with poll.open("a", encoding="utf-8") as fh:
        fh.write('2026-09-29T11:00:00Z agentsync-launcher[3]: CANARY_OK path="/a"\n')
        fh.write('2026-09-29T11:00:01Z agentsync-launcher[3]: CANARY_OK path="/b"\n')
    _, out = _status(str(initialised.config_path), capsys)
    assert seen[-1] is False and not [ln for ln in out if ln.startswith("launcher: ")]


def test_status_honours_no_next_hint(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """install.sh exports AGENTSYNC_NO_NEXT_HINT=1 and still calls ``doctor``: its NEXT stays the only one."""
    cfg = _synced(initialised)
    capsys.readouterr()
    monkeypatch.setenv(loop.NO_NEXT_HINT_ENV, "1")
    assert cli.main(["doctor", "--config", cfg]) == cli.EXIT_OK
    cap = capsys.readouterr()
    assert cap.out.startswith("loop: skill current") and "renamed" not in cap.err
    assert not re.search(r"(?im)^\s*(next|waiting on you|note):", cap.out)


# ---- add-source ------------------------------------------------------------------------------------------


def test_add_source_appends_a_live_local_source_and_is_idempotent(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = str(initialised.config_path)
    before = initialised.config_path.read_text(encoding="utf-8")
    folder = tmp_path / "Shared" / "FY26 Projects"
    folder.mkdir(parents=True)
    assert cli.main(["add-source", str(folder), "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "added source 'fy26-projects'" in out and '[[source]]\nid = "fy26-projects"\nkind = "local"' in out
    after = initialised.config_path.read_text(encoding="utf-8")
    assert after.startswith(before)  # every existing byte, comments included, is kept
    assert "# [governance]" in after and "# sentinel = " in after  # the template's and the table's comments
    config = load_config(initialised.config_path)
    added = config.source("fy26-projects")
    assert added.kind is SourceKind.LOCAL and added.is_live and added.path == folder.resolve()
    assert added.exclude == initialised.sources[0].exclude  # the same defaults as the first folder's
    assert added.max_materialise_bytes == initialised.sources[0].max_materialise_bytes
    assert initialised.config_path.stat().st_mode & 0o777 == 0o600

    # Same folder again, spelled differently (trailing slash, a symlink): nothing is written.
    link = tmp_path / "link-to-projects"
    link.symlink_to(folder)
    for spelling in (f"{folder}/", str(link)):
        assert cli.main(["add-source", spelling, "--config", cfg]) == cli.EXIT_OK
        assert "already configured: source 'fy26-projects'" in capsys.readouterr().out
    assert cli.main(["add-source", str(initialised.sources[0].path), "--config", cfg]) == cli.EXIT_OK
    assert "already configured: source 'source'" in capsys.readouterr().out
    assert initialised.config_path.read_text(encoding="utf-8") == after


def test_add_source_takes_another_case_or_unicode_form_for_the_same_folder(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """macOS takes a name in any case, and in either Unicode form, for the same folder. add-source compared
    the bytes, so a path typed back in lower case, or with the é an agent types (one code point) where the
    disk holds an e and an accent, was appended as a second live source on the same folder, and everything
    in it was mirrored twice (review, 2026-10-07). The file system has the last word: on a case-sensitive
    volume two folders that differ only in case are two folders, and each is added."""
    cfg = str(initialised.config_path)
    on_disk, typed = (unicodedata.normalize(form, "Présentations") for form in ("NFD", "NFC"))
    folder = tmp_path / "Shared" / on_disk
    folder.mkdir(parents=True)
    assert cli.main(["add-source", str(folder), "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    added = load_config(initialised.config_path).sources[-1]
    assert added.path == folder.resolve()
    after = initialised.config_path.read_text(encoding="utf-8")
    others = [tmp_path / "Shared" / typed, tmp_path / "shared" / on_disk.upper()]
    same = [p for p in others if p.is_dir()]  # the spellings this volume takes for that folder
    for spelling in same:
        assert cli.main(["add-source", str(spelling), "--config", cfg]) == cli.EXIT_OK, spelling
        said = f"already configured: source {added.id!r} (local, live) has path {added.path} in "
        assert said in capsys.readouterr().out, spelling
    assert initialised.config_path.read_text(encoding="utf-8") == after, "no second source on that folder"
    if sys.platform == "darwin":
        assert others[0] in same, "APFS and HFS+ take either Unicode form"
    for spelling in (p for p in others if p not in same):  # another folder on this volume: added as one
        spelling.mkdir(parents=True)
        assert cli.main(["add-source", str(spelling), "--config", cfg]) == cli.EXIT_OK, spelling
        assert "added source " in capsys.readouterr().out, spelling
        assert load_config(initialised.config_path).sources[-1].path == spelling.resolve()


def test_add_source_takes_a_cloud_folder_stored_through_a_link_as_the_same_folder(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 6 G39: a folder added through a link in ~/Library/CloudStorage that names a provider folder
    is stored with the link kept; added again by its real name, it became a second source, and every file in
    it was mirrored twice. The file system is asked when the two paths are under CloudStorage, in either
    order, and the stored path is left as it is."""
    cloud = Path.home() / "Library" / "CloudStorage"
    real = cloud / "OneDrive-Contoso" / "Project Alpha"
    real.mkdir(parents=True)
    (cloud / "OneDrive-Link").symlink_to(cloud / "OneDrive-Contoso", target_is_directory=True)
    linked = cloud / "OneDrive-Link" / "Project Alpha"
    cfg = str(initialised.config_path)
    assert cli.main(["add-source", str(linked), "--config", cfg]) == cli.EXIT_OK
    added = load_config(initialised.config_path).sources[-1]
    assert "OneDrive-Link" in str(added.path), "the stored path keeps the link"
    after = initialised.config_path.read_text(encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["add-source", str(real), "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert f"already configured: source {added.id!r} (local, live) has path {added.path} in " in out
    # B13 round 8 J35: the line says why a path other than the one typed is that folder, naming no one cause
    assert out.splitlines()[0].endswith(f": {real} is the same folder by another name or path"), out
    # typed as stored, the line names no other path
    assert cli.main(["add-source", str(added.path), "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.startswith("already configured: ") and "same folder" not in out.splitlines()[0], out
    assert initialised.config_path.read_text(encoding="utf-8") == after, "no second source on that folder"
    # only a provider entry's own link is read: one out of CloudStorage is not followed, nor is a link inside
    # a domain, and a folder outside CloudStorage is not the same folder
    assert not cli._same_folder(Path.home() / "Elsewhere" / "Project Alpha", real)
    (Path.home() / "Elsewhere").mkdir()
    (cloud / "OneDrive-Out").symlink_to(Path.home() / "Elsewhere", target_is_directory=True)
    assert paths.provider_link_resolved(cloud / "OneDrive-Out" / "x") == cloud / "OneDrive-Out" / "x"
    (real / "Inner").symlink_to(real, target_is_directory=True)
    assert paths.provider_link_resolved(real / "Inner" / "x") == real / "Inner" / "x"


def test_a_cloud_link_written_in_a_linked_homes_other_form_is_the_same_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 7 H34: under a home reached through a link (``/tmp`` is ``/private/tmp``), a provider link
    whose target is written in the unresolved form was read through to that form, while the stored path and
    the real folder are in the resolved one: the two never matched, so the folder was added a second time
    and mirrored twice. The result keeps the form of the root that held the path."""
    (tmp_path / "real" / "home").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path / "real", target_is_directory=True)
    monkeypatch.setenv("HOME", str(alias / "home"))
    cloud = alias / "home" / "Library" / "CloudStorage"
    real = cloud / "OneDrive-Contoso" / "Project Alpha"
    real.mkdir(parents=True)
    (cloud / "OneDrive-Link").symlink_to(cloud / "OneDrive-Contoso", target_is_directory=True)
    linked = cloud / "OneDrive-Link" / "Project Alpha"
    stored, direct = canonical_source_root(linked), canonical_source_root(real)
    assert paths.provider_link_resolved(stored) == direct
    assert cli._same_folder(stored, direct) and cli._same_folder(direct, stored)
    cfg = str(tmp_path / "ctx" / "sources.toml")
    assert cli.main(["add-source", str(linked), "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(["add-source", str(real), "--config", cfg]) == cli.EXIT_OK
    assert "already configured: source " in capsys.readouterr().out
    assert sum(1 for s in load_config(Path(cfg)).sources if s.kind is SourceKind.LOCAL) == 1


def test_init_and_add_source_keep_exactly_one_inbox(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K05: init and add-source add the inbox to a config that has none, once; there is no --inbox."""
    cfg = str(initialised.config_path)
    box = initialised.source("inbox")
    assert box.path is not None
    old = initialised.config_path.read_text(encoding="utf-8").removesuffix(
        inbox_source_table("inbox", box.path)
    )
    folder = tmp_path / "Notes"
    folder.mkdir()
    for argv in (["add-source", str(folder)], ["init"]):
        initialised.config_path.write_text(old, encoding="utf-8")  # a config from before K05
        assert load_config(initialised.config_path).sources == initialised.sources[:1]
        for _ in range(2):
            assert cli.main([*argv, "--config", cfg]) == cli.EXIT_OK
        out = capsys.readouterr().out
        assert out.count("added inbox source 'inbox'") == 1, argv
        kinds = [s.kind for s in load_config(initialised.config_path).sources]
        assert kinds.count(SourceKind.INBOX) == 1, argv
        assert kinds.count(SourceKind.LOCAL) == len(argv), argv  # add-source added its folder once
        ids = ", ".join(s.id for s in load_config(initialised.config_path).sources)
        assert out.rstrip("\n").splitlines()[-1] == f"sources: {ids}", argv  # a folder: no "none yet" hint
    assert cli.main(["add-source", "--inbox", "--config", cfg]) == cli.EXIT_USAGE  # deleted
    assert cli.main(["add-source", "--config", cfg]) == cli.EXIT_USAGE  # PATH is required


def test_the_inbox_line_names_the_stored_path_beside_the_typed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A home reached through a link: the inbox is stored resolved (canonical_source_root), while the docs
    repo and config lines print the home as given. The inbox line leads with that form and names what
    sources.toml holds, which is unchanged (B13 round 4 Q36)."""
    real = tmp_path / "real-home"
    real.mkdir()
    link = tmp_path / "home-link"
    link.symlink_to(real)
    monkeypatch.setenv("HOME", str(link))
    folder = link / "Notes"
    folder.mkdir()
    cfg = link / "agent-context" / "sources.toml"
    assert cli.main(["add-source", str(folder), "--config", str(cfg)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    typed, stored = link / "agent-context" / "inbox", real.resolve() / "agent-context" / "inbox"
    assert (
        f"added inbox source 'inbox' ({typed}, stored as {stored}): drop files you save by hand here\n" in out
    ), out
    assert [s.path for s in load_config(cfg).sources if s.kind is SourceKind.INBOX] == [stored]


def test_the_added_source_line_names_the_stored_path_beside_the_typed_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 5 F49: a folder typed through a link is stored resolved; the ``added source`` line keeps the
    config path and its colon, and adds the typed and the stored forms, as the inbox line does (Q36). A folder
    typed as stored gets no note."""
    real = tmp_path / "OneDrive-Contoso"
    (real / "Project Alpha").mkdir(parents=True)
    (tmp_path / "OneDrive-Link").symlink_to(real)
    (tmp_path / "Plain").mkdir()
    cfg = tmp_path / "agent-context" / "sources.toml"
    typed = tmp_path / "OneDrive-Link" / "Project Alpha"
    stored = real.resolve() / "Project Alpha"
    assert cli.main(["add-source", str(typed), "--config", str(cfg)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert f"added source 'project-alpha' to {cfg} ({typed}, stored as {stored}):\n" in out, out
    plain = (tmp_path / "Plain").resolve()
    assert cli.main(["add-source", str(plain), "--config", str(cfg)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert f"added source 'plain' to {cfg}:\n" in out and "stored as" not in out.split("added source")[1], out


def _one_created_inbox_line(out: str) -> None:
    """B13 round 43 C2441 (ruling 162): add-source that adds the inbox source on the kept folder says so in
    one line, _ensure_inbox's, never "already configured" beside it."""
    assert "already configured" not in out, out
    assert [line for line in out.splitlines() if "inbox source 'inbox'" in line] == [
        next(line for line in out.splitlines() if line.startswith("added inbox source 'inbox' ("))
    ], out


def _created_inbox_json(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    """The same run under --json reports the inbox source it appended as ``created`` (CONTRACTS' add-source
    --json outcome), where it said ``unchanged`` (B13 round 43 C2441)."""
    assert cli.main([*argv, "--json"]) == cli.EXIT_OK
    doc = json.loads(capsys.readouterr().out)
    assert (doc["outcome"], doc["source"]["id"]) == ("created", "inbox"), doc


def test_add_source_on_the_inbox_folder_of_an_inbox_less_config_keeps_it_the_inbox(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K05 after K14: the inbox is ensured before the PATH lookup, so add-source on the inbox folder of a
    config from before K05 adds it as kind "inbox", never as a local folder install.sh would count."""
    box = initialised.source("inbox")
    assert box.path is not None and box.path.is_dir()
    cfg = initialised.config_path
    before = cfg.read_text(encoding="utf-8").removesuffix(inbox_source_table("inbox", box.path))
    cfg.write_text(before)
    assert cli.main(["add-source", str(box.path), "--config", str(cfg)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    _one_created_inbox_line(out)  # B13 round 43 C2441
    on_box = [s for s in load_config(cfg).sources if s.path == box.path]
    assert [s.kind for s in on_box] == [SourceKind.INBOX]
    cfg.write_text(before)
    _created_inbox_json(["add-source", str(box.path), "--config", str(cfg)], capsys)
    fresh = initialised.config_path.parent.parent / "fresh" / "sources.toml"  # no sources.toml yet
    assert cli.main(["add-source", str(box.path), "--config", str(fresh)]) == cli.EXIT_OK
    assert [(s.kind, s.path) for s in load_config(fresh).sources] == [(SourceKind.INBOX, box.path)]
    assert "sources: no folder yet besides the inbox" in capsys.readouterr().out


def test_add_source_on_the_inbox_folder_typed_in_another_case_keeps_it_the_inbox(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 42 C2318: the inbox-first branch compared ``Inbox`` with the kept ``inbox`` by spelling, so
    on a case-insensitive Mac add-source made the inbox folder a local source install.sh would count. It
    asks paths.same_folder, as ensure_inbox and add-source's own lookup do."""
    box = initialised.source("inbox")
    assert box.path is not None and box.path.is_dir()
    upper = box.path.with_name("Inbox")
    if not upper.exists() or not upper.samefile(box.path):
        pytest.skip("the tmp volume is case-sensitive: Inbox and inbox are two folders there")
    assert cli._same_folder is paths.same_folder  # the old name stays for its callers
    cfg = initialised.config_path
    before = cfg.read_text(encoding="utf-8").removesuffix(inbox_source_table("inbox", box.path))
    cfg.write_text(before)
    assert cli.main(["add-source", str(upper), "--config", str(cfg)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    _one_created_inbox_line(out)  # B13 round 43 C2441
    cfg.write_text(before)
    _created_inbox_json(["add-source", str(upper), "--config", str(cfg)], capsys)
    assert [s.kind for s in load_config(cfg).sources if s.id != "source"] == [SourceKind.INBOX]


def test_init_counts_and_names_every_inbox_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """B13 round 11 M13: with three hand-added inbox sources beside the inbox, init said "none yet besides the
    inbox". It counts and names them, and still points at add-source. B13 round 12 N13: after a colon, so the
    names' bracket and the pointer's no longer sit side by side; the pointer follows a "; "."""
    cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["init", "--config", str(cfg)]) == 0
    tables = ""
    for name in ("contoso-bridge", "contoso-bridge-mail"):
        (tmp_path / name).mkdir()
        tables += inbox_source_table(name, tmp_path / name)
    cfg.write_text(cfg.read_text(encoding="utf-8") + tables, encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["init", "--config", str(cfg)]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "sources: no folder yet besides 3 inbox sources: inbox, contoso-bridge, contoso-bridge-mail; "
        "run ~/.local/bin/agentsync add-source <folder>"
    )


def test_init_under_the_installer_names_no_second_command_to_add_a_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 13 O17: under install.sh (AGENTSYNC_NO_NEXT_HINT=1, which it sets for every call) step 2's
    sources line still said "run ~/.local/bin/agentsync add-source <folder>", beside a NEXT line naming the
    installer's own re-run with --source-local, and the setup prompt says not to use add-source. The line
    ends at what is synced there; a bare init keeps the pointer (the tests above)."""
    monkeypatch.setenv(loop.NO_NEXT_HINT_ENV, "1")
    cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["init", "--config", str(cfg)]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "sources: no folder yet besides the inbox"
    cfg.write_text(cfg.read_text(encoding="utf-8").split("[[source]]")[0], encoding="utf-8")
    config = load_config(cfg)
    assert not config.sources
    monkeypatch.setattr(cli, "_ensure_inbox", lambda c: c)  # an inbox that could not be added
    assert cli._ensure_setup(config) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.splitlines()[-1] == "sources: none yet" and "add-source" not in out, out


def test_add_source_warns_when_the_inbox_cannot_be_added(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = initialised.config_path
    box = initialised.source("inbox")
    assert box.path is not None
    cfg.write_text(cfg.read_text(encoding="utf-8").removesuffix(inbox_source_table("inbox", box.path)))
    box.path.rmdir()
    box.path.write_text("a file, not a folder", encoding="utf-8")
    folder = tmp_path / "Notes"
    folder.mkdir()
    assert cli.main(["add-source", str(folder), "--config", str(cfg)]) == cli.EXIT_OK
    cap = capsys.readouterr()
    assert "inbox: not added: " in cap.err and "added source 'notes'" in cap.out
    assert [s.id for s in load_config(cfg).sources] == ["source", "notes"]


def test_add_source_on_the_kept_folder_beside_an_inbox_elsewhere_keeps_it_the_inbox(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 42 C2309: the inbox-first branch asked whether an inbox source existed anywhere, so with a
    hand-added inbox source elsewhere add-source made ~/agent-context/inbox a local source, against
    ensure_inbox's "other inbox sources do not count". It asks whether any source is on the kept folder."""
    box = initialised.source("inbox")
    assert box.path is not None
    cfg = initialised.config_path
    bridge = tmp_path / "contoso-bridge"
    bridge.mkdir()
    text = cfg.read_text(encoding="utf-8").removesuffix(inbox_source_table("inbox", box.path))
    cfg.write_text(text + inbox_source_table("contoso-bridge", bridge), encoding="utf-8")
    assert cli.main(["add-source", str(box.path), "--config", str(cfg)]) == cli.EXIT_OK
    cap = capsys.readouterr()
    assert "added inbox source 'inbox'" in cap.out and "not an inbox source" not in cap.err, cap
    _one_created_inbox_line(cap.out)  # B13 round 43 C2441
    on_box = [s.kind for s in load_config(cfg).sources if s.path == box.path]
    assert on_box == [SourceKind.INBOX]
    cfg.write_text(text + inbox_source_table("contoso-bridge", bridge), encoding="utf-8")
    _created_inbox_json(["add-source", str(box.path), "--config", str(cfg)], capsys)


def test_ensure_inbox_says_a_source_of_another_kind_sits_on_the_inbox_folder(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """C2309: a hand-written or older config whose ``kind = "local"`` source is on the inbox folder kept it
    silently: no inbox source and no warning. The source stays as it is (ensure_inbox's any-kind rule), and
    one line names it by id, kind and state, so the prompt can tell the person it is not their inbox."""
    box = initialised.source("inbox")
    assert box.path is not None
    cfg = initialised.config_path
    text = cfg.read_text(encoding="utf-8").removesuffix(inbox_source_table("inbox", box.path))
    cfg.write_text(text + local_source_table("dropbox", box.path) + 'state = "paused"\n', encoding="utf-8")
    config = cli._ensure_inbox(load_config(cfg))
    typed = paths.expand(config.docs_repo).parent / "inbox"
    assert capsys.readouterr().err == (
        f"inbox: {typed} is source 'dropbox' (local, paused), not an inbox source\n"
    )
    assert [(s.id, s.kind) for s in config.sources if s.path == box.path] == [("dropbox", SourceKind.LOCAL)]
    cfg.write_text(text + inbox_source_table("inbox", box.path), encoding="utf-8")
    cli._ensure_inbox(initialised)  # the kept inbox source itself: nothing said
    assert capsys.readouterr().err == ""


def test_ensure_inbox_words_a_failure_by_its_cause(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 42 C2207: the warning printed the raw exception (``[Errno 17] File exists: ...``), which
    named no fix. A file or a dangling link on the name says to move it aside; any other OSError gives its own
    words and the path, never that advice, which would be wrong for it; every case stays a warning (exit
    0). B13 round 44 C2611: the advice said "is a file" for a dangling link too; every entry that is not a
    folder now reads inbox_state's own ``is not a folder``, the advice kept."""
    box = initialised.source("inbox")
    assert box.path is not None
    cfg = initialised.config_path
    cfg.write_text(cfg.read_text(encoding="utf-8").removesuffix(inbox_source_table("inbox", box.path)))
    config = load_config(cfg)
    typed = paths.expand(config.docs_repo).parent / "inbox"
    advice = f"inbox: not added: {typed} is not a folder; move it aside and run step 2 again\n"
    box.path.rmdir()
    box.path.write_text("a file, not a folder", encoding="utf-8")
    assert cli._ensure_inbox(config) is config
    assert capsys.readouterr().err == advice  # a file
    box.path.unlink()
    box.path.symlink_to(box.path.parent / "gone")  # a dangling link
    assert cli._ensure_inbox(config) is config
    said = capsys.readouterr().err
    assert said == advice and "is a file" not in said, said
    box.path.unlink()
    os.mkfifo(box.path)  # a fifo
    assert cli._ensure_inbox(config) is config
    assert capsys.readouterr().err == advice
    box.path.unlink()

    def refused(_path: Path) -> object:
        raise PermissionError(13, "Permission denied", str(typed))

    monkeypatch.setattr(cli, "ensure_inbox", refused)
    assert cli._ensure_inbox(config) is config
    err = capsys.readouterr().err
    assert err == f"inbox: not added: {typed}: Permission denied\n" and "move it aside" not in err
    folder = typed.parent / "Notes"
    folder.mkdir()
    assert cli.main(["add-source", str(folder), "--config", str(cfg)]) == cli.EXIT_OK
    assert "inbox: not added: " in capsys.readouterr().err


def test_add_source_derives_a_unique_id(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = str(initialised.config_path)
    other = tmp_path / "elsewhere" / "source"  # same folder name as the initialised source ("source")
    other.mkdir(parents=True)
    assert cli.main(["add-source", str(other), "--config", cfg]) == cli.EXIT_OK
    assert [s.id for s in load_config(initialised.config_path).sources] == ["source", "inbox", "source-2"]
    third = tmp_path / "Team Notes"
    third.mkdir()
    assert cli.main(["add-source", str(third), "--id", "team", "--config", cfg]) == cli.EXIT_USAGE  # no --id
    assert cli.main(["add-source", str(third), "--config", cfg]) == cli.EXIT_OK
    assert [s.id for s in load_config(initialised.config_path).sources] == [
        "source",
        "inbox",
        "source-2",
        "team-notes",
    ]
    capsys.readouterr()


def test_add_source_refuses_bad_paths_and_writes_nothing(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = str(initialised.config_path)
    before = initialised.config_path.read_text(encoding="utf-8")
    a_file = tmp_path / "a-file.txt"
    a_file.write_text("x", encoding="utf-8")
    docs = initialised.docs_repo
    for bad in (tmp_path / "no-such-folder", a_file, docs, docs / "mirror", docs.parent):
        assert cli.main(["add-source", str(bad), "--config", cfg]) == cli.EXIT_USAGE, bad
    err = capsys.readouterr().err
    assert "no such folder" in err and "not a directory" in err and "must not contain each other" in err
    assert initialised.config_path.read_text(encoding="utf-8") == before
    # A bad PATH writes no new sources.toml either; a broken one is a config error (78), left as it is.
    missing = tmp_path / "none" / "sources.toml"
    assert cli.main(["add-source", str(tmp_path / "no-such"), "--config", str(missing)]) == cli.EXIT_USAGE
    assert not missing.parent.exists()
    broken = tmp_path / "broken.toml"
    broken.write_text("[agentsync]\nnope = 1\n", encoding="utf-8")
    assert cli.main(["add-source", str(tmp_path), "--config", str(broken)]) == cli.EXIT_CONFIG
    assert broken.read_text(encoding="utf-8") == "[agentsync]\nnope = 1\n"
    capsys.readouterr()


def test_add_source_on_a_fresh_home_creates_everything_once(
    local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K14: add-source is the one setup verb: on a fresh HOME it writes sources.toml and creates the docs
    repo, its scaffold, the inbox (0700) and the state dir; a second run changes nothing."""
    ctx = Path.home() / "agent-context"
    for _ in range(2):
        assert cli.main(["add-source", str(local_source_dir)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert out.count("wrote ") == 1 and out.count("added source 'source'") == 1
    assert "already configured: source 'source'" in out
    # bring-back S15: the scaffold count carries its verb, so the second call reads as a no-op
    first, second = [ln for ln in out.splitlines() if ln.startswith("docs repo ")]
    assert re.search(r"\(created, no remote; [1-9]\d* scaffold files written\)$", first), first
    assert second.endswith("(exists, no remote; scaffold up to date)"), second
    cfg = ctx / "sources.toml"
    assert cfg.stat().st_mode & 0o777 == 0o600
    config = load_config(cfg)
    assert [(s.id, s.kind) for s in config.sources] == [
        ("source", SourceKind.LOCAL),
        ("inbox", SourceKind.INBOX),
    ]
    assert cfg.read_text(encoding="utf-8").count("\n[[source]]\n") == 2
    assert (ctx / "inbox").stat().st_mode & 0o777 == 0o700
    assert config.docs_repo == ctx / "docs" and (config.docs_repo / ".git").is_dir()
    assert (config.docs_repo / "README.md").is_file() and (config.docs_repo / "mirror/CLAUDE.md").is_file()
    assert config.state_dir.is_dir() and config.state_paths.db.is_file()


def test_sync_materialise_budget_0_converts_local_files_and_defers_online_only_ones(
    initialised: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``sync --materialise-budget 0`` (install.sh's first sync, K15 and L3): the byte budget is charged only
    for files that are dataless (online-only) when read, so every local file is converted now and only the
    online-only ones wait for a run whose budget allows the download. Each run ends with one line
    ``converted N, deferred M online-only``."""
    from agentsync import arm_local, materialise  # noqa: PLC0415

    online = {(local_source_dir / "projects" / n).stat().st_ino for n in ("sample.pptx", "sample.pdf")}
    real = materialise.is_dataless

    def fake(st: object) -> bool:  # mocked SF_DATALESS: no File Provider in a test
        return getattr(st, "st_ino", None) in online or real(st)  # type: ignore[arg-type]

    monkeypatch.setattr(materialise, "is_dataless", fake)
    monkeypatch.setattr(arm_local, "is_dataless", fake)
    cfg = str(initialised.config_path)
    mirror = initialised.docs_repo / "mirror/source/projects"
    assert cli.main(["sync", "--once", "--materialise-budget", "0", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "source: full_enumeration · complete · 2 deferred" in out
    assert "exceeds the per-cycle budget" not in out, "no per-file alarm at budget 0"
    assert re.search(
        r"^    2 online-only files left for a later run \(over this run's --materialise-budget of 0 "
        r"bytes\)$",
        out,
        re.MULTILINE,
    )
    lines = out.rstrip("\n").splitlines()
    assert lines[-3:-1] == [
        lines[-3],
        "NEXT: draft the baseline questions: follow step 1 (Draft) of the agentsync-docs skill's \"Baseline "
        'questions" section (also in ~/agent-context/docs/AGENTS.md), then run `~/.local/bin/agentsync sync`',
    ], "the online-only deferrals do not hold the loop at 'sync again'"
    m = re.fullmatch(r"converted (\d+), deferred 2 online-only", lines[-3])
    assert m and int(m.group(1)) >= 8, lines[-3]
    assert lines[-1] == (
        "note: 2 online-only files in source wait for a later sync's download budget; they do not block "
        "the next step"
    )
    assert not re.search(r"(?m)^\s*(next|run|fix):", out)
    assert (mirror / "sample.docx.md").is_file(), "a local file is converted by the budget-0 run"
    assert not (mirror / "sample.pdf.md").exists(), "an online-only file is not downloaded"
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert (mirror / "sample.pdf.md").is_file() and "left for a later run" not in out
    assert out.rstrip("\n").splitlines()[-2] == "converted 2, deferred 0 online-only"
    assert cli.main(["sync", "--materialise-budget", "lots", "--config", cfg]) == cli.EXIT_CONFIG
    parser = cli.build_parser()
    sync = parser.parse_args(["sync", "--materialise-budget", "200MB"])
    assert sync.materialise_budget == "200MB"


def test_sync_without_mode_ends_with_the_summary_then_one_next_line(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """KISS K01: an interactive sync (no --mode) ends with its summary line and then exactly one NEXT line
    from loop.next_step; a LaunchAgent's explicit --mode, and install.sh's AGENTSYNC_NO_NEXT_HINT=1, print
    none."""
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    lines = capsys.readouterr().out.rstrip("\n").splitlines()
    assert re.fullmatch(r"converted \d+, deferred 0 online-only", lines[-2]), lines[-2]
    assert lines[-1] == "NEXT: " + loop.next_step(load_config(initialised.config_path)).step
    assert sum(line.startswith("NEXT:") for line in lines) == 1
    assert not any(line.startswith(("WAITING ON YOU:", "note:")) for line in lines)
    assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_OK
    lines = capsys.readouterr().out.rstrip("\n").splitlines()
    assert re.fullmatch(r"converted \d+, deferred 0 online-only", lines[-1]), lines[-1]
    assert not any(line.startswith("NEXT:") for line in lines)
    monkeypatch.setenv(cli.NO_NEXT_HINT_ENV, "1")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    lines = capsys.readouterr().out.rstrip("\n").splitlines()
    assert re.fullmatch(r"converted \d+, deferred 0 online-only", lines[-1]), lines[-1]
    assert not any(line.startswith("NEXT:") for line in lines)


def test_no_next_hint_env_silences_init_add_source_and_setup_report(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """install.sh exports AGENTSYNC_NO_NEXT_HINT=1 so that its own NEXT: is the only next step (K5)."""
    from agentsync import setup_report  # noqa: PLC0415

    monkeypatch.setattr(setup_report, "_launchctl_print", lambda run, label: (113, "not loaded"))
    cfg = tmp_path / "ctx" / "sources.toml"
    other = tmp_path / "Other Folder"
    other.mkdir()
    report = ["setup-report", "--out", str(tmp_path / "r.md"), "--config", str(cfg)]
    monkeypatch.setenv(cli.NO_NEXT_HINT_ENV, "1")
    assert cli.main(["add-source", str(local_source_dir), "--config", str(cfg)]) == cli.EXIT_OK
    assert cli.main(["add-source", str(other), "--config", str(cfg)]) == cli.EXIT_OK
    assert cli.main(report) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert not re.search(r"(?im)^\s*next:", out), out
    assert (
        out.rstrip("\n")
        .splitlines()[-1]
        .startswith(f"issue link (review the report first): {setup_report.ISSUE_URL}&")
    )
    monkeypatch.delenv(cli.NO_NEXT_HINT_ENV)
    third = tmp_path / "Third"
    third.mkdir()
    assert cli.main(["init", "--config", str(cfg)]) == cli.EXIT_OK
    assert cli.main(["add-source", str(third), "--config", str(cfg)]) == cli.EXIT_OK
    assert cli.main(report) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert not re.search(r"(?im)^\s*next:", out), "KISS K01: the static hints are gone (sync says NEXT)"


# ---- recordings: the status clause, the materialise line, the lines that name commands -------------------


def _local_id(config: Config) -> str:
    return next(s.id for s in config.sources if s.kind is SourceKind.LOCAL)


def _mark(config: Config, rel_path: str, state: RowState, reason: str | None) -> str:
    """Set the row at ``rel_path`` (the local source) to an unconverted ``state`` with ``reason``, as the
    cycle leaves it; its stable id."""
    sid = _local_id(config)
    with Manifest(config.state_paths.db) as manifest:
        row = manifest.item_by_path(sid, rel_path)
        assert row is not None, rel_path
        manifest.set_verdict(sid, row.stable_id, Verdict.DEFERRED)
        manifest.set_state(sid, row.stable_id, state, reason)
        return row.stable_id


def test_a_label_rule_converts_recordings_adds_the_index_note_and_the_status_clause(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling 2 (spec S0 rule 1), the status half: while a [policy] label rule is active and [convert]
    recordings is on, the line stating the label rule gains the fixed clause; with no rule, or recordings
    off, it does not. (The index NOTE half is the recording converter's.)"""
    cfg = str(initialised.config_path)
    clause = "; recordings are converted on this Mac under it (a recording's label cannot be read)"
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "  labels_active: false\n" in out and clause not in out
    with initialised.config_path.open("a", encoding="utf-8") as fh:
        fh.write('\n[policy]\nexclude_label_names = ["Contoso Secret"]\n')
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert f"  labels_active: true{clause}\n" in out and out.count(clause) == 1
    with initialised.config_path.open("a", encoding="utf-8") as fh:
        fh.write("\n[convert]\nrecordings = false\n")
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "  labels_active: true\n" in out and clause not in out


def test_materialise_names_an_online_only_recording_that_could_not_be_downloaded(
    initialised: Config,
    local_source_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec S0 rule 3: an online-only recording whose download failed in the run gets one line sending the
    person to Finder.  A refusal mark an earlier run left (this run skipped the download, say for low disk)
    gets none, and neither does a refused document."""
    cfg = str(initialised.config_path)
    folder = local_source_dir / "projects" / "meetings"
    folder.mkdir()
    for name in ("standup.mp4", "review.mov"):
        (folder / name).write_bytes(b"\x00\x00\x00\x18ftypmp42 not a real recording")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    real = cli.run_cycle

    def run_cycle(config: Config, **kwargs: Any) -> Any:  # the cycle's part: this run refused standup.mp4
        report = real(config, **kwargs)
        for rel in ("projects/meetings/standup.mp4", "projects/meetings/review.mov", "projects/sample.docx"):
            _mark(config, rel, RowState.DATALESS, HYDRATION_REFUSED)
        alarm = cycle_mod._RECORDING_NOT_DOWNLOADED.format(path="projects/meetings/standup.mp4")
        first, *rest = report.sources
        first = dataclasses.replace(first, alarms=(*first.alarms, alarm))
        return dataclasses.replace(report, sources=(first, *rest))

    monkeypatch.setattr(cli, "run_cycle", run_cycle)
    capsys.readouterr()
    paths = [folder / "standup.mp4", folder / "review.mov", local_source_dir / "projects" / "sample.docx"]
    assert cli.main(["materialise", "--config", cfg, *map(str, paths), str(folder)]) == cli.EXIT_OK
    tail = "an online-only recording could not be downloaded; in Finder choose Always Keep on This Device"
    assert [line for line in capsys.readouterr().out.splitlines() if tail in line] == [
        f"    alarm: projects/meetings/standup.mp4: {tail}"
    ]


def test_status_prints_the_recording_lines_and_their_commands_parse(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``status`` prints the recording wait (no background job is installed in a test) and the Finder note
    beside the other loop lines; every ``agentsync`` command they name is one the CLI parses."""
    cfg = str(initialised.config_path)
    for name in ("standup.mp4", "review.mov"):
        (local_source_dir / "projects" / name).write_bytes(b"\x00\x00\x00\x18ftypmp42 not a real recording")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    waiting = _mark(initialised, "projects/standup.mp4", RowState.LIVE, RECORDING_WAITS)
    _mark(initialised, "projects/review.mov", RowState.DATALESS, HYDRATION_REFUSED)
    key = f"{loop.RECORDING_PROGRESS_META}{_local_id(initialised)}:{waiting}"
    with Manifest(initialised.state_paths.db) as manifest:
        manifest.set_meta(key, "300000 1800000")
    capsys.readouterr()
    cli.main(["status", "--config", cfg])
    out = capsys.readouterr().out.splitlines()
    sid = _local_id(initialised)
    (wait,) = [line for line in out if line.startswith(f"WAITING ON YOU: 1 recording in {sid} ")]
    assert "(5 of 30 minutes)" in wait and "--confirm-install-agent" in wait
    assert any(line.startswith(f"note: 1 online-only recording in {sid} (0.0 GB)") for line in out)
    named = [
        span[span.index("agentsync ") :] for span in re.findall(r"`([^`]+)`", wait) if "agentsync " in span
    ]
    assert named == ["agentsync materialise <file>"]
    for command in named:
        _assert_fix_parses(command)


def test_status_counts_refused_files_apart_from_quarantined_ones(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Field report 2026-10-07 (U7): status's ``quarantined 11`` summed 0 quarantined and 11 refused rows,
    while the sync line and the report's Quarantine part split them. Status prints each state's own count."""
    projects = local_source_dir / "projects"
    (projects / "drawing.xyzq").write_bytes(b"\x00\x01")  # no converter: refused
    (projects / "model.dwg").write_bytes(b"\x00\x02")  # no converter: refused
    (projects / "locked.pdf").write_bytes(
        b"%PDF-1.7\n1 0 obj<</Encrypt 2 0 R>>endobj\ntrailer<</Encrypt 2 0 R>>\n%%EOF\n"
    )  # encrypted: quarantined
    cfg = str(initialised.config_path)
    assert cli.main(["sync", "--once", "--config", cfg]) == cli.EXIT_OK
    with Manifest(initialised.state_paths.db) as manifest:
        by_state, _ = manifest.state_counts("source")
    quarantined, refused = by_state[RowState.QUARANTINED], by_state[RowState.REFUSED]
    assert quarantined >= 1 and refused >= 2
    capsys.readouterr()
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_OK
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith("  source (local, live): ")]
    assert f" · quarantined {quarantined} · refused {refused} · deferred " in line, line


def test_no_one_word_condition_is_wrapped_only_for_its_trailing_comment() -> None:
    """B13 round 9 K57: J69's ``if red.private_only:`` read ``if (`` / ``red.private_only`` / ``):  # ...``,
    since ruff's formatter wraps a condition whose trailing comment runs past the line length. Such a comment
    goes on its own line above the ``if``; a condition that is multi-line on its own keeps its parentheses."""
    wrapped = re.compile(r"^[ \t]*(?:el)?if \(\n[ \t]+[\w.]+\n[ \t]*\):[ \t]*#", re.MULTILINE)
    src = Path(__file__).parents[1] / "src" / "agentsync"
    hits = [
        f"{p.relative_to(src)}: {m[0]!r}"
        for p in sorted(src.rglob("*.py"))
        for m in wrapped.finditer(p.read_text("utf-8"))
    ]
    assert hits == []


def test_an_audit_trail_on_a_read_only_volume_or_odd_suppressions_keep_the_other_governance_lines(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 23 A79's reviewer: the audit check caught only PermissionError, so EROFS on a read-only
    volume escaped and the whole governance group became one line, the legal hold lines with it; and a
    suppression list of valid JSON but the wrong shape did the same. Each is its own line now."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    owner = ["--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(["hold", "source", "--reason", "matter 7", *owner]) == cli.EXIT_OK
    governance._suppress_file(root).write_text("[]\n", encoding="utf-8")
    audit = str(governance.audit_path(root))
    real_open = os.open

    def readonly(path: Any, flags: int, *args: Any) -> int:
        if os.fspath(path) == audit and flags & os.O_WRONLY:
            raise OSError(errno.EROFS, "Read-only file system", audit)
        return real_open(path, flags, *args)

    monkeypatch.setattr(cli.os, "open", readonly)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert any(" governance.hold " in ln and "matter 7" in ln for ln in out), out
    assert any(ln.startswith("[FAIL] governance.audit ") for ln in out), out
    assert any(ln.startswith("[FAIL] governance.suppressed ") for ln in out), out
    assert not any(ln.startswith("[FAIL] governance ") for ln in out), out


def test_a_folder_where_the_manifest_belongs_is_not_judged_for_time_machine(
    initialised: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 23 A10: with a folder at manifest.sqlite, governance.time_machine warned "not excluded" with
    an ``agentsync sync`` fix the sync cannot reach (it stops on the state file first), and the report filed
    it as unexpected. The manifest is not judged there now: an [info] line points at state_dir.manifest, which
    FAILs it, and every other path not excluded still warns."""
    db = expand(initialised.state_paths.db)
    mirror = expand(initialised.docs_repo) / "mirror"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.unlink(missing_ok=True)
    db.mkdir(mode=0o700)
    monkeypatch.setattr(cli.governance, "time_machine_status", lambda config: [(db, False), (mirror, False)])
    out = cli._time_machine_checks(initialised)
    infos = [r for r in out if r.severity is doctor.Severity.INFO]
    warns = [r for r in out if r.severity is doctor.Severity.WARN]
    assert [r.detail for r in infos] == [
        "not checked: the state file is not a file; the state_dir.manifest line says why"
    ], out
    assert len(warns) == 1 and str(mirror) in warns[0].detail and str(db) not in warns[0].detail, warns
    assert any(r.name == "state_dir.manifest" and not r.ok for r in doctor._check_state_dir(initialised))


@pytest.mark.parametrize(
    "fix",
    [
        doctor.MANIFEST_FIX,
        "the person gives this account read and write access to the file ~/'state/manifest.sqlite'; its "
        "owner and mode are right, so an ACL or a privacy setting refuses it",
        "the person gives this account search access to ~/Library, a folder above the state folder",
    ],
)
def test_statuss_next_for_a_persons_fail_names_no_catalog_of_kinds(fix: str) -> None:
    """B13 round 23 A31: status's NEXT for a person's FAIL was a sentence of about 540 characters that listed
    all of doctor.PERSONS_KINDS, not the one kind its [FAIL] line names (round 24 B68). The line below states
    the fix; the NEXT says whose it is, and keeps "not a step for the agent", which the setup report counts a
    person's stop by."""
    step = cli._fail_step(doctor.CheckResult("state_dir", False, "x", doctor.Severity.ERROR, fix=fix))
    assert doctor.is_persons_fix(fix)
    assert step == (
        "the state_dir check failed: its fix on the [FAIL] line below is the person's, not a step for the "
        "agent: show it to them"
    )
    assert len(step) < 200 and setup_report._PERSONS_STEP in step


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a folder of any mode")
def test_a_state_folder_at_0500_names_the_folders_fix_and_a_next_not_sqlites_bare_line(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 23 A59: with the state folder at 0500 and every file in it 0600, a sync ended on sqlite's
    bare ``error: OperationalError: attempt to write a readonly database``, no fix and no NEXT, while status
    named ``chmod 700``: Z80's line named only a refused file. The folder's own line now, with status's fix
    for it and the state NEXT; the LaunchAgent's run (--mode) prints no NEXT."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    for side in ("-wal", "-shm"):
        root.joinpath(initialised.state_paths.db.name + side).unlink(missing_ok=True)
    capsys.readouterr()
    root.chmod(0o500)
    try:
        rc = cli.main(["sync", "--config", cfg])
        said = capsys.readouterr()
        polled = cli.main(["sync", "--mode", "poll", "--config", cfg])
        background = capsys.readouterr()
        status_rc, out = _status(cfg, capsys)
    finally:
        root.chmod(0o700)
    (state,) = [ln for ln in out if ln.startswith("[FAIL] state_dir ")]
    fix = f"chmod 700 {doctor._shell_path(root)}"
    assert state.endswith(f"(fix: {fix})"), state
    assert rc == cli.EXIT_FAILED and "OperationalError" not in said.err, said.err
    (line,) = [ln for ln in said.err.splitlines() if ln.startswith("error: ")]
    assert line == cli._folder_unwritable_line(root, fix), (
        line
    )  # B13 round 24 B102: the report's row reads it
    assert line == f"error: state: the state folder {root} cannot be written by this account (fix: {fix})"
    assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")] == [
        f"NEXT: {cli.STATE_REFUSED_STEP}"
    ]
    assert polled == cli.EXIT_FAILED and "NEXT: " not in background.out, background
    assert status_rc == cli.EXIT_FAILED


def test_the_folder_refuses_clause_reads_the_folder_a_fix_names_up_to_its_semicolon(tmp_path: Path) -> None:
    """B13 round 23 A54: lane B's Z72 fix for an ACL on the state folder itself (``read-attributes, read,
    write and search access to the folder <f>; ...``) matched no prefix, so a line naming the manifest got no
    ``: its folder refuses this account``; and the ACL branch looked for the folder followed by a space, while
    doctor writes ``<f>;``. Both prefixes now, the folder read up to ``;`` and compared with the line's path
    as written and as resolved."""
    root = tmp_path / "state"
    root.mkdir()
    db = root / "manifest.sqlite"
    for fix in (
        doctor._search_fix(Path(os.path.realpath(root))),
        doctor._parent_fix(Path(os.path.realpath(root))),
    ):
        assert fix.startswith("the person gives this account "), fix
        assert cli._folder_refuses(db, fix) == ": its folder refuses this account", fix
        assert cli._folder_refuses(root, fix) == "", fix  # the line names the folder itself


@pytest.mark.skipif(sys.platform != "darwin" or os.geteuid() == 0, reason="macOS ACLs; root ignores them")
def test_an_acl_that_denies_the_state_folder_readattr_says_whether_the_line_names_the_folder(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 23 A54, measured: with ``deny readattr`` on the state folder, curate's line names the
    manifest and the fix names the folder, so it says the folder refuses; sync's line names the folder itself,
    so it adds nothing."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    user = os.environ.get("USER") or os.getlogin()
    capsys.readouterr()
    subprocess.run(["/bin/chmod", "+a", f"user:{user} deny readattr", str(root)], check=True)
    try:
        lines = {}
        for command in ("curate", "sync"):
            assert cli.main([command, "--config", cfg]) == cli.EXIT_FAILED, command
            err = capsys.readouterr().err
            (lines[command],) = [ln for ln in err.splitlines() if ln.startswith("error: state: ")]
    finally:
        subprocess.run(["/bin/chmod", "-N", str(root)], check=True)
    head = "(fix: the person gives this account read-attributes, read, write and search access to the folder"
    assert ": its folder refuses this account (fix: " in lines["curate"] and head in lines["curate"], lines
    assert ": its folder refuses this account" not in lines["sync"] and head in lines["sync"], lines


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_heartbeat_this_account_cannot_open_is_said_once_and_an_interactive_sync_exits_1(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 23 A1, A34, A84 (round 23 ruling 5): with heartbeat.json at 0000 a sync exited 0 with four
    raw WARNING lines (two reads, one write per source) and the loop's NEXT, so the setup loop never met the
    agent's chmod that status's [FAIL] heartbeat line names. An interactive sync says it once, as an ``error:
    state:`` line with status's fix, its NEXT leads to status (the sync ran: not STATE_REFUSED_STEP's "did not
    run"), it exits 1 and records the stop beside the setup log (A9); a --mode run and install.sh's keep their
    exit and say one WARNING; a chmod 600 gives the loop back; a corrupt heartbeat keeps today's warning."""
    cfg = _synced(initialised)
    hb = expand(initialised.state_paths.heartbeat)
    setup = setup_report.default_setup_log().parent
    setup.mkdir(parents=True, exist_ok=True)
    fix = f"(fix: chmod 600 {doctor._shell_path(hb)})"
    capsys.readouterr()
    hb.chmod(0)
    try:
        rc = cli.main(["sync", "--config", cfg])
        said = capsys.readouterr()
        status_rc, out = _status(cfg, capsys)
        polled = cli.main(["sync", "--mode", "poll", "--config", cfg])
        background = capsys.readouterr()
        monkeypatch.setenv(cli.NO_NEXT_HINT_ENV, "1")
        installed = cli.main(["sync", "--config", cfg])
        under_install = capsys.readouterr()
        monkeypatch.delenv(cli.NO_NEXT_HINT_ENV)
    finally:
        hb.chmod(0o600)
    assert rc == cli.EXIT_FAILED, said
    (line,) = [ln for ln in said.err.splitlines() if ln.strip()]  # no WARNING lines beside it
    assert line == f"error: state: {hb} cannot be opened: Permission denied {fix}", line
    assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")] == [
        f"NEXT: {cli.HEARTBEAT_REFUSED_STEP}"
    ]
    assert "did not run" not in cli.HEARTBEAT_REFUSED_STEP
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] heartbeat ")]
    assert status_rc == cli.EXIT_FAILED and failed.endswith(fix), failed
    (stop,) = (setup / cli.SYNC_STOPS_LOG).read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ sync-stop file=heartbeat rc=1 owner=agent kind=refused", stop
    ), stop
    for run_rc, got in ((polled, background), (installed, under_install)):
        assert run_rc == cli.EXIT_OK and "NEXT: " not in got.out, got
        warned = [ln for ln in got.err.splitlines() if "heartbeat" in ln]
        assert len(warned) == 1 and warned[0].endswith(fix) and " WARNING " in warned[0], got.err
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    again = capsys.readouterr()
    assert "error: " not in again.err and cli.HEARTBEAT_REFUSED_STEP not in again.out, again
    assert any(ln.startswith("NEXT: ") for ln in again.out.splitlines())
    hb.write_text("{not json", encoding="utf-8")  # corrupt: doctor's WARN, which the next pass rewrites
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert cli.HEARTBEAT_REFUSED_STEP not in capsys.readouterr().out


def test_add_source_over_a_folder_at_the_manifest_says_it_stopped_before_it_finished(
    initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 26 E42: D44's NEXT said "so this command did not run" after add-source, which had already
    added the source before it stopped on a folder at the manifest. The NEXT says the command stopped before
    it finished, true of add-source and init as of curate and hold."""
    cfg = str(initialised.config_path)
    db = expand(initialised.state_paths.db)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    db.mkdir()
    folder = tmp_path / "contoso-more"
    folder.mkdir()
    (folder / "notes.txt").write_text("Contoso notes\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["add-source", str(folder), "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert "contoso-more" in load_config(Path(cfg)).config_path.read_text(encoding="utf-8"), (
        "the source is added"
    )
    assert [ln for ln in out.out.splitlines() if ln.startswith("NEXT")] == [
        f"NEXT: {cli.STATE_MISPLACED_COMMAND_STEP}"
    ], out
    assert "did not run" not in cli.STATE_MISPLACED_COMMAND_STEP
    assert "stopped before it finished" in cli.STATE_MISPLACED_COMMAND_STEP


@pytest.mark.parametrize("where", ["the state folder", "a folder above it"])
def test_curate_and_the_governance_commands_over_a_state_folder_that_is_a_file_say_syncs_words(
    initialised: Config, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    """B13 round 24 B88, B89: with a file where the state folder (or a folder above it) belongs, ``curate``
    exited 0 with a "cannot read the loop state ... fix or remove it by hand" WARNING and "(see NEXT)" with no
    NEXT, and ``hold --list`` named a holds.json that does not exist. Each says sync's line, state_dir's words
    and the person's move, with sync's NEXT, and exits 1; an ENOTDIR under a healthy state folder keeps its
    own words."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    args = cli.build_parser().parse_args(["hold", "--list", "--config", cfg])
    elsewhere = governance.GovernanceError("x: unreadable")
    elsewhere.__cause__ = NotADirectoryError(errno.ENOTDIR, "Not a directory", str(root.parent / "y" / "z"))
    assert cli._non_folder_said(args, elsewhere) is None  # the control: the state folder is a folder
    file = root if where == "the state folder" else root.parent
    file.rename(file.with_name(file.name + ".kept"))
    file.write_text("not a folder\n", encoding="utf-8")
    for argv in (["curate"], ["hold", "--list"], ["accept-deletions", _local_id(initialised)]):
        capsys.readouterr()
        rc = cli.main([*argv, "--config", cfg])
        said = capsys.readouterr()
        text = said.out + said.err
        assert rc == cli.EXIT_FAILED, (argv, text)
        (line,) = [ln for ln in said.err.splitlines() if ln.strip()]
        assert line.startswith("error: state: ") and "is a file, not a folder" in line, line
        assert "(fix: the person moves " in line, line
        assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")] == [
            f"NEXT: {cli.STATE_MISPLACED_COMMAND_STEP}"  # no sync ran: not "this sync" (B13 round 25 D44)
        ], (argv, said.out)
        assert "this sync" not in cli.STATE_MISPLACED_COMMAND_STEP
        assert "fix or remove it by hand" not in text and "(see NEXT)" not in text, (argv, text)
        assert "holds.json" not in text and "Errno" not in text, (argv, text)


@pytest.mark.parametrize("body", ["{not json", "[]"])
def test_status_over_a_corrupt_heartbeat_keeps_every_line_and_names_no_python_class(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path, body: str
) -> None:
    """B13 round 24 B88, B90: over a heartbeat.json that is not valid JSON (or not an object) status printed
    "status: cannot read the state: ValueError: ..." in place of its config, docs repo, lock, last runs and
    per-source lines: its own second read had no guard. The [warn] heartbeat line says why; every line stays,
    and a row's last success is unknown, never "never", over a file that cannot be parsed."""
    cfg = _synced(initialised)
    expand(initialised.state_paths.heartbeat).write_text(body, encoding="utf-8")
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_OK, out
    assert not any("ValueError" in ln or "cannot read the state" in ln for ln in out), out
    assert any(ln.startswith("lock: ") for ln in out) and any(ln.startswith("last runs: ") for ln in out), out
    rows = [ln for ln in out for s in initialised.sources if ln.startswith(f"  {s.id} (")]
    assert len(rows) == len(initialised.sources), out
    assert all("last success unknown (heartbeat.json is not valid" in ln for ln in rows), rows
    report = tmp_path / "r.md"
    assert cli.main(["setup-report", "--out", str(report), "--config", cfg]) == cli.EXIT_OK
    written = report.read_text(encoding="utf-8")
    assert "ValueError" not in written and "last success unknown (heartbeat.json is not valid" in written


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_heartbeat_this_account_cannot_open_is_said_when_no_source_writes_one(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 24 B71: with every source paused no heartbeat write is tried, so a heartbeat.json at 0000
    went unsaid: the sync exited 0 with an empty stderr (its read was logged at DEBUG, on the word that the
    CLI says it), while status FAILed it. The cycle's read is the test then: an interactive sync says it once
    and exits 1, as when a write is refused; a --mode run exits 0 with one WARNING ending in the fix."""
    cfg = _synced(initialised)
    path = initialised.config_path
    text = path.read_text(encoding="utf-8")
    for kind in ('kind = "local"', 'kind = "inbox"'):
        text = text.replace(kind, f'{kind}\nstate = "paused"')
    path.write_text(text, encoding="utf-8")
    hb = expand(initialised.state_paths.heartbeat)
    fix = f"(fix: chmod 600 {doctor._shell_path(hb)})"
    capsys.readouterr()
    hb.chmod(0)
    try:
        rc = cli.main(["sync", "--config", cfg])
        said = capsys.readouterr()
        polled = cli.main(["sync", "--mode", "poll", "--config", cfg])
        background = capsys.readouterr()
    finally:
        hb.chmod(0o600)
    assert rc == cli.EXIT_FAILED, said
    (line,) = [ln for ln in said.err.splitlines() if ln.strip()]
    assert line == f"error: state: {hb} cannot be opened: Permission denied {fix}", line
    assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")] == [
        f"NEXT: {cli.HEARTBEAT_REFUSED_STEP}"
    ]
    assert polled == cli.EXIT_OK and "NEXT: " not in background.out, background
    warned = [ln for ln in background.err.splitlines() if "heartbeat" in ln]
    assert len(warned) == 1 and warned[0].endswith(fix) and " WARNING " in warned[0], background.err


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_foreground_sync_that_stops_on_a_state_file_records_its_role_beside_the_setup_log(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 23 A9 (cli's half; lane RA reads it): a step-3 sync that stopped on a state file the agent's
    chmod then fixed left no trace, so the report said "fully one command" with no Items. A foreground sync
    appends ``<UTC> sync-stop file=<role> rc=1 owner=<agent|person>`` beside install.log, no path, a line the
    install.log reader never takes for an install run; only when the setup folder is there, and never for a
    LaunchAgent's run."""
    cfg = _synced(initialised)
    lock = expand(initialised.state_paths.lock)
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    lock.chmod(0)
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED  # no setup folder: nothing written
        assert not stops.parent.exists()
        stops.parent.mkdir(parents=True)
        assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_FAILED
        assert not stops.exists()
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    finally:
        lock.chmod(0o600)
    capsys.readouterr()
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    assert line.endswith(" sync-stop file=lock rc=1 owner=agent kind=refused") and str(lock) not in line, line
    assert setup_report._INSTALL_LINE_RE.match(line) is None
    assert stat.S_IMODE(stops.stat().st_mode) == 0o600
    # B13 round 24 B66: the writer's line through the report's own reader, so a renamed file, a timestamp the
    # reader does not parse or a role or owner word it does not take turns this red, not the report silent
    assert cli.SYNC_STOPS_LOG == setup_report._SYNC_STOPS_NAME
    since = datetime(2000, 1, 1, tzinfo=UTC)
    (read,) = setup_report._read_sync_stops(stops.parent / "install.log", since, None)
    assert (read.file, read.owner, read.kind, read.ended_ok) == ("lock", "agent", "refused", None)


@pytest.mark.parametrize(
    ("how", "detail"),
    [("missing", None), ("short", "short"), ("unread", "unread"), ("short-unread", "short-unread")],
)
def test_a_lost_manifests_sync_stop_records_which_lost_kind_stopped_it(
    initialised: Config, capsys: pytest.CaptureFixture[str], how: str, detail: str | None
) -> None:
    """B13 round 29 C210 (ruling 30): sync-stops.log recorded a lost manifest's stop as kind=lost alone, so a
    closed stop over an unread heartbeat or a too-short manifest read "missing after earlier syncs". A
    detail line follows it in the same write, with the same stamp; the stop line stays what older readers
    parse, and the plain missing manifest writes none."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    db, hb = expand(sp.db), expand(sp.heartbeat)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    if how.startswith("short"):
        db.write_bytes(b"")
    if how.endswith("unread"):
        hb.write_text("{", encoding="utf-8")
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()
    lines = stops.read_text(encoding="utf-8").splitlines()
    assert lines[0].endswith(" sync-stop file=manifest rc=1 owner=person kind=lost"), lines
    if detail is None:
        assert len(lines) == 1, lines
    else:
        assert lines[1:] == [f"{lines[0].split()[0]} sync-stop-detail lost={detail}"], lines
    since = datetime(2000, 1, 1, tzinfo=UTC)
    (read,) = setup_report._read_sync_stops(stops.parent / "install.log", since, None)
    assert (read.file, read.kind) == ("manifest", "lost"), read  # an older reader skips the detail


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-600 folder")
def test_a_sync_stop_its_folder_refused_is_recorded_on_the_folder_not_the_file(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 24 B16 (lane RA's reader, cli's writer): a sync refused by its state folder, not by a file in
    it, wrote the file's role (``file=manifest`` or ``file=lock``) though its line says the folder refuses and
    its fix is the folder's chmod 700. The line names the folder."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    capsys.readouterr()
    root.chmod(0o600)
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    finally:
        root.chmod(0o700)
    said = capsys.readouterr()
    assert ": its folder refuses this account (fix: chmod 700 " in said.err, said.err
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"\S+ sync-stop file=state-folder rc=1 owner=agent kind=refused", line), line


def test_a_sync_stop_on_a_state_folder_that_is_a_file_is_recorded_as_misplaced_not_refused(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 24 B82: a sync stopped by a file where the state folder belongs wrote ``file=state-folder
    rc=1 owner=person``, which the report read as "which this account could not open": nothing was refused.
    The line carries its kind, ``misplaced``, which the report's reader takes (its words for it: lane RA)."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    root.rename(root.with_name(root.name + ".kept"))
    root.write_text("not a folder\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    said = capsys.readouterr()
    assert "is a file, not a folder" in said.err and f"NEXT: {cli.STATE_MISPLACED_STEP}" in said.out, said
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"\S+ sync-stop file=state-folder rc=1 owner=person kind=misplaced", line), line
    since = datetime(2000, 1, 1, tzinfo=UTC)
    (read,) = setup_report._read_sync_stops(stops.parent / "install.log", since, None)
    assert (read.file, read.owner, read.kind) == ("state-folder", "person", "misplaced")


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a folder of any mode")
@pytest.mark.parametrize(
    # a fifo at the -shm: sqlite's IOERR_LOCK; at the -wal a sync with nothing to write ends 0 (the pipe takes
    # its write), while status FAILs it: no stop to word there
    ("side", "mode"),
    [("-wal", 0o700), ("-shm", 0o700), ("-shm", 0o000), ("-shm", None)],
)
def test_a_side_file_that_is_a_folder_stops_every_command_on_statuss_line_and_the_persons_next(
    initialised: Config, capsys: pytest.CaptureFixture[str], side: str, mode: int | None
) -> None:
    """B13 round 25 D2, D8, D21, D70 (ruling 12): a folder at the manifest's -wal or -shm made sync, poll,
    curate and init print "error: OperationalError: unable to open database file" (or "attempt to write a
    readonly database"), exit 1, with no fix, no NEXT and no sync-stops.log line, while status FAILed it with
    the person's move aside. Each prints status's own state_dir.files line as ``error: state: <detail> (fix:
    <fix>)`` and exits 1; a foreground sync gives the misplaced NEXT and records ``file=manifest-<side>
    owner=person kind=misplaced``; poll prints the line alone. Status reads the cause in not-a-file words."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    there = db.with_name(db.name + side)
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    there.unlink(missing_ok=True)
    if mode is None:  # a fifo: sqlite's IOERR, not CANTOPEN (lane B's reviewer)
        os.mkfifo(there)
    else:
        there.mkdir(mode=mode)
    (want,) = [r for r in doctor._check_state_dir(initialised) if r.name == "state_dir.files" and not r.ok]
    said = f"error: state: {want.detail} (fix: {want.fix})"
    role = doctor.SIDE_ROLES[side]
    kind = "a fifo" if mode is None else "a folder"
    assert want.detail == f"{there} is {kind}, not a file: {role} belongs there", want
    assert want.fix is not None and want.fix.endswith(
        f"moves {doctor._shell_path(there)} aside, keeping a copy"
    )
    assert ("chmod 700" in want.fix) == (mode == 0), want.fix  # a shut folder is opened first (D72)
    capsys.readouterr()
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        out = capsys.readouterr()
        assert out.err.splitlines() == [said], out.err
        assert [x for x in out.out.splitlines() if x.startswith("NEXT")] == [
            f"NEXT: {cli.STATE_MISPLACED_STEP}"
        ]
        (line,) = stops.read_text(encoding="utf-8").splitlines()
        assert re.fullmatch(rf"\S+ sync-stop file=manifest{side} rc=1 owner=person kind=misplaced", line), (
            line
        )
        assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_FAILED
        out = capsys.readouterr()
        assert out.err.splitlines() == [said] and "NEXT" not in out.out, out
        assert len(stops.read_text(encoding="utf-8").splitlines()) == 1
        for command in ("init", "curate"):
            # a 0700 folder at the -shm let both read past it and exit 0 with no words, curate sending the
            # agent to a sync that stops on it: both judge the sides before any open (B13 round 26 E22, E65)
            rc = cli.main([command, "--config", cfg])
            out = capsys.readouterr()
            assert rc == cli.EXIT_FAILED and said in out.err.splitlines(), (command, out)
            assert "0 findings" not in out.out and "sync` again" not in out.out, (command, out)
            assert f"NEXT: {cli.STATE_MISPLACED_COMMAND_STEP}" in out.out.splitlines(), (command, out)
            assert "OperationalError" not in out.err + out.out, (command, out)
        assert cli.main(["status", "--config", cfg]) == cli.EXIT_FAILED
        status = capsys.readouterr().out
        if (side, mode) != ("-shm", 0o700):  # status's read-only open reads past a 0700 folder there
            assert f"cannot read the state: {role} is not a file; the state_dir.files line says why" in status
        assert "this account cannot open the state file" not in status, status
        assert "the state file cannot be opened" not in status, status
    finally:
        if mode is not None:
            there.chmod(0o700)


def _manifest_gone(config: Config, *, heartbeat: bool) -> Path:
    """The manifest and its sides removed after a sync, heartbeat.json kept or moved aside; the db path."""
    sp = config.state_paths
    db = expand(sp.db)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    if not heartbeat:
        expand(sp.heartbeat).rename(expand(sp.heartbeat).with_name("heartbeat.kept.json"))
    return db


@pytest.mark.parametrize(
    ("link", "heartbeat"),
    [
        ("into a missing folder", False),
        ("to itself", False),
        ("to itself", True),
        ("through a file", False),
        ("through a file", True),
        ("into a usable folder", False),
    ],
)
def test_a_manifest_link_a_sync_stops_on_stops_curate_and_never_reads_as_a_new_start(
    initialised: Config, capsys: pytest.CaptureFixture[str], link: str, heartbeat: bool
) -> None:
    """B13 round 26 E40, E41, E45: with the manifest a link to nothing in a missing folder (no heartbeat), a
    link loop (with or without one) or a link through a regular file, curate said "0 findings", exit 0, and
    sent the agent to a sync that stops on it; status said "the next sync starts a new one over N pages"
    beside the FAIL that sync stops on; and the link through a file got a false ACL line and a sync line with
    no fix. Each stops curate and the sync on status's own state_dir.manifest line, with a NEXT, and status's
    manifest line says the next sync stops on it. A link into a folder this account can use is a first
    start: curate runs, and status says the next sync starts a new manifest."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    db = _manifest_gone(initialised, heartbeat=heartbeat)
    if link == "into a missing folder":
        db.symlink_to(root / "gone" / "manifest.sqlite")
    elif link == "to itself":
        db.symlink_to(db)
    elif link == "through a file":
        (root / "afile").write_text("", encoding="utf-8")
        db.symlink_to(root / "afile" / "manifest.sqlite")
    else:
        (root / "usable").mkdir(mode=0o700)
        db.symlink_to(root / "usable" / "manifest.sqlite")
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    fails = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert not [ln for ln in out if "by an ACL" in ln], out  # never the link's own mode (E45)
    curated = cli.main(["curate", "--config", cfg])
    said = capsys.readouterr()
    if link == "into a usable folder":
        assert not fails and curated == cli.EXIT_OK, (out, said)
        assert any(ln.startswith("manifest: none yet (the next sync starts a new one over ") for ln in out), (
            out
        )
        return
    (failed,) = fails
    line = "error: state: " + failed.split(" — ", 1)[1]
    lost = heartbeat and link == "through a file"  # manifest_lost reads ENOTDIR as a missing file (E45)
    manifest = (
        "manifest: missing (earlier syncs recorded; the person decides: see state_dir.manifest)"
        if lost
        else "manifest: none (the next sync stops on it; the person decides: see state_dir.manifest)"
    )
    assert rc == cli.EXIT_FAILED and manifest in out, out
    assert not [ln for ln in out if ln.startswith("manifest: none yet")], out
    assert curated == cli.EXIT_FAILED and said.err.splitlines() == [line], said
    assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT")] == [
        f"NEXT: {cli.STATE_MISPLACED_COMMAND_STEP}"
    ] and "0 findings" not in said.out, said.out
    if link == "to itself":
        assert "is a symlink loop, not the state file" in line, line
    else:
        assert "whose folder does not exist or refuses a write" in line, line
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    said = capsys.readouterr()
    assert said.err.splitlines() == [line], said.err
    assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT")] == [
        f"NEXT: {cli.STATE_MISPLACED_STEP}"
    ]


@pytest.mark.parametrize("side", ["-wal", "-shm"])
@pytest.mark.parametrize(
    "link", ["to nothing in a usable folder", "to a file", "to nothing in a shut folder"]
)
def test_a_side_file_link_is_no_file_sqlite_opens_and_its_fix_leads_to_a_clean_sync(
    initialised: Config, capsys: pytest.CaptureFixture[str], side: str, link: str
) -> None:
    """B13 round 26 E62, E46, E75: sqlite opens a -wal or -shm only where it is, never through a link, so a
    link there to nothing in a writable folder, or to a regular file, stopped every sync on "unable to open
    database file" while status passed it (or FAILed a link's own 0755 with a chmod 600 that follows the link
    and never clears). Any link at a side is status's state_dir.files FAIL in not-a-file words with the
    person's move aside, the words its unread line and listing note already use (E46); sync stops on that
    line; doing what it says ends in a clean sync. Beside a manifest that is itself a link, a side link is
    harmless (sqlite keeps its sides by the target): no FAIL."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    db = expand(initialised.state_paths.db)
    there = db.with_name(db.name + side)
    there.unlink(missing_ok=True)
    old = os.umask(0o022)
    try:
        if link == "to a file":
            (root / "elsewhere").write_text("", encoding="utf-8")
            there.symlink_to(root / "elsewhere")
        elif link == "to nothing in a usable folder":
            there.symlink_to(root / "x")
        else:
            (root / "shut").mkdir(mode=0o500)
            there.symlink_to(root / "shut" / "x")
    finally:
        os.umask(old)
    kind = "a symlink to a file" if link == "to a file" else "a symlink to nothing"
    words = f"{there} is {kind}, not a file: {doctor.SIDE_ROLES[side]} belongs there"
    fix = f"the person moves {doctor._shell_path(there)} aside, keeping a copy"
    try:
        assert doctor.side_not_a_file_at(db) == there
        assert setup_report._dangling_state(initialised) == [], "a side link is the side's bucket (E75)"
        capsys.readouterr()
        rc, out = _status(cfg, capsys)
        (failed,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.files ")]
        assert rc == cli.EXIT_FAILED and failed.endswith(f" — {words} (fix: {fix})"), out
        assert not [ln for ln in out if "readable by others" in ln or "by an ACL" in ln], out
        assert not [ln for ln in out if "points the link" in ln], "one fix, the move aside (E46)"
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        said = capsys.readouterr()
        assert said.err.splitlines() == [f"error: state: {words} (fix: {fix})"], said.err
    finally:
        if (root / "shut").exists():
            (root / "shut").chmod(0o700)
    there.rename(there.with_name(there.name + ".kept"))  # the person's fix, followed
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()


def test_a_side_link_beside_a_manifest_link_is_harmless_and_a_linked_manifest_reads_its_targets_mode(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 26 E62 (a side link beside a manifest link: sqlite keeps the sides by the target, so no FAIL)
    and E63: a manifest linked to a 0600 file FAILed "readable by others: manifest.sqlite (0755)", the link's
    own mode under umask 022, with a chmod 600 that follows the link and never clears. It is judged by its
    target: 0600 passes; a 0644 target FAILs, and the chmod named clears it."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    db = expand(initialised.state_paths.db)
    real = root / "real.sqlite"
    for name in ("", "-wal", "-shm"):
        here = db.with_name(db.name + name)
        if here.exists():
            here.rename(real.with_name(real.name + name))
    old = os.umask(0o022)
    try:
        db.symlink_to(real)
        db.with_name(db.name + "-wal").symlink_to(root / "nowhere")  # stale, beside a manifest link
    finally:
        os.umask(old)
    assert stat.S_IMODE(db.lstat().st_mode) == 0o755 and stat.S_IMODE(real.stat().st_mode) == 0o600
    files = [r for r in doctor._check_state_dir(initialised) if r.name == "state_dir.files"]
    assert [r.ok for r in files] == [True] and "0600" in files[0].detail, files
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()
    real.chmod(0o644)
    (loose,) = [r for r in doctor._check_state_dir(initialised) if r.name == "state_dir.files"]
    assert not loose.ok and "(0644)" in loose.detail and loose.fix == f"chmod 600 {doctor._shell_path(db)}"
    db.chmod(0o600)  # what the fix runs: chmod follows the link
    # status's read-only probe of the 0644 target made its -shm 0644 too (X78), by the target, where sqlite
    # keeps it: judged there since B13 round 27 P42, and its own chmod clears it
    sides = doctor.manifest_sides(db)
    named = {doctor._shell_path(x) for x in sides}
    for r in doctor._check_state_dir(initialised):
        if r.name == "state_dir.files" and not r.ok:
            assert r.fix is not None and r.fix.startswith("chmod 600 ~/"), r
            assert all(f"{x}" in r.fix for x in named if x.split("/")[-1].rstrip("'") in r.detail), r
            for x in sides:
                if x.exists():
                    x.chmod(0o600)
    assert [r.ok for r in doctor._check_state_dir(initialised) if r.name == "state_dir.files"] == [True]


def test_a_dangling_manifest_link_followed_by_its_fix_ends_in_a_clean_sync(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 25 D71: a link to nothing at manifest.sqlite, into a folder that does not exist, over earlier
    passes: with heartbeat.json alone moved aside the sync said only "error: <db> cannot be opened: No such
    file or directory", no fix and no NEXT. It gives status's state_dir.manifest line, the misplaced NEXT and
    a stop record; the fix followed (remove the link, move heartbeat.json aside) ends in a sync that exits
    0."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    db, beat = expand(sp.db), expand(sp.heartbeat)
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    db.symlink_to(db.parent / "gone" / "manifest.sqlite")
    (fail,) = [r for r in doctor._check_state_dir(initialised) if r.name == "state_dir.manifest" and not r.ok]
    assert fail.fix is not None and fail.fix.startswith(
        f"the person removes the link first: rm {doctor._shell_path(db)}"
    )
    beat.rename(beat.with_name("heartbeat.kept.json"))  # the lost guard's move alone: the link still stops it
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr()
    (err,) = out.err.splitlines()
    assert (
        err.startswith(f"error: state: {db} is a symlink to ") and "(fix: the person points the link" in err
    ), err
    assert f"NEXT: {cli.STATE_MISPLACED_STEP}" in out.out.splitlines(), out
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"\S+ sync-stop file=manifest rc=1 owner=person kind=misplaced", line), line
    db.unlink()  # and the link removed, as the fix says
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()


@pytest.mark.parametrize("where", ["manifest", "-wal"])
def test_an_incomplete_listing_beside_a_state_file_that_is_not_a_file_says_so(
    initialised: Config, where: str
) -> None:
    """B13 round 25 D23 (lane RA's item, this file) and D8: beside a folder where the manifest belongs the
    incomplete-listing warn said "the state file cannot be read", and beside a folder at the -wal "this
    account cannot open the state file", while every other line says it is not a file. Each gets its own
    note, the person's, with the line that says what to do."""
    cfg = _synced(initialised)
    assert cfg
    db = expand(initialised.state_paths.db)
    for name in ("-wal", "-shm") if where == "-wal" else ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    db.with_name(db.name + ("" if where == "manifest" else where)).mkdir(mode=0o700)
    warn = doctor.CheckResult(
        name="heartbeat.contoso",
        ok=False,
        detail=doctor.LISTING_INCOMPLETE + "3 passes",
        severity=doctor.Severity.WARN,
        fix="sync again",
    )
    exc = sqlite3.OperationalError("unable to open database file")
    exc.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN  # type: ignore[attr-defined]
    (out,) = cli._listings_unread([warn], exc, db.parent)
    side = db.with_name(db.name + "-wal")  # named by its role since B13 round 27 P16, P146
    note = (
        doctor.LISTING_STATE_NOT_FILE_NOTE if where == "manifest" else doctor.listing_state_side_note([side])
    )
    assert out.note == note and out.fix is None, out
    assert "cannot be read" not in note and "cannot open" not in note


@pytest.mark.parametrize("link", ["into a missing folder", "a loop"])
def test_a_manifest_link_status_fails_stops_the_sync_on_its_line_and_status_names_it_first(
    initialised: Config, capsys: pytest.CaptureFixture[str], link: str
) -> None:
    """B13 round 25 D43: status FAILed a manifest link into a missing folder (B64) or a loop there, while the
    sync printed only "error: <db> cannot be opened: No such file or directory" (or "Too many levels of
    symbolic links"), no fix, no NEXT and no stop record; and status's own NEXT was the loop's "run sync",
    which led back to that stop. The sync gives status's line, the misplaced NEXT and a stop record; status
    leads with the FAIL's fix."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    db = expand(sp.db)
    expand(sp.heartbeat).rename(expand(sp.heartbeat).with_name("heartbeat.kept.json"))
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    db.symlink_to(db if link == "a loop" else db.parent / "gone" / "manifest.sqlite")
    (fail,) = [r for r in doctor._check_state_dir(initialised) if r.name == "state_dir.manifest" and not r.ok]
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert out.err.splitlines() == [f"error: state: {fail.detail} (fix: {fail.fix})"], out.err
    assert [ln for ln in out.out.splitlines() if ln.startswith("NEXT")] == [
        f"NEXT: {cli.STATE_MISPLACED_STEP}"
    ]
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"\S+ sync-stop file=manifest rc=1 owner=person kind=misplaced", line), line
    rc, lines = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED and lines[0].startswith("NEXT: the state_dir.manifest check failed"), lines
    report = setup_report.default_setup_log().parent / "r.md"
    assert cli.main(["setup-report", "--out", str(report), "--config", cfg]) == cli.EXIT_OK
    (loop_line,) = [ln for ln in report.read_text(encoding="utf-8").splitlines() if ln.startswith("- Loop: ")]
    assert "NEXT: the state_dir.manifest check failed" in loop_line, (
        loop_line
    )  # status's NEXT, the report's too
    capsys.readouterr()
    agent = doctor.CheckResult(
        name="skill", ok=False, detail="x", severity=doctor.Severity.ERROR, fix="chmod 700 y"
    )
    (manifest,) = [
        r for r in doctor._check_state_dir(initialised) if r.name == "state_dir.manifest" and not r.ok
    ]
    assert cli._manifest_first([agent, manifest]) == cli._fail_step(
        manifest
    )  # never the agent's fix sorted first
    exc = ManifestPathError(f"{db} cannot be opened", errno.ELOOP if link == "a loop" else errno.ENOENT)
    exc.filename = str(db)
    words = cli._unread_words(exc, config=initialised)  # a link to nothing is no "not a file"
    if link == "a loop":
        assert words == "the state file is not a file; the state_dir.manifest line says why", words
    else:
        assert (
            words
            == "the state file's link points into a missing folder; the state_dir.manifest line says why"
        )


def test_a_new_manifest_names_each_page_it_removed_and_did_not_write_back(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 25 D40: B37's quiet reset logged each orphan page at DEBUG, assuming the run wrote every one
    back; a page whose source file had gone was deleted and committed with no line above DEBUG. Each page
    not written back is a WARNING that names it; the note and the rebuild of the rest stay as B37 made
    them."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    mirror = initialised.layout.mirror
    before = {
        p.relative_to(initialised.docs_repo).as_posix() for p in mirror.rglob("*.md") if p.name != "CLAUDE.md"
    }
    gone = sorted(p for p in local_source_dir.rglob("*") if p.is_file() and not p.name.startswith("."))[0]
    gone.unlink()
    db = expand(sp.db)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    expand(sp.heartbeat).rename(expand(sp.heartbeat).with_name("heartbeat.kept.json"))
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    rebuilt = capsys.readouterr()
    after = {
        p.relative_to(initialised.docs_repo).as_posix() for p in mirror.rglob("*.md") if p.name != "CLAUDE.md"
    }
    removed = sorted(before - after)
    assert removed, (before, after)
    warned = [ln for ln in rebuilt.err.splitlines() if " WARNING " in ln]
    assert len(warned) == len(removed), rebuilt.err
    for rel in removed:
        assert any(
            f"removed orphan mirror page {rel} (not written back by this run)" in ln for ln in warned
        ), warned


@pytest.mark.parametrize("lose_one", [True, False], ids=["one-file-gone", "every-file-back"])
def test_a_new_start_counts_each_page_it_removed_and_continues_the_run_numbers(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str], lose_one: bool
) -> None:
    """B13 round 26 E9, E10 (ruling 14): the person's new start (manifest gone, heartbeat.json aside) removed
    the page of a file that had gone, and its commit said "0d", its CHANGELOG nothing and the note "every
    file is converted again"; and the new manifest numbered its run 1 again, so append_changelog found the
    old "run 1" heading of the same day and skipped the section, and the commit's Agentsync-Run trailer
    repeated the old one. The new start continues the run numbers, its commit and CHANGELOG count each page
    removed as a deletion, and the note says how many came back; with every file back it says 0d, as
    before."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    sp = initialised.state_paths
    month = initialised.layout.changelog_dir / f"{datetime.now(UTC):%Y-%m}.md"
    heading = re.compile(r"^## \d{4}-\d{2}-\d{2} · run (\d+) · ", re.MULTILINE)
    (old_run,) = [int(n) for n in heading.findall(month.read_text(encoding="utf-8"))]
    old_trailer = subprocess.run(
        ["git", "-C", str(repo), "log", "-1", "--format=%(trailers:key=Agentsync-Run,valueonly)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    pages = sorted(
        p.relative_to(repo).as_posix()
        for p in initialised.layout.mirror.rglob("*.md")
        if p.name != "CLAUDE.md"
    )
    files = sorted(p for p in local_source_dir.rglob("*") if p.is_file() and not p.name.startswith("."))
    if lose_one:
        files[0].unlink()
    (local_source_dir / "contoso-notes.txt").write_text("Contoso planning notes\n", encoding="utf-8")
    db = expand(sp.db)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    expand(sp.heartbeat).rename(expand(sp.heartbeat).with_name("heartbeat.kept.json"))
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr().out
    after = {
        p.relative_to(repo).as_posix()
        for p in initialised.layout.mirror.rglob("*.md")
        if p.name != "CLAUDE.md"
    }
    removed = sorted(set(pages) - after)
    assert len(removed) == (1 if lose_one else 0), (pages, after)
    (note,) = [ln for ln in out.splitlines() if ln.startswith("note: a new manifest was started over ")]
    over = plural(len(pages), "existing mirror page")
    if lose_one:
        assert note == (
            f"note: a new manifest was started over {over}; {len(pages) - 1} written back, 1 removed "
            "(its file is gone or was not converted)"
        ), note
    else:
        assert note == f"note: a new manifest was started over {over}; every file is converted again", note
    show = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "show",
            "--stat",
            "--format=%s%n%(trailers:key=Agentsync-Run,valueonly)",
            "HEAD",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    subject, trailer = show.splitlines()[:2]
    assert f" {len(removed)}d " in f"{subject} ", subject
    assert trailer.strip() and trailer.strip() != old_trailer, (trailer, old_trailer)
    assert f"CHANGELOG/{month.name}" in show, show
    text = month.read_text(encoding="utf-8")
    runs = [int(n) for n in heading.findall(text)]
    assert len(runs) == 2 and runs[0] == old_run and runs[1] > old_run, runs
    assert f"run {runs[1]} · mode " in out and int(trailer) == runs[1], out
    section = text[text.rindex("\n## ") :]
    for rel in removed:
        assert f"- D `{rel}`" in section, section


@pytest.mark.parametrize("lose_another", [False, True], ids=["notice-only", "notice-and-a-file-gone"])
def test_a_new_start_counts_a_deletion_notice_it_removed_apart(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str], lose_another: bool
) -> None:
    """B13 round 27 P116: a file reported gone leaves a deletion notice (``status: deleted``). The person's
    new start removed that notice as an orphan, and its commit, CHANGELOG and note counted it as a second
    deletion of the same file ("1d", a second "- D" line, "1 removed"). The notice's removal is no new
    deletion: the subject counts only files newly gone, the CHANGELOG and the note say the notice apart, and
    the commit still removes the page."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    files = sorted(p for p in local_source_dir.rglob("*") if p.is_file() and not p.name.startswith("."))
    files[0].unlink()
    for _ in range(2):  # absent from two complete passes: a deletion notice
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    notices = [
        p.relative_to(repo).as_posix()
        for p in initialised.layout.mirror.rglob("*.md")
        if "\nstatus: deleted\n" in p.read_text(encoding="utf-8")
    ]
    assert len(notices) == 1, notices
    (notice,) = notices
    before = {p.relative_to(repo).as_posix() for p in initialised.layout.mirror.rglob("*.md")}
    if lose_another:
        files[1].unlink()
    _manifest_gone(initialised, heartbeat=False)
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    out = capsys.readouterr()
    after = {p.relative_to(repo).as_posix() for p in initialised.layout.mirror.rglob("*.md")}
    gone = sorted(before - after - {notice})
    assert notice not in after and len(gone) == int(lose_another), (gone, notice)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
        ).stdout

    subject = git("log", "-1", "--format=%s")
    assert f" {len(gone)}d " in subject, subject
    assert notice in git("show", "--name-status", "--format=", "HEAD"), "the commit removes the notice"
    month = initialised.layout.changelog_dir / f"{datetime.now(UTC):%Y-%m}.md"
    text = month.read_text(encoding="utf-8")
    section = text[text.rindex("\n## ") :]
    assert f"- D `{notice}`" not in section, section
    assert f"- removed deletion notice `{notice}` (its file was already reported gone)" in section, section
    assert text.count(f"- D `{notice}`") == 1, "the file's deletion stays counted once"
    for rel in gone:
        assert f"- D `{rel}`" in section, section
    (note,) = [ln for ln in out.out.splitlines() if ln.startswith("note: a new manifest was started over ")]
    removed = "1 removed (its file is gone or was not converted), " if lose_another else ""
    tail = f"; {len(before) - 2 - len(gone)} written back, {removed}1 deletion notice removed "
    assert note.endswith(tail + "(its file was already reported gone)"), note
    warned = [ln for ln in out.err.splitlines() if " WARNING " in ln]
    assert any(
        f"removed deletion notice {notice} (its file was already reported gone)" in ln for ln in warned
    )
    assert len(warned) == 1 + len(gone), warned


def test_a_background_new_start_keeps_the_deletion_notices_it_removed_apart_for_the_next_sync(
    initialised: Config,
    local_source_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B13 round 27 P116 with round 26 E74: a new start the LaunchAgent's poll ran keeps the deletion notices
    it removed apart in ``NEW_START_UNSAID_META``, so the next foreground sync says the same split as a
    foreground new start would, and status counts no notice as a page removed."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    files = sorted(p for p in local_source_dir.rglob("*") if p.is_file() and not p.name.startswith("."))
    files[0].unlink()
    for _ in range(2):
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    (notice,) = [
        p.relative_to(repo).as_posix()
        for p in initialised.layout.mirror.rglob("*.md")
        if "\nstatus: deleted\n" in p.read_text(encoding="utf-8")
    ]
    db = _manifest_gone(initialised, heartbeat=False)
    monkeypatch.setenv("XPC_SERVICE_NAME", f"{initialised.launchd_label_prefix}.poll")
    assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_OK
    monkeypatch.delenv("XPC_SERVICE_NAME")
    with Manifest(db) as m:
        saved = json.loads(m.get_meta(cycle_mod.NEW_START_UNSAID_META) or "{}")
    assert saved["orphans"] == [] and saved["notices"] == [notice], saved
    capsys.readouterr()
    _rc, lines = _status(cfg, capsys)
    assert "new start: the background sync started a new manifest; the next sync says so" in lines, lines
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr()
    (note,) = [ln for ln in said.out.splitlines() if ln.startswith("note: a new manifest was started over ")]
    assert ", 1 deletion notice removed (its file was already reported gone)" in note, note
    assert " removed (its file is gone" not in note, note
    (warned,) = [ln for ln in said.err.splitlines() if " WARNING " in ln]
    assert (
        f"removed deletion notice {notice} (its file was already reported gone; by the background" in warned
    )


def test_a_new_start_that_fails_before_publishing_counts_the_pages_it_removed(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 27 P45: a new start whose run failed before publishing (a fault in build_arms) logged a
    "not written back" WARNING for every page its reset removed, while the note read "every file is converted
    again": the WARNING fell back to a fresh look, and the note read the one list, still unset. The WARNINGs
    set that list, so the note's removed count is the number of WARNINGs and of pages gone."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    pages = sorted(
        p.relative_to(repo).as_posix()
        for p in initialised.layout.mirror.rglob("*.md")
        if p.name != "CLAUDE.md"
    )
    _manifest_gone(initialised, heartbeat=False)

    def broken(*_a: object, **_k: object) -> object:
        raise RuntimeError("a fault in the arms")

    monkeypatch.setattr(cycle_mod, "build_arms", broken)
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr()
    gone = [rel for rel in pages if not (repo / rel).exists()]
    warned = [ln for ln in out.err.splitlines() if "removed orphan mirror page" in ln]
    assert gone and len(warned) == len(gone), (gone, out.err)
    (note,) = [ln for ln in out.out.splitlines() if ln.startswith("note: a new manifest was started over ")]
    removed = f"{len(pages) - len(gone)} written back, {len(gone)} removed (their file is gone or was not "
    assert removed in note, note


def test_a_manifest_restored_from_an_older_copy_continues_the_run_numbers_the_repo_records(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 27 P137: the lost manifest's first fix restores manifest.sqlite from a copy. A copy taken
    after run 1, put back after runs 2 and 3 had committed, numbered the next runs 2 and 3 again: their
    commits repeated the old Agentsync-Run trailers and append_changelog found the old headings of the same
    day and wrote no line. The restored manifest continues after the highest run the repo records, and the
    dry run previews the same number. The hint reads the newest commit with a trailer, so a curated commit at
    HEAD over a run with no CHANGELOG section hides nothing."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    db = expand(initialised.state_paths.db)
    copy = db.with_name("manifest.copy.sqlite")
    with sqlite3.connect(db) as src, sqlite3.connect(copy) as dst:
        src.backup(dst)
    for n in (2, 3):
        (local_source_dir / f"contoso-run-{n}.txt").write_text(f"Contoso run {n}\n", encoding="utf-8")
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    index = initialised.layout.changelog_md
    aside = index.with_name("CHANGELOG.aside.md")
    index.rename(aside)  # with no index line, the hint reads the newest trailer past a commit that has none
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "curated"], check=True)
    assert cycle_mod._recorded_run_hint(initialised) == 3
    aside.rename(index)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    copy.rename(db)
    (local_source_dir / "contoso-restored.txt").write_text("Contoso after the restore\n", encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["sync", "--mode", "dry_run", "--config", cfg]) == cli.EXIT_OK
    assert "run 4 · " in capsys.readouterr().out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert "run 4 · mode " in capsys.readouterr().out

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
        ).stdout

    trailers = git("log", "--format=%(trailers:key=Agentsync-Run,valueonly)").split()
    assert trailers[0] == "4" and len(trailers) == len(set(trailers)), trailers
    today = datetime.now(UTC).date().isoformat()
    index = initialised.layout.changelog_md.read_text(encoding="utf-8")
    assert f"- {today} · run 4 · " in index, index
    month = initialised.layout.changelog_dir / f"{today[:7]}.md"
    assert f"\n## {today} · run 4 · " in month.read_text(encoding="utf-8")


def _no_change_runs(initialised: Config, cfg: str) -> int:
    """Two syncs that change nothing (no commit, no CHANGELOG heading) after a committing one; the run
    STATE.md then names, above every run the repo's commits and CHANGELOG record."""
    for _ in range(2):
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    state = initialised.layout.state_md.read_text(encoding="utf-8")
    (last,) = [int(n) for n in re.findall(r"^run: (\d+) · mode: poll · exit: 0 · commit: none", state, re.M)]
    trailers = subprocess.run(
        ["git", "-C", str(initialised.docs_repo), "log", "--format=%(trailers:key=Agentsync-Run,valueonly)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert max(int(t) for t in trailers) == last - 2, (trailers, last)
    return last


def _numbered(initialised: Config, cfg: str, capsys: pytest.CaptureFixture[str], run: int) -> None:
    """The dry run previews ``run``, the sync takes it, and its trailer and CHANGELOG line say it once."""
    capsys.readouterr()
    assert cli.main(["sync", "--mode", "dry_run", "--config", cfg]) == cli.EXIT_OK
    assert f"run {run} · " in capsys.readouterr().out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert f"run {run} · mode " in capsys.readouterr().out
    trailers = subprocess.run(
        ["git", "-C", str(initialised.docs_repo), "log", "--format=%(trailers:key=Agentsync-Run,valueonly)"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert trailers[0] == str(run) and len(trailers) == len(set(trailers)), trailers
    today = datetime.now(UTC).date().isoformat()
    assert f"- {today} · run {run} · " in initialised.layout.changelog_md.read_text(encoding="utf-8")


def test_a_new_start_after_runs_that_changed_nothing_continues_after_the_run_state_md_records(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 28 I22: runs that change nothing commit nothing and write no CHANGELOG heading, and only
    STATE.md's ``run:`` line records them; a new start (manifest gone, heartbeat.json aside) numbered its run
    after the last committing run, repeating their numbers. It continues after STATE.md's run."""
    cfg = _synced(initialised)
    last = _no_change_runs(initialised, cfg)
    _manifest_gone(initialised, heartbeat=False)
    (local_source_dir / "contoso-new-start.txt").write_text("Contoso after the new start\n", encoding="utf-8")
    _numbered(initialised, cfg, capsys, last + 1)


def test_a_manifest_restored_from_before_runs_that_changed_nothing_continues_after_them(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 28 I22: a copy taken after the committing run, put back after two runs that changed nothing,
    continues after STATE.md's run, as P137's restore does after the trailers."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    copy = db.with_name("manifest.copy.sqlite")
    with sqlite3.connect(db) as src, sqlite3.connect(copy) as dst:
        src.backup(dst)
    last = _no_change_runs(initialised, cfg)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    copy.rename(db)
    (local_source_dir / "contoso-restored.txt").write_text("Contoso after the restore\n", encoding="utf-8")
    _numbered(initialised, cfg, capsys, last + 1)


def test_a_new_start_the_background_job_ran_is_said_by_the_next_foreground_sync_once(
    initialised: Config,
    local_source_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B13 round 26 E74: when the LaunchAgent's poll was the first run after the person's new start, the
    new-start note and the "not written back" WARNINGs went to the poll log alone. The job keeps them in the
    manifest; status counts them and leaves them; the next foreground sync says them once (a page a later
    poll wrote back is not named) and clears them; a second sync says nothing."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    gone = sorted(p for p in local_source_dir.rglob("*") if p.is_file() and not p.name.startswith("."))[0]
    gone.unlink()
    db = _manifest_gone(initialised, heartbeat=False)
    monkeypatch.setenv("XPC_SERVICE_NAME", f"{initialised.launchd_label_prefix}.poll")
    capsys.readouterr()
    assert cli.main(["sync", "--mode", "poll", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    monkeypatch.delenv("XPC_SERVICE_NAME")
    with Manifest(db) as m:
        saved = json.loads(m.get_meta(cycle_mod.NEW_START_UNSAID_META) or "{}")
        (missing,) = saved["orphans"]
        back = next(
            p.relative_to(repo).as_posix()
            for p in initialised.layout.mirror.rglob("*.md")
            if p.name != "CLAUDE.md"
        )
        saved["orphans"] = sorted([missing, back])  # one a later poll wrote back
        m.set_meta(cycle_mod.NEW_START_UNSAID_META, json.dumps(saved))
    assert not (repo / missing).exists()
    _rc, out = _status(cfg, capsys)
    assert (
        "new start: the background sync started a new manifest and removed 1 page it did not write back; "
        "the next sync names them" in out
    ), out
    with Manifest(db) as m:
        assert m.get_meta(cycle_mod.NEW_START_UNSAID_META), "status leaves the key"
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr()
    over = plural(saved["pages"], "existing mirror page")
    # one bracket, the job in the sentence (P47)
    back = saved["pages"] - 1
    want = (
        f"note: a new manifest was started over {over} by the background sync; {back} written back, 1 removed"
    )
    assert f"{want} (its file is gone or was not converted)" in said.out.splitlines(), said.out
    warned = [ln for ln in said.err.splitlines() if "removed orphan mirror page" in ln]
    assert len(warned) == 1 and missing in warned[0] and "by the background sync" in warned[0], said.err
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    again = capsys.readouterr()
    assert "a new manifest was started" not in again.out and "removed orphan" not in again.err, again
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("new start: ")], out


def test_curate_over_a_lost_manifest_says_syncs_line_and_never_to_sync_again(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 25 D77: with the manifest lost after earlier syncs, curate exited 0 with "0 findings" and
    "NEXT: 2 sources not fully listed or converted yet ...: run sync again", whose sync stops on the lost
    manifest. Curate gives sync's line with the person's fix, one NEXT, exit 1, and starts no manifest."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    capsys.readouterr()
    assert cli.main(["curate", "--config", cfg]) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert out.err.splitlines() == [
        f"error: state: {db} {LOST_MANIFEST} (fix: {doctor.LOST_MANIFEST_FIX})"
    ], out
    assert [ln for ln in out.out.splitlines() if ln.startswith("NEXT")] == [
        f"NEXT: {cli.STATE_MISPLACED_COMMAND_STEP}"
    ], out.out
    assert "sync` again" not in out.out and not db.exists(), out.out


def test_an_incomplete_listing_beside_a_lost_manifest_says_the_state_file_is_missing(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 24 B36 (ruling 7): beside a manifest lost from a Mac that has synced, the incomplete-listing
    warn said "the state file cannot be read, so no sync lists it again until it can", a damaged manifest's
    note: the file is missing, and what lists it again is the person's restore or new start. Its own note,
    with no parentheses inside the warn's one bracket; a damaged manifest keeps "cannot be read"."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    beats = expand(initialised.state_paths.heartbeat)
    data = json.loads(beats.read_text(encoding="utf-8"))
    sid = _local_id(initialised)
    data[sid]["consecutive_incomplete"] = 5
    beats.write_text(json.dumps(data), encoding="utf-8")
    for side in ("", "-wal", "-shm"):
        db.with_name(db.name + side).unlink(missing_ok=True)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED, out
    (warn,) = [ln for ln in out if ln.startswith(f"[warn] heartbeat.{sid} ")]
    assert warn.endswith(f"({doctor.LISTING_STATE_LOST_NOTE})"), warn
    assert "the state file is missing" in warn and "cannot be read" not in warn, warn
    assert "(" not in doctor.LISTING_STATE_LOST_NOTE and ")" not in doctor.LISTING_STATE_LOST_NOTE
    assert "cannot be read" in doctor.LISTING_STATE_UNREADABLE_NOTE


def test_a_manifest_lost_from_a_mac_that_has_synced_is_the_persons_and_no_sync_starts_over(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 23 A29: with manifest.sqlite gone and heartbeat.json recording passes, status said "no
    manifest yet" and "no sync has run" and exited 0, and the sync it pointed to quietly started over: every
    page removed as an orphan and converted again, the empty-folder alarm and the deletion hold forgotten.
    Status FAILs state_dir.manifest, the person's (restore it, or move heartbeat.json aside to confirm a new
    start); no command starts a new manifest over that history; once heartbeat.json is aside the next sync
    does. A Mac with no heartbeat (a new one, or a docs repo restored onto it) still reads "no manifest yet".
    """
    from agentsync import manifest as manifest_mod  # noqa: PLC0415

    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    hb = expand(initialised.state_paths.heartbeat)
    for side in ("", "-wal", "-shm"):
        db.with_name(db.name + side).unlink(missing_ok=True)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert rc == cli.EXIT_FAILED, out
    (fail,) = [ln for ln in out if ln.startswith("[FAIL] ")]
    assert fail.startswith("[FAIL] state_dir.manifest ") and f"{db} {manifest_mod.LOST_MANIFEST}" in fail, (
        fail
    )
    assert fail.endswith(f"(fix: {doctor.LOST_MANIFEST_FIX})") and doctor.is_persons_fix(
        doctor.LOST_MANIFEST_FIX
    )
    text = "\n".join(out)
    assert "no sync has run" not in text and "no manifest yet" not in text, text
    assert "manifest: missing (earlier syncs recorded; the person decides: see state_dir.manifest)" in out
    (step,) = [ln for ln in out if ln.startswith("NEXT: ")]
    assert "not a step for the agent" in step, step
    report = initialised.config_path.parent / "report.md"
    assert cli.main(["setup-report", "--out", str(report), "--config", cfg]) == cli.EXIT_OK
    written = report.read_text(encoding="utf-8")
    assert "no sync has run" not in written and "- manifest: missing (earlier syncs recorded" in written
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    said = capsys.readouterr()
    (line,) = [ln for ln in said.err.splitlines() if ln.strip()]  # no "repair: removing orphan" WARNINGs
    assert line == f"error: state: {db} {manifest_mod.LOST_MANIFEST} (fix: {doctor.LOST_MANIFEST_FIX})", line
    assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")] == [
        f"NEXT: {cli.STATE_MISPLACED_STEP}"
    ]
    assert not db.exists()
    # B13 round 24 B27, B62, B82, B100 (ruling 7): its stop is the manifest's, of its own kind, not
    # file=state-folder read as a refusal; recorded once the setup folder is there
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    capsys.readouterr()
    (stop,) = stops.read_text(encoding="utf-8").splitlines()
    assert re.fullmatch(r"\S+ sync-stop file=manifest rc=1 owner=person kind=lost", stop), stop
    since = datetime(2000, 1, 1, tzinfo=UTC)
    (read,) = setup_report._read_sync_stops(stops.parent / "install.log", since, None)
    assert (read.file, read.owner, read.kind) == ("manifest", "person", "lost")
    assert read.what == "agentsync's state file"
    hb.rename(hb.with_name("heartbeat.json.kept"))  # the person's confirmation of a new start
    rc, out = _status(cfg, capsys)
    pages = sorted(p for p in initialised.layout.mirror.rglob("*.md") if p.name != "CLAUDE.md")
    assert pages
    # B13 round 25 D26: not "no sync has run" over the pages earlier syncs wrote; the same count as the
    # sync's note below, and doctor's ok line says the next sync starts one over them
    over = plural(len(pages), "existing mirror page")
    assert (
        f"manifest: none yet (the next sync starts a new one over {over}; every file is converted again)"
        in out
    )
    assert "manifest: none yet (no sync has run)" not in out and not any(
        "state_dir.manifest" in ln for ln in out
    )
    assert any(ln.endswith(f"no manifest yet (the next sync starts one, 0600, over {over})") for ln in out), (
        out
    )
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK and db.exists()
    # B13 round 24 B37: the rebuild said one WARNING per page it removed as an orphan and wrote back, and no
    # plain line; it says one note of its own, before the summary line, and no WARNING
    rebuilt = capsys.readouterr()
    assert " WARNING agentsync." not in rebuilt.err, rebuilt.err
    noted = [ln for ln in rebuilt.out.splitlines() if ln.startswith("note: a new manifest")]
    assert noted == [
        f"note: a new manifest was started over {plural(len(pages), 'existing mirror page')}; every file is "
        "converted again"
    ], rebuilt.out
    lines = rebuilt.out.splitlines()
    assert lines[lines.index(noted[0]) + 1].startswith("run "), rebuilt.out
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert "note: a new manifest" not in capsys.readouterr().out


def test_cli_imports_graph_auth_once_as_a_module_never_lazily() -> None:
    """B13 round 24 B67 (A91's class, which doctor fixed): cli imports agentsync.graph.auth, and so msal, at
    its top, yet kept two function-level imports of it whose stated reasons ("msal only when used", "imports
    pymsalruntime only when Graph is configured") were false. One module import serves both, so a test's patch
    of ``graph_auth.MsalAuth`` still takes effect; no name of it is bound at import time but TokenProvider."""
    import ast  # noqa: PLC0415

    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    lazy = [
        node.lineno
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(fn)
        if isinstance(node, ast.ImportFrom)
        and (
            node.module == "agentsync.graph.auth"
            or (node.module == "agentsync.graph" and node.names[0].name == "auth")
        )
    ]
    assert lazy == [], lazy
    assert cli.graph_auth is graph_auth


# ---- B13 round 27 ruling 17: the new start's queued purges, a lost manifest beside an unread heartbeat ----


def _new_start(config: Config, tmp: Path) -> None:
    """The person's new start: the manifest, its sides and heartbeat.json moved aside, keeping a copy."""
    sp = config.state_paths
    db = expand(sp.db)
    aside = tmp / "aside"
    aside.mkdir(exist_ok=True)
    for side in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"), expand(sp.heartbeat)):
        if os.path.lexists(side):
            side.rename(aside / side.name)


def _queue_upstream(config: Config, rel: str | None, stable_id: str | None = None) -> governance.QueuedPurge:
    """Queue an upstream deletion as a cycle does, a few minutes ago (before a new start the test makes)."""
    import datetime as dt  # noqa: PLC0415

    sid = stable_id or _stable_id(config, rel or "")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    ago = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
    reason = governance.PurgeReason.UPSTREAM_DELETED
    assert governance.enqueue_purge(config.state_paths.root, selector, reason, now=ago)
    (q,) = [q for q in governance.pending_purges(config.state_paths.root) if q.selector == selector]
    return q


@pytest.mark.parametrize("between", ["nothing", "add-source", "init", "sync --mode dry_run"])
def test_after_the_new_start_a_queued_purge_waits_for_the_next_sync_to_judge_it(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path, between: str
) -> None:
    """B13 round 27 P40 (ruling 17): after the person's new start (heartbeat.json aside), an upstream
    deletion queued for a file still listed read runnable, status invited `purge --queue`, and the run erased
    the page and its history. It is "not judged yet" until the next sync builds a manifest: no wait, no
    invitation, the run leaves it and the repo as they are; then it stays queued, its file listed. B13 round
    28 I61 (ruling 20): an empty manifest that add-source, init or a dry-run sync made in between is the new
    start's too, never one that holds no such file."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    page = "mirror/source/projects/sample.txt.md"
    _queue_upstream(initialised, "projects/sample.txt")
    ((_q, why),) = governance.partition_purges(initialised.state_paths)[1]
    assert why.startswith("stays queued: the manifest lists the file as live"), why
    _new_start(initialised, tmp_path)
    if between != "nothing":
        argv = {
            "add-source": ["add-source", str(initialised.sources[0].path)],
            "init": ["init"],
            "sync --mode dry_run": ["sync", "--mode", "dry_run"],
        }[between]
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()
        assert expand(initialised.state_paths.db).is_file()
    runnable, kept = governance.partition_purges(initialised.state_paths)
    assert not runnable and [w for _q, w in kept] == [governance.NEW_START_NOTE], kept
    step = loop.next_step(initialised)
    assert not [w for w in step.waits if "purge" in w], step.waits
    assert governance.new_start_purges(1) in step.notes, step.notes
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if "purge --queue --dry-run" in ln], out
    qfile = governance._queue_file(expand(initialised.state_paths.root))
    before = (
        qfile.read_bytes(),
        git(repo, "rev-parse", "HEAD^{tree}"),
        git(repo, "log", "--all", "--", page),
    )
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    assert "1 still queued until the next sync builds the manifest" in capsys.readouterr().out
    assert (
        qfile.read_bytes(),
        git(repo, "rev-parse", "HEAD^{tree}"),
        git(repo, "log", "--all", "--", page),
    ) == before
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    ((_q, why),) = governance.partition_purges(initialised.state_paths)[1]
    assert why.startswith("stays queued: the manifest lists the file as live"), why


def test_a_link_to_nothing_at_the_manifest_after_the_new_start_claims_no_fail(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 27 P46: over a link to nothing in a folder the next sync creates the file through, with
    heartbeat.json aside, the queued-purge words named a state_dir.manifest FAIL status never printed and said
    `purge --queue` refuses, which ran. It is the new start's: the next sync judges it."""
    cfg = _synced(initialised)
    _queue_upstream(initialised, "projects/sample.txt")
    _new_start(initialised, tmp_path)
    db = expand(initialised.state_paths.db)
    db.symlink_to(db.with_name("gone.sqlite"))
    _runnable, kept = governance.partition_purges(initialised.state_paths)
    assert [w for _q, w in kept] == [governance.NEW_START_NOTE], kept
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if "state_dir.manifest [FAIL]" in ln], out


def test_a_purge_queued_under_a_replaced_manifest_that_names_nothing_is_kept_never_verified(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 27 P112 (ruling 17): a purge queued before the new start, for an id the new manifest holds
    nothing of (a re-keyed item whose alias only the lost manifest had), targeted 0 items, read VERIFIED and
    was dequeued while the page's history stayed; status and the loop invited it. It is kept until its id is
    found (B13 round 28 I93): no invitation, never VERIFIED, and its note names the by-hand erase, by the
    page's id first and by its path only as the last resort."""
    cfg = _synced(initialised)
    q = _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    _new_start(initialised, tmp_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    # not looked up yet: invited, the dry run first (B13 round 29 C102, C124)
    step = loop.next_step(initialised)
    assert [w for w in step.waits if "purge --queue --dry-run" in w], step.waits
    for argv in (["purge", "--queue", "--dry-run"], ["purge", "--queue"]):
        capsys.readouterr()
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_OK, argv
        said = capsys.readouterr().out
        assert "VERIFIED" not in said and governance.pending_purges(initialised.state_paths.root) == [q], said
    (q,) = governance.pending_purges(initialised.state_paths.root)
    runnable, kept = governance.partition_purges(initialised.state_paths)
    assert not runnable and [w for _q, w in kept] == [governance.unresolved_note(q)], kept
    assert "purge docs=<page path>" in kept[0][1] and "mirror/source/" in kept[0][1]
    assert (
        "`~/.local/bin/agentsync purge id=<the page's id> --source <its source> --reason upstream-deleted`"
        in kept[0][1]
    )
    step = loop.next_step(initialised)
    assert not [w for w in step.waits if "purge" in w] and governance.unresolved_purges(1) in step.notes
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if "purge --queue --dry-run" in ln], out


def _queue_escalation(config: Config, rel: str) -> governance.QueuedPurge:
    """Queue a label escalation as a cycle does, a few minutes ago (before a new start the test makes)."""
    sel = governance.PurgeSelector(stable_id=_stable_id(config, rel), source_id="source")
    ago = datetime.now(UTC) - timedelta(minutes=5)
    reason = governance.PurgeReason.LABEL_ESCALATION
    assert governance.enqueue_purge(config.state_paths.root, sel, reason, now=ago)
    (q,) = [q for q in governance.pending_purges(config.state_paths.root) if q.selector == sel]
    return q


@pytest.mark.parametrize("marked", [False, True], ids=["", "found nothing before"])
@pytest.mark.parametrize("reason", ["upstream-deleted", "label-escalation"])
@pytest.mark.parametrize("first", ["the folder away", "a run killed after it began"])
def test_after_the_new_start_a_purge_waits_for_a_sync_that_lists_its_source(
    initialised: Config,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    first: str,
    reason: str,
    marked: bool,
) -> None:
    """B13 round 29 C201 (ruling 25): after the new start, a first sync that skipped the source (its folder
    away) or a run that died after it began left a manifest with a run but nothing for the source, and the
    queued purge read "kept until its id is found": `purge --queue` probed history and erased the file's
    current page. Until a sync lists the source in full it is not judged yet: never probed, run or invited;
    then the file listed keeps it queued."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    q = (_queue_upstream if reason == "upstream-deleted" else _queue_escalation)(
        initialised, "projects/sample.txt"
    )
    if marked:  # an earlier generation's run found nothing for it: still never probed here (C201's review)
        q = dataclasses.replace(q, found_nothing=True)
        governance._write_queue(expand(initialised.state_paths.root), [q])
    _new_start(initialised, tmp_path)
    folder = initialised.sources[0].path
    if first == "the folder away":
        folder.rename(tmp_path / "away")
        cli.main(["sync", "--config", cfg])
        (tmp_path / "away").rename(folder)
    else:
        with Manifest(initialised.state_paths.db) as m:
            m.begin_run(CycleMode.POLL, host="contoso-mac", pid=1)
    runnable, kept = governance.partition_purges(initialised.state_paths, config=initialised)
    assert not runnable and [w for _q, w in kept] == [governance.unlisted_note(q, initialised)], kept
    assert kept[0][1].startswith(governance.UNLISTED_HEAD) and "stays queued until one does" in kept[0][1]
    step = loop.next_step(initialised)
    assert not [w for w in step.waits if "purge" in w] and governance.unlisted_purges(1) in step.notes
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if "purge --queue --dry-run" in ln], out
    qfile = governance._queue_file(expand(initialised.state_paths.root))
    before = (
        qfile.read_bytes(),
        git(repo, "rev-parse", "HEAD^{tree}"),
        git(repo, "log", "--all", "--", _PAGE),
    )
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert "VERIFIED" not in said
    # B13 round 30 C346: no sync has listed its file, so the closing line never says it is listed
    assert (
        said.splitlines()[-1] == "0 queued purges run; 1 still queued until a sync lists its source in full"
    )
    assert "while its file is listed" not in said, said
    after = (
        qfile.read_bytes(),
        git(repo, "rev-parse", "HEAD^{tree}"),
        git(repo, "log", "--all", "--", _PAGE),
    )
    assert after == before
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    ((_q, why),) = governance.partition_purges(initialised.state_paths)[1]
    assert why.startswith("stays queued: "), why


def test_a_purge_for_a_source_no_sync_lists_names_its_by_hand_erase(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """C201's other case: a source no longer in sources.toml is never listed again, so its entry says so and
    names the by-hand purge with its own reason, never a sync that will judge it."""
    cfg = _synced(initialised)
    sel = governance.PurgeSelector(stable_id="contoso-volume:gone-0042", source_id="contoso-gone")
    ago = datetime.now(UTC) - timedelta(minutes=5)
    reason = governance.PurgeReason.LABEL_ESCALATION
    assert governance.enqueue_purge(initialised.state_paths.root, sel, reason, now=ago)
    _new_start(initialised, tmp_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    ((_q, why),) = governance.partition_purges(initialised.state_paths, config=initialised)[1]
    assert why.startswith(governance.UNLISTED_HEAD) and "it is not in sources.toml" in why, why
    want = "`~/.local/bin/agentsync purge id=contoso-volume:gone-0042 --source contoso-gone --reason "
    assert want + "label-escalation`" in why, why
    assert why in loop.next_step(initialised).notes
    # B13 round 30 C346: its closing line waits on no sync and says nothing of a listed file
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert (
        said.splitlines()[-1]
        == "0 queued purges run; 1 still queued: no sync lists its source (see its note)"
    )
    assert "while its file is listed" not in said and "until a sync lists" not in said, said
    # beside an upstream deletion of a listed file, only that one is counted as listed
    _queue_upstream(initialised, "projects/sample.txt")
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out.splitlines()[-1]
    assert said == "0 queued purges run; 2 still queued (1 of them while its file is listed)", said


def test_a_purge_from_before_the_new_start_is_invited_until_a_run_looks_it_up(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 29 C102, C124 (ruling 25): after the new start and a sync that listed its source, a queued
    purge the manifest names nothing for read "kept until its id is found" with an [ok] line and no WAITING
    ON YOU, though `purge --queue` would look it up and run it. Not looked up yet, it is invited: a wait and a
    governance.purge_queue warn, the dry run first; a hold suspends it; once a run has looked it up and found
    nothing it is a note again, never invited."""
    cfg = _synced(initialised)
    q = _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    _new_start(initialised, tmp_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    split = governance.partition_queue(initialised.state_paths, config=initialised)
    assert split.runnable == [q] and split.not_looked_up == [q] and not split.kept
    step = loop.next_step(initialised)
    (wait,) = [w for w in step.waits if "purge --queue" in w]
    # B13 round 30 C318: each actor named, in the wait and in status's warn, which names no dry run before it
    clause = (
        "; for the 1 from before the new start, the dry run looks its id up in the docs history, and "
        "`~/.local/bin/agentsync purge --queue` leaves it queued if that id is found nowhere"
    )
    assert f"--dry-run` (writes nothing{clause}) before you run " in wait, wait
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (warn,) = [ln for ln in out if ln.startswith("[warn] governance.purge_queue ")]
    assert "1 purge request queued (1 upstream-deleted: " in warn and clause in warn, warn
    assert "the dry run looks its id up" in warn and "purge --queue --dry-run" in warn, warn
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    assert cli.main(hold) == cli.EXIT_OK
    step = loop.next_step(initialised)
    assert not [w for w in step.waits if "purge --queue" in w], step.waits
    assert cli.main(["hold", "all", "--release", "--owner", "Contoso Legal", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    assert "VERIFIED" not in capsys.readouterr().out
    step = loop.next_step(initialised)
    assert not [w for w in step.waits if "purge" in w] and governance.unresolved_purges(1) in step.notes


def test_the_purges_from_before_the_new_start_are_named_in_the_plural(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 30 C318 (ruling 43): two entries from before the new start, not looked up yet: the clause
    names the dry run and `purge --queue` in the plural, never "it" or "the run"."""
    cfg = _synced(initialised)
    for n in (1, 2):
        _queue_upstream(initialised, None, stable_id=f"contoso-volume:retired-004{n}")
    _new_start(initialised, tmp_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    clause = (
        "; for the 2 from before the new start, the dry run looks their ids up in the docs history, and "
        "`~/.local/bin/agentsync purge --queue` leaves queued any whose id is found nowhere"
    )
    (wait,) = [w for w in loop.next_step(initialised).waits if "purge --queue" in w]
    assert wait.startswith("2 queued purges: preview with ") and f"(writes nothing{clause}) " in wait, wait
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (warn,) = [ln for ln in out if ln.startswith("[warn] governance.purge_queue ")]
    assert clause in warn and " it looks " not in warn and "the run keeps" not in warn, warn


def _purge_section(config: Config) -> str:
    """The setup report's Purge queue section, built as ``agentsync setup-report`` builds it."""
    text, _red = setup_report.build_report(config.config_path, hooks=cli._report_hooks())
    return text.split("### Purge queue", 1)[1].split("\n### ", 1)[0]


def test_the_reports_purge_queue_takes_the_queues_split_after_a_new_start(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 28 I2, I13: after the new start, the report's Purge queue section blamed "a purge that
    already ran, or an erasure" and said a run "takes them off the queue", while status keeps it queued.
    B13 round 29 ruling 25 (C123, C159, C113, C180, C188, C214): it then headed every such entry "not
    resolvable after a new start", even one `purge --queue` would look up and run, counted it again as "no
    alias table", and said the new start of none. It takes governance's one split by name: not looked up yet
    while no run has probed it, found nothing once one has, each counted once; the erasure request queued
    before the new start keeps its no-trace line, which names the new start and (ruling 26) what a run does in
    lane B's words; "no alias table" never prints over a manifest that has one."""
    cfg = _synced(initialised)
    _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    erasure = governance.PurgeSelector(stable_id="contoso-volume:retired-0043", source_id="source")
    import datetime as dt  # noqa: PLC0415

    ago = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
    assert governance.enqueue_purge(
        initialised.state_paths.root, erasure, governance.PurgeReason.ERASURE_REQUEST, now=ago
    )
    _new_start(initialised, tmp_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    part = _purge_section(initialised)
    assert (
        "- no row, no real queue run has searched the docs history yet: 1 queued purge from before the new "
        "start; " in part
    ), part
    assert "`~/.local/bin/agentsync purge --queue` leaves it queued if that id is found nowhere" in part, part
    assert "- no trace: 1 queued id has no row and is no alias." in part, part
    assert "a purge that already ran, an erasure, or a new start (an entry queued before" in part, part
    assert setup_report._NO_TRACE_RUN_UNPROBED in part, (
        part
    )  # an erasure request: run, never forgotten (C336)
    for never in ("not resolvable", "no alias table", "- found nothing", "takes them off the queue"):
        assert never not in part, (never, part)
    # a queue run looks it up and finds nothing: said so, never invited, still counted once
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    part = _purge_section(initialised)
    assert f"- no row, found nothing in the docs history: {governance.unresolved_purges(1)}" in part, part
    assert "- no row, no real queue run has searched" not in part and "not resolvable" not in part, part


@pytest.mark.parametrize("between", ["init", "add-source", "dry-run"])
def test_the_reports_purge_queue_over_a_manifest_no_sync_has_run_over_says_nothing_yet(
    initialised: Config, tmp_path: Path, between: str
) -> None:
    """B13 round 29 C158: after the new start, a manifest that init, add-source or a dry run built (lane B's
    round 28 I61) has no run, so its "no row" says nothing of a queued id; the Purge queue section said "no
    row" and "no trace" while status said the queue waits for the next sync. It says no id was looked up and
    why, gives the queue's own words, and a real sync brings back the table's words."""
    cfg = _synced(initialised)
    _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    _new_start(initialised, tmp_path)
    if between == "init":
        cli.main(["init", "--config", cfg])
    elif between == "add-source":
        extra = tmp_path / "extra"
        extra.mkdir()
        cli.main(["add-source", str(extra), "--config", cfg])
    else:
        cli.main(["sync", "--mode", "dry_run", "--config", cfg])
    if not expand(initialised.state_paths.db).exists():
        pytest.skip(f"{between} built no manifest on this build")
    part = _purge_section(initialised)
    assert "No queued id was looked up: no sync has built this manifest yet (a new start)" in part, part
    assert f"- {governance.new_start_purges(1)}" in part, part
    for never in ("the manifest holds now", "no trace", "takes those off the queue", "- no row:"):
        assert never not in part, (never, part)
    assert "no sync has built this manifest yet (the line above the table says why): 1" in part, part
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert "the manifest holds now" in _purge_section(initialised)


def test_the_reports_purge_queue_over_no_manifest_gives_the_queues_own_judgment(
    initialised: Config, tmp_path: Path
) -> None:
    """B13 round 28 I46: over the new start (no manifest), the report's Purge queue section said its columns
    were "what the manifest holds now" and counted every purge "not looked up" with no note why. It says no
    id was looked up and why, gives governance's own judgment (the new start's wait), and counts the not
    looked up ones by cause; over a lost manifest, the unjudged words and never the new start's."""
    _synced(initialised)
    _queue_upstream(initialised, "projects/sample.txt")
    db = expand(initialised.state_paths.db)
    kept = tmp_path / "kept.sqlite"
    db.rename(kept)
    for side in db.parent.glob(db.name + "-*"):
        side.unlink()
    part = _purge_section(initialised)  # heartbeat.json kept: a lost manifest
    assert "the manifest holds now" not in part, part
    assert governance.new_start_purges(1) not in part, part
    assert "- not looked up: 1 queued purge was not looked up (no manifest could be read" in part, part
    _runnable, held = governance.partition_purges(initialised.state_paths)
    assert all(f"- {line}" in part for line in governance.kept_lines(held)), part
    _new_start(initialised, tmp_path)
    part = _purge_section(initialised)
    assert "No queued id was looked up: there is no manifest to look them up in." in part, part
    assert f"- {governance.new_start_purges(1)}" in part and "the manifest holds now" not in part, part
    assert "- not looked up: 1 queued purge was not looked up (no manifest could be read" in part, part


# ---- B13 round 28 I93, I109: a queued purge whose id still reaches the page's history runs it ----

_PAGE = "mirror/source/projects/sample.txt.md"


def _queue_stored(config: Config, stable_id: str, aliases: Sequence[str], *, ago: bool) -> None:
    """Write an upstream deletion to the queue file as this build stores it, its retired ids in "aliases"
    beside the selector (an older build reads the entry and drops the field)."""
    stamp = datetime.now(UTC) - (timedelta(minutes=5) if ago else timedelta(0))
    qfile = governance._queue_file(expand(config.state_paths.root))
    qfile.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "selector": {"source_id": "source", "stable_id": stable_id},
        "reason": "upstream-deleted",
        "enqueued_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "aliases": list(aliases),
    }
    qfile.write_text(json.dumps({"queue": [entry]}), encoding="utf-8")


def _gone_from_history(repo: Path, *blobs: str) -> bool:
    """No commit on any ref touches the page, and no blob it had is still an object in the repo."""
    reachable = git(repo, "rev-list", "--all", "--objects")
    return not git(repo, "log", "--all", "--format=%H", "--", _PAGE).strip() and not any(
        b in reachable or _has_object(repo, b) for b in blobs
    )


def _has_object(repo: Path, sha: str) -> bool:
    run = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", sha], check=False, capture_output=True)
    return run.returncode == 0


def _delete_then_new_start(config: Config, tmp: Path) -> None:
    (config.sources[0].path / "projects" / "sample.txt").unlink()
    _new_start(config, tmp)


@pytest.mark.parametrize("rekeyed", [False, True], ids=["gone file", "re-keyed, aliases stored"])
def test_a_purge_queued_before_the_new_start_runs_once_its_id_reaches_the_page_history(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path, rekeyed: bool
) -> None:
    """B13 round 28 I93: an upstream deletion queued before the new start read "not resolvable" and stayed
    queued for good, though its id (the page's front matter) or a stored alias (a re-key: the front matter
    keeps the first id) still reaches the page's history. `purge --queue` finds it, runs it VERIFIED,
    dequeues it, and no blob of that page is left in history."""
    cfg = _synced(initialised)
    repo = expand(initialised.docs_repo)
    blob = git(repo, "rev-parse", f"HEAD:{_PAGE}").strip()
    sid = _stable_id(initialised, "projects/sample.txt")
    if rekeyed:
        _queue_stored(initialised, "contoso-volume:rekeyed-0042", [sid], ago=True)
    else:
        _queue_upstream(initialised, "projects/sample.txt")
    _delete_then_new_start(initialised, tmp_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert ": VERIFIED · 1 item" in said and "1 queued purge run; 0 still queued" in said, said
    assert governance.pending_purges(initialised.state_paths.root) == []
    assert _gone_from_history(repo, blob)


def test_a_queued_purge_the_manifest_names_walks_its_history_once(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 29 C178: every resolvable queued upstream deletion was run dry first, so its history was
    walked twice. With its row in the manifest the dry probe can change nothing and is skipped; one run."""
    cfg = _synced(initialised)
    q = _queue_upstream(initialised, "projects/sample.txt")
    db = sqlite3.connect(expand(initialised.state_paths.db))
    with db:  # its row no longer listed (a refused row: the run goes ahead), as after the file left
        db.execute("UPDATE items SET state = 'refused' WHERE stable_id = ?", (q.selector.stable_id,))
    db.close()
    real, dry = governance.purge, []

    def counted(*args: Any, **kwargs: Any) -> governance.PurgeReport:
        dry.append(bool(kwargs.get("dry_run")))
        return real(*args, **kwargs)

    monkeypatch.setattr(governance, "purge", counted)
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    assert ": VERIFIED · 1 item" in capsys.readouterr().out
    assert dry == [False], dry


def test_enqueue_purge_stores_the_retired_ids_beside_the_selector(initialised: Config) -> None:
    """B13 round 28 I93: the item's retired ids are stored as "aliases" beside "selector", never inside it (an
    older build runs PurgeSelector(**selector)), and read back with the entry."""
    root = expand(initialised.state_paths.root)
    sel = governance.PurgeSelector(source_id="source", stable_id="contoso-volume:rekeyed-0042")
    reason = governance.PurgeReason.UPSTREAM_DELETED
    assert governance.enqueue_purge(root, sel, reason, aliases=["contoso-volume:first-0042"])
    (entry,) = json.loads(governance._queue_file(root).read_text(encoding="utf-8"))["queue"]
    assert entry["aliases"] == ["contoso-volume:first-0042"] and "aliases" not in entry["selector"], entry
    (q,) = governance.pending_purges(root)
    assert q.aliases == ("contoso-volume:first-0042",) and q.selector == sel


def test_a_purge_of_a_file_back_under_a_new_id_at_its_path_erases_the_old_page_and_keeps_the_live_one(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 28 I93: the file deleted, then back at the same path under a new id after the new start. The
    queued purge by the old id erases the old page's blob and keeps the live page now at that path (a purge
    by the path, the old note's by-hand route, targeted both)."""
    cfg = _synced(initialised)
    repo = expand(initialised.docs_repo)
    old_blob = git(repo, "rev-parse", f"HEAD:{_PAGE}").strip()
    old_id = _stable_id(initialised, "projects/sample.txt")
    _queue_upstream(initialised, "projects/sample.txt")
    folder = initialised.sources[0].path / "projects"
    (folder / "sample.new").write_text("Contoso notes, written again\n", encoding="utf-8")  # another inode
    _delete_then_new_start(initialised, tmp_path)
    (folder / "sample.new").rename(folder / "sample.txt")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert _stable_id(initialised, "projects/sample.txt") != old_id
    capsys.readouterr()
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert ": VERIFIED · 1 item" in said and f"taken: {_PAGE}" in said, said
    assert governance.pending_purges(initialised.state_paths.root) == []
    assert "Contoso notes, written again" in (repo / _PAGE).read_text(encoding="utf-8")
    assert not _has_object(repo, old_blob)


def test_a_queued_purge_whose_id_reaches_nothing_in_history_is_kept_never_verified(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 28 I93, I109: an upstream deletion queued after the manifest's first run (a restored older
    copy) for an id no page and no stored alias reaches ran "VERIFIED · 0 items", dequeued, erasing nothing.
    `purge --queue` keeps it with the note, never VERIFIED, the queue and history unchanged; status and the
    loop then count it as kept until its id is found, never inviting the run."""
    cfg = _synced(initialised)
    repo = expand(initialised.docs_repo)
    q = _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    qfile = governance._queue_file(expand(initialised.state_paths.root))
    before = (json.loads(qfile.read_text(encoding="utf-8")), git(repo, "rev-parse", "HEAD"))
    for argv in (["purge", "--queue", "--dry-run"], ["purge", "--queue"]):
        capsys.readouterr()
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_OK, argv
        said = capsys.readouterr().out
        assert "VERIFIED" not in said and governance.pending_purges(initialised.state_paths.root) == [q], said
        note = governance.unresolved_note(q)  # a preview's note is the run's (C565)
        assert f"note: {note}" in said, said
    assert "1 still queued until its id is found in the docs history (see its note)" in said, said
    (entry,) = json.loads(qfile.read_text(encoding="utf-8"))["queue"]
    assert {k: v for k, v in entry.items() if k != "found_nothing"} == before[0]["queue"][0], entry
    assert git(repo, "rev-parse", "HEAD") == before[1]
    runnable, kept = governance.partition_purges(initialised.state_paths)
    assert not runnable and [w for _q, w in kept] == [governance.unresolved_note(q)], kept
    step = loop.next_step(initialised)
    assert not [w for w in step.waits if "purge" in w] and governance.unresolved_purges(1) in step.notes


def test_a_queued_purge_history_names_nothing_of_leaves_only_by_its_audited_forget(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 29 C173, C189 (ruling 26): an entry whose id history names nothing stayed queued for good,
    and its note's by-hand purge read "VERIFIED · 0 items" and left it. A 0-item purge still drops nothing
    (P112's blind run); `purge --queue --forget id=<queued id> --source <src>`, previewed with --dry-run,
    takes off that one entry with a purge-forgotten audit line and erases nothing."""
    cfg = _synced(initialised)
    repo = expand(initialised.docs_repo)
    root = expand(initialised.state_paths.root)
    q = _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
    head = git(repo, "rev-parse", "HEAD")
    hand = ["purge", "id=contoso-volume:retired-0042", "--source", "source", "--reason", "upstream-deleted"]
    assert cli.main([*hand, "--config", cfg]) == cli.EXIT_OK
    assert governance.pending_purges(root) == [q], "a 0-item purge drops nothing"
    forget = ["purge", "--queue", "--forget", "id=contoso-volume:retired-0042", "--source", "source"]
    capsys.readouterr()
    assert cli.main([*forget, "--dry-run", "--config", cfg]) == cli.EXIT_OK
    assert "would take off the queue purge id=contoso-volume:retired-0042" in capsys.readouterr().out
    assert governance.pending_purges(root) == [q]
    assert cli.main([*forget, "--config", cfg]) == cli.EXIT_OK
    assert "taken off the queue: " in capsys.readouterr().out
    assert governance.pending_purges(root) == [] and governance.lost_queued(root) == []
    last = governance.read_audit(root)[-1]
    assert last["action"] == "purge-forgotten" and last["selector_sha256"] == q.selector.fingerprint(), last
    assert git(repo, "rev-parse", "HEAD") == head


def test_a_preview_that_finds_nothing_records_nothing_and_its_forget_takes_the_entry_off(
    initialised: Config, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 30 C371 (ruling 43): the dry run's note offered a --forget that it had just refused, since a
    preview records no found_nothing. The preview stays read-only (manifest, queue and audit trail the same
    bytes). B13 round 31 C565: forget looks the entry up itself, so the preview's note and its counted line
    are the run's, and the forget they print takes the entry off with no run of the queue between."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    q = _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    lock = {root / "agentsync.lock", root / "agentsync.lock.json"}  # the writer lock and its holder sidecar

    def state() -> dict[Path, tuple[bytes, int]]:  # every state file's bytes and mtime, the lock aside
        files = (f for f in root.rglob("*") if f.is_file() and f not in lock)
        return {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in files}

    before = state()
    capsys.readouterr()
    with caplog.at_level(logging.WARNING):
        assert cli.main(["purge", "--queue", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    said = capsys.readouterr().out
    assert f"note: {governance.unresolved_note(q)}" in said, said
    assert governance.unresolved_purges(1) in caplog.text, caplog.text
    assert "looks an entry up" not in said + caplog.text and "records nothing" not in said + caplog.text
    assert state() == before, "a preview writes nothing"
    assert governance.pending_purges(root) == [q] and not governance.pending_purges(root)[0].found_nothing
    assert cli.main(_forget_argv(cfg)) == cli.EXIT_OK
    assert governance.pending_purges(root) == []
    assert governance.read_audit(root)[-1]["action"] == "purge-forgotten"


def test_forget_refuses_an_entry_a_run_has_not_found_nothing_for(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ruling 26's refusal: an entry whose file is listed again is never forgotten: exit 1 with why it stays
    queued, the entry kept; --forget goes with --queue alone."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    q = _queue_upstream(initialised, "projects/sample.txt")
    sid = q.selector.stable_id
    capsys.readouterr()
    argv = ["purge", "--queue", "--forget", f"id={sid}", "--source", "source", "--config", cfg]
    assert cli.main(argv) == cli.EXIT_FAILED
    assert "not forgotten: stays queued: the manifest lists the file as live" in capsys.readouterr().err
    assert governance.pending_purges(root) == [q]
    assert (
        cli.main(["purge", "--forget", f"id={sid}", "--source", "source", "--config", cfg]) == cli.EXIT_USAGE
    )


def test_forget_refuses_a_kind_it_never_takes_by_that_reason(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C358 (ruling 43): a DLP, erasure or operator entry was refused as one "a queue run has not
    looked up", though no run ever makes it one --forget takes. It is refused by its kind; beside an
    upstream deletion of the same id, the refusal is the upstream deletion's, never "never"."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    never = "--forget takes only an upstream-deleted or label-escalation entry"
    for n, reason in enumerate(
        (
            governance.PurgeReason.DLP_REMEDIATION,
            governance.PurgeReason.ERASURE_REQUEST,
            governance.PurgeReason.OPERATOR,
        )
    ):
        sel = governance.PurgeSelector(stable_id=f"contoso-volume:held-004{n}", source_id="source")
        assert governance.enqueue_purge(root, sel, reason)
        queued = governance.pending_purges(root)
        capsys.readouterr()
        argv = ["purge", "--queue", "--forget", f"id={sel.stable_id}", "--source", "source", "--config", cfg]
        assert cli.main(argv) == cli.EXIT_FAILED, reason
        err = capsys.readouterr().err
        a = "a" if reason is governance.PurgeReason.DLP_REMEDIATION else "an"
        assert f"not forgotten: {a} {reason.value} entry stays queued: {never}" in err, err
        assert "has not looked it up" not in err and governance.pending_purges(root) == queued
    # a listed file's id, so the upstream deletion stays queued now that forget looks an entry up (C565)
    both = governance.PurgeSelector(
        stable_id=_stable_id(initialised, "projects/sample.txt"), source_id="source"
    )
    governance.enqueue_purge(root, both, governance.PurgeReason.DLP_REMEDIATION)
    governance.enqueue_purge(root, both, governance.PurgeReason.UPSTREAM_DELETED)
    capsys.readouterr()
    argv = ["purge", "--queue", "--forget", f"id={both.stable_id}", "--source", "source", "--config", cfg]
    assert cli.main(argv) == cli.EXIT_FAILED
    err = capsys.readouterr().err
    assert never not in err and "not forgotten: stays queued: the manifest lists the file as live" in err, err


def _forget_argv(cfg: str, sid: str = "contoso-volume:retired-0042") -> list[str]:
    """``purge --queue --forget`` of the queued upstream deletion ``sid`` of source ``source``."""
    return ["purge", "--queue", "--forget", f"id={sid}", "--source", "source", "--config", cfg]


def test_forget_looks_an_entry_up_itself_and_runs_no_other_queued_purge(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C565: forget refused an entry no real `purge --queue` had marked found-nothing, and that
    run is the whole queue's, so taking one entry off ran every other runnable queued erasure first. Forget
    looks the entry up itself, dry, as the run does: after a preview it takes off an upstream deletion whose
    id reaches nothing while an operator purge of a synced file stays queued, that file's page and the docs
    repo's HEAD unchanged, and it writes only a purge-forgotten line."""
    cfg = _synced(initialised)
    repo = expand(initialised.docs_repo)
    root = expand(initialised.state_paths.root)
    q = _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    op = governance.PurgeSelector(
        stable_id=_stable_id(initialised, "projects/sample.txt"), source_id="source"
    )
    assert governance.enqueue_purge(root, op, governance.PurgeReason.OPERATOR)
    (kept,) = [e for e in governance.pending_purges(root) if e.selector == op]
    head, page = git(repo, "rev-parse", "HEAD"), (repo / _PAGE).read_bytes()
    assert cli.main(["purge", "--queue", "--dry-run", "--config", cfg]) == cli.EXIT_OK
    trail = len(governance.read_audit(root))
    capsys.readouterr()
    rc = cli.main(_forget_argv(cfg))
    said = capsys.readouterr()
    assert rc == cli.EXIT_OK and "taken off the queue: " in said.out, said
    assert governance.pending_purges(root) == [kept]
    lines = governance.read_audit(root)[trail:]
    assert [a["action"] for a in lines] == ["purge-forgotten"], lines
    assert lines[0]["selector_sha256"] == q.selector.fingerprint()
    assert git(repo, "rev-parse", "HEAD") == head and (repo / _PAGE).read_bytes() == page


@pytest.mark.parametrize("row", ["refused", "gone"])
def test_forget_refuses_an_entry_whose_id_reaches_a_page(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, row: str
) -> None:
    """B13 round 31 C565: forget's own look-up is the queue's. An entry whose id the manifest names outside
    its stored aliases (a refused row: C178's case, which the run purges unprobed) or whose dry purge finds
    its page in the docs history (no row at all) is refused, the run named, after a dry purge that read the
    holds; the queue and the docs repo stay as they were."""
    cfg = _synced(initialised)
    repo = expand(initialised.docs_repo)
    root = expand(initialised.state_paths.root)
    q = _queue_upstream(initialised, "projects/sample.txt")
    db = sqlite3.connect(expand(initialised.state_paths.db))
    with db:
        if row == "refused":  # no longer listed, so not kept: the run would purge it
            db.execute("UPDATE items SET state = 'refused' WHERE stable_id = ?", (q.selector.stable_id,))
        else:
            db.execute("DELETE FROM items WHERE stable_id = ?", (q.selector.stable_id,))
    db.close()
    qfile = governance._queue_file(root)

    def kept() -> tuple[bytes, str, int]:  # the queue file, the docs repo's HEAD and the trail's length
        return qfile.read_bytes(), git(repo, "rev-parse", "HEAD"), len(governance.read_audit(root))

    before, real, runs = kept(), governance.purge, []

    def counted(*args: Any, **kwargs: Any) -> governance.PurgeReport:
        runs.append(bool(kwargs.get("dry_run")))
        return real(*args, **kwargs)

    monkeypatch.setattr(governance, "purge", counted)
    reaches = (
        "not forgotten: stays queued: its id reaches a page; `~/.local/bin/agentsync purge --queue` runs"
    )
    for dry in ([], ["--dry-run"]):
        capsys.readouterr()
        assert cli.main([*_forget_argv(cfg, q.selector.stable_id), *dry]) == cli.EXIT_FAILED, dry
        err = capsys.readouterr().err
        assert reaches in err and kept() == before, err
    assert runs == [True, True], runs  # one dry purge each, never a real one


@pytest.mark.parametrize("how", ["source", "all", "lost", "unread"])
def test_forget_of_an_entry_whose_id_reaches_a_page_under_a_hold_says_the_queue_runs_words(
    initialised: Config, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """B13 round 31 C565 (rulings 19, 32): forget refused an entry the manifest names outside its stored
    aliases (C178's case) with "its id reaches a page; purge --queue runs it" before any hold was read, so
    under a hold it invited the run the hold refuses. Forget reads the holds as the queue's run does: under a
    hold on the source or on all, a lost hold or a hold list that cannot be read, its words are the preview's
    for the entry, and it invites no `purge --queue`."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    q = _queue_upstream(initialised, "projects/sample.txt")
    db = sqlite3.connect(expand(initialised.state_paths.db))
    with db:  # no longer listed, so not kept: the run would purge it, unprobed (C178)
        db.execute("UPDATE items SET state = 'refused' WHERE stable_id = ?", (q.selector.stable_id,))
    db.close()
    scope = "all" if how == "all" else "source"
    assert cli.main(["hold", scope, "--reason", "matter 7", "--owner", "legal", "--config", cfg]) == 0
    holds = governance._holds_file(root)
    if how == "lost":
        holds.write_text('{"holds": []}\n', encoding="utf-8")
    elif how == "unread":
        holds.write_text("{", encoding="utf-8")
    capsys.readouterr()
    cli.main(["purge", "--queue", "--dry-run", "--config", cfg])
    said = capsys.readouterr()
    if how == "unread":  # every command stops on the hold list, the preview too, with its state line
        (words,) = [ln for ln in said.err.splitlines() if ln.startswith("error: state: ")]
    else:
        (note,) = [ln for ln in said.out.splitlines() if "note: stays queued: " in ln]
        words = "not forgotten: " + note.split("note: ", 1)[1]
    assert "reaches a page" not in words, words
    assert cli.main(_forget_argv(cfg, q.selector.stable_id)) == cli.EXIT_FAILED
    err = capsys.readouterr().err
    assert words in err and "purge --queue" not in err, (words, err)
    assert governance.pending_purges(root) == [q]


@pytest.mark.parametrize("how", ["source", "all", "lost", "unread"])
def test_forget_of_an_entry_a_run_found_nothing_for_stops_at_a_hold_set_after_that_run_c778(
    initialised: Config, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """B13 round 33 C778 (ruling 78): the found_nothing branch skipped the one hold read on forget's path, so
    a hold set after the run that marked the entry took no effect: rc 0, the entry gone, a purge-forgotten
    line, against the help's `refused while ... a hold covers its source`. Forget and its dry run refuse in
    the probe's words under a hold on the source or on all and a lost hold, and on the hold list's own error
    when it cannot be read; the same forget goes after the release."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    purge = ["purge", "--queue", "--config", cfg]
    selector = governance.PurgeSelector.parse("id=contoso-volume:retired-0042", source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.UPSTREAM_DELETED)
    assert cli.main(purge) == cli.EXIT_OK
    (q,) = governance.pending_purges(root)
    assert q.found_nothing
    scope = "all" if how == "all" else "source"
    assert cli.main(["hold", scope, "--reason", "matter 7", "--owner", "legal", "--config", cfg]) == 0
    holds = governance._holds_file(root)
    keep = holds.read_bytes()
    if how == "lost":
        holds.write_text('{"holds": []}\n', encoding="utf-8")
    elif how == "unread":
        holds.write_text("{", encoding="utf-8")
    capsys.readouterr()
    forget = _forget_argv(cfg, q.selector.stable_id)

    def forgotten() -> list[dict[str, object]]:
        return [r for r in governance.read_audit(root) if r.get("action") == "purge-forgotten"]

    for argv in (forget, [*forget, "--dry-run"]):
        assert cli.main(argv) == cli.EXIT_FAILED
        err = capsys.readouterr().err
        if how == "unread":
            assert err.startswith("error: state: ") and "is not the hold list agentsync can read" in err, err
        else:
            assert "not forgotten: stays queued: purge suspended by legal/records hold: " in err, err
            assert "Release it first (records owner)." in err, err
        assert "purge --queue`" not in err, err
    assert governance.pending_purges(root) == [q] and not forgotten()
    holds.write_bytes(keep)
    assert cli.main(["hold", scope, "--release", "--owner", "legal", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main([*forget, "--dry-run"]) == cli.EXIT_OK
    assert governance.pending_purges(root) == [q] and not forgotten()
    assert cli.main(forget) == cli.EXIT_OK
    assert governance.pending_purges(root) == [] and len(forgotten()) == 1
    capsys.readouterr()


def test_forget_under_a_hold_on_its_source_refuses_with_the_hold(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C565: the dry purge forget runs is refused under a hold, as the run keeps the entry, so
    forget refuses with the hold's words and the entry stays queued."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    q = _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    assert cli.main(["hold", "source", "--reason", "matter 7", "--owner", "legal", "--config", cfg]) == 0
    capsys.readouterr()
    assert cli.main(_forget_argv(cfg)) == cli.EXIT_FAILED
    err = capsys.readouterr().err
    assert "not forgotten: stays queued: purge suspended by legal/records hold" in err, err
    assert governance.pending_purges(root) == [q]


def test_forget_dry_run_looks_an_entry_up_and_writes_nothing(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C565: `--forget --dry-run` runs the same look-up and says it would take the entry off;
    the audit trail, the queue, the manifest and every other state file keep their bytes and times."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    q = _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    lock = {root / "agentsync.lock", root / "agentsync.lock.json"}

    def state() -> dict[Path, tuple[bytes, int]]:  # every state file's bytes and mtime, the lock aside
        files = (f for f in root.rglob("*") if f.is_file() and f not in lock)
        return {f: (f.read_bytes(), f.stat().st_mtime_ns) for f in files}

    before = state()
    capsys.readouterr()
    rc = cli.main([*_forget_argv(cfg), "--dry-run"])
    said = capsys.readouterr()
    assert (
        rc == cli.EXIT_OK and "would take off the queue purge id=contoso-volume:retired-0042" in said.out
    ), said
    assert state() == before and governance.pending_purges(root) == [q]


def test_the_page_id_and_the_queued_id_are_named_apart() -> None:
    """B13 round 31 C557: status's kept line gave the by-hand purge and the forget one `id=<its id>`, while
    the two ids always differ for an entry kept until its id is found (C378): the by-hand purge takes the
    page's id, from its front matter, and the forget the queued id, which each entry's note fills in."""
    words = governance.unresolved_purges(2)
    by_hand = (
        "purge id=<the page's id> --source <its source> --reason <its reason>` (the id in the page's front"
    )
    assert by_hand in words, words
    assert "`~/.local/bin/agentsync purge --queue --forget id=<the queued id> --source <its source>`" in words
    assert "id=<its id>" not in words, words
    assert "(each entry's reason is on its line when a queue run keeps it)" in words
    # the pointer is the entry's own line, never the audit line, which carries no id (C557)
    tail = "with an audit line (the entry's own line from a queue run gives it with the queued id filled in)"
    assert words.endswith(tail), words
    q = governance.QueuedPurge(
        governance.PurgeSelector(source_id="contoso", stable_id="contoso-volume:0042"),
        governance.PurgeReason.UPSTREAM_DELETED,
        "2026-10-25",
    )
    note = governance.unresolved_note(q)
    assert "purge id=<the page's id> --source <its source> --reason upstream-deleted`" in note, note
    assert "id=<its id>" not in note and "--forget id=contoso-volume:0042 --source contoso`" in note, note


def test_a_by_hand_purge_the_cli_prints_carries_the_entrys_own_reason() -> None:
    """B13 round 29 C193: the by-hand purge in the notes had no --reason (the default, operator, suppresses
    an upstream deletion's file) or a fixed upstream-deleted (which lets a label-escalation file sync back).
    Each carries its entry's own reason."""
    for reason in governance.KEPT_REASONS:
        q = governance.QueuedPurge(
            governance.PurgeSelector(source_id="contoso", stable_id="contoso-volume:0042"),
            reason,
            "2026-10-25",
        )
        note = governance.unresolved_note(q)
        assert f"--source <its source> --reason {reason.value}`" in note and "--reason <" not in note, note
        assert f"docs=<page path> --reason {reason.value}`" in note, note
    assert "--reason <its reason>`" in governance.unresolved_purges(2)
    escalation = governance.QueuedPurge(
        governance.PurgeSelector(source_id="contoso", stable_id="contoso-volume:0042"),
        governance.PurgeReason.LABEL_ESCALATION,
        "2026-10-25",
    )
    kept = governance._kept_note(escalation, [("contoso", "contoso-volume:0042")])
    assert "--source <its source> --reason label-escalation` erases it anyway" in kept, kept


def test_status_and_the_loop_read_no_history_for_a_kept_entry(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 28 I93: only `purge --queue` looks for a queued id in the docs history; status, the loop and
    partition_purges judge an entry the run kept (its found_nothing mark) from the manifest and the queue."""
    cfg = _synced(initialised)
    _queue_stored(initialised, "contoso-volume:retired-0042", [], ago=False)
    qfile = governance._queue_file(expand(initialised.state_paths.root))
    data = json.loads(qfile.read_text(encoding="utf-8"))
    data["queue"][0]["found_nothing"] = True
    qfile.write_text(json.dumps(data), encoding="utf-8")

    def no_history(*_a: object, **_k: object) -> None:
        raise AssertionError("the kept-entry judgment read the docs history")

    for name in ("_commit_graph", "_CatFile", "purge"):
        monkeypatch.setattr(governance, name, no_history)
    (q,) = governance.pending_purges(initialised.state_paths.root)
    runnable, kept = governance.partition_purges(initialised.state_paths)
    assert not runnable and [w for _q, w in kept] == [governance.unresolved_note(q)], kept
    assert governance._kept_queued(initialised.state_paths.db, q) == governance.unresolved_note(q)
    assert governance.unresolved_purges(1) in loop.next_step(initialised).notes
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if "purge --queue --dry-run" in ln], out


@pytest.mark.parametrize("route", ["restored copy lists it", "purge docs= by hand"])
def test_a_stored_alias_keeps_a_listed_page_and_a_hand_purge_of_its_page_dequeues_it(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path, route: str
) -> None:
    """B13 round 28 I109: an entry re-keyed before its deletion carries the item's first id as a stored alias.
    A restored older manifest that lists that id as live keeps the entry queued and the page (a run seeded
    with the alias would erase it); after the new start a hand `purge docs=<page>` of the old-id page takes
    the entry off the queue (report.items holds the alias, not the queued id)."""
    cfg = _synced(initialised)
    repo = expand(initialised.docs_repo)
    sid = _stable_id(initialised, "projects/sample.txt")
    if route == "restored copy lists it":
        _queue_stored(initialised, "contoso-volume:rekeyed-0042", [sid], ago=False)
        (q,) = governance.pending_purges(initialised.state_paths.root)
        ((_q, why),) = governance.partition_purges(initialised.state_paths)[1]
        assert why.startswith(
            "stays queued: the manifest lists the file as live or online-only (1 row, 1 of "
            "them under an earlier id)"
        ), why
        head = git(repo, "rev-parse", "HEAD")
        capsys.readouterr()
        assert cli.main(["purge", "--queue", "--config", cfg]) == cli.EXIT_OK
        assert "VERIFIED" not in capsys.readouterr().out
        assert governance.pending_purges(initialised.state_paths.root) == [q]
        assert git(repo, "rev-parse", "HEAD") == head and (repo / _PAGE).is_file()
        return
    _queue_stored(initialised, "contoso-volume:rekeyed-0042", [sid], ago=True)
    _delete_then_new_start(initialised, tmp_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    assert cli.main(["purge", f"docs={_PAGE}", "--config", cfg]) == cli.EXIT_OK
    assert ": VERIFIED · 1 item" in capsys.readouterr().out
    assert governance.pending_purges(initialised.state_paths.root) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize("dlp", [False, True], ids=["kept only", "with a DLP entry"])
def test_over_a_manifest_this_account_cannot_open_purge_refuses_and_names_the_fail_that_is_there(
    initialised: Config, capsys: pytest.CaptureFixture[str], dlp: bool
) -> None:
    """B13 round 27 P24, P46: over a 0000 manifest the queued-purge words named a state_dir.manifest FAIL
    status never printed (its FAIL is state_dir.files) and said `purge --queue` refuses, while it exited 0
    with the entry skipped, and stopped only when a DLP entry was queued too. They name state_dir.files, and
    the queue, its dry run and a selector each stop on the state file's error, whatever the queue holds."""
    cfg = _synced(initialised)
    repo = initialised.docs_repo
    _queue_upstream(initialised, "projects/sample.txt")
    root = expand(initialised.state_paths.root)
    if dlp:
        sel = governance.PurgeSelector.parse("docs=mirror/source/README.txt.md", source_id=None)
        assert governance.enqueue_purge(root, sel, governance.PurgeReason.DLP_REMEDIATION)
    db = expand(initialised.state_paths.db)
    qfile = governance._queue_file(root)
    before = (qfile.read_bytes(), git(repo, "rev-parse", "HEAD^{tree}"))
    db.chmod(0o000)
    try:
        capsys.readouterr()
        _rc, out = _status(cfg, capsys)
        assert any(ln.startswith("[FAIL] state_dir.files ") for ln in out), out
        assert not [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")], out
        said = [ln for ln in out if "queued purge waits on agentsync's state file" in ln]
        assert said and all("the state_dir.files [FAIL] line says what to do first" in ln for ln in said), out
        assert not [ln for ln in out if "state_dir.manifest" in ln], out
        for argv in (["purge", "--queue"], ["purge", "--queue", "--dry-run"], ["purge", "docs=mirror/x.md"]):
            capsys.readouterr()
            assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
            err = capsys.readouterr().err.splitlines()
            assert len([ln for ln in err if ln.startswith("error: state: ")]) == 1, (argv, err)
    finally:
        db.chmod(0o600)
    assert (qfile.read_bytes(), git(repo, "rev-parse", "HEAD^{tree}")) == before


@pytest.mark.parametrize("n", [1, 2])
def test_the_queued_purge_words_count_with_agreement_and_status_says_the_sentence_at_most_twice(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path, n: int
) -> None:
    """B13 round 27 P118: over a lost manifest status printed "1 queued purge(s) wait on ..." three times
    (the loop's note, the governance.purge_queue line, the queued-purges-kept line). The count agrees, no
    "(s)", and the full sentence is said at most twice: the kept line gives the count and points at it."""
    cfg = _synced(initialised)
    _queue_upstream(initialised, "projects/sample.txt")
    if n == 2:
        _queue_upstream(initialised, "projects/acme/Kickoff Notes.docx")
    db = expand(initialised.state_paths.db)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    words = "1 queued purge waits on agentsync's state file" if n == 1 else "2 queued purges wait on"
    assert any(words in ln for ln in out), out
    assert not [ln for ln in out if "(s)" in ln], out
    assert sum(1 for ln in out if "queued purge" in ln and "wait" in ln and "state file" in ln) <= 2, out
    assert f"queued purges kept: {n} (the governance.purge_queue line says why)" in out, out
    assert governance.kept_purges(1).startswith("1 upstream deletion stays queued while its file")
    assert governance.kept_escalations(2).startswith("2 label-escalation purges stay queued")


def test_the_reports_status_says_why_a_queued_purge_is_kept_where_doctor_prints_no_ok_line(
    initialised: Config, tmp_path: Path
) -> None:
    """B13 round 28 I18: the report's Status said "queued purges kept: 1 (the governance.purge_queue line
    says why)", but the report's Doctor prints only the lines that are not ok, so that [ok] line is never
    there. The report's Status gives the sentence itself; `agentsync status` keeps the pointer (P118)."""
    _synced(initialised)
    _queue_upstream(initialised, "projects/sample.txt")
    db = expand(initialised.state_paths.db)
    kept = tmp_path / "kept.sqlite"
    db.rename(kept)
    for side in db.parent.glob(db.name + "-*"):
        side.unlink()
    pointer = "the governance.purge_queue line says why"
    assert f"queued purges kept: 1 ({pointer})" in cli._status_lines(initialised)
    text, _red = setup_report.build_report(initialised.config_path, hooks=cli._report_hooks())
    status = text.split("\n## Status", 1)[1].split("\n## ", 1)[0]
    _runnable, held = governance.partition_purges(initialised.state_paths)
    assert f"queued purges kept: {'; '.join(governance.kept_lines(held))}" in status, status  # C112
    assert pointer not in text, [ln for ln in text.splitlines() if pointer in ln]
    # the manifest replaced by a new start that names nothing for the id: "not resolvable", once
    kept.rename(db)
    _new_start(initialised, tmp_path)
    _queue_upstream(initialised, None, stable_id="contoso-volume:retired-0042")
    assert cli.main(["sync", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    # not looked up yet until a queue run probes it (B13 round 29 C102); then kept, its id found nowhere
    assert cli.main(["purge", "--queue", "--config", str(initialised.config_path)]) == cli.EXIT_OK
    text, _red = setup_report.build_report(initialised.config_path, hooks=cli._report_hooks())
    status = text.split("\n## Status", 1)[1].split("\n## ", 1)[0]
    block = status.split("~~~text", 1)[1].split("~~~", 1)[0]  # status's own lines, before the parts
    assert pointer not in text and "queued purges kept: " in block, status
    assert block.count(governance.unresolved_purges(1)) == 1, block


@pytest.mark.parametrize(
    "what", ["damaged JSON", "a fifo", "a folder", "a link through a file", "a symlink loop"]
)
def test_a_lost_manifest_beside_a_heartbeat_that_cannot_be_read_is_still_lost(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path, what: str
) -> None:
    """B13 round 27 P111 (ruling 17): with manifest.sqlite gone and heartbeat.json damaged or a fifo, the
    heartbeat read as no record, so the sync started a new manifest over the mirror with no word to the
    person. It is still lost, in its own words and the lost manifest's fix; moving heartbeat.json aside, as
    the fix says, starts the new manifest. B13 round 28 I62, I32 (ruling 21): the heartbeat's warn beside it
    never promises "the next completed pass rewrites it", since no pass runs until the person decides; it
    names the state_dir.manifest line."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    db, hb = expand(sp.db), expand(sp.heartbeat)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    if what == "damaged JSON":
        hb.write_bytes(hb.read_bytes()[:20] + b"\x00garbage")
    elif what == "a link through a file":
        hb.unlink()
        hb.symlink_to(tmp_path / "afile" / "heartbeat.json")
        (tmp_path / "afile").write_text("a file\n", encoding="utf-8")
    elif what == "a symlink loop":
        hb.unlink()
        hb.symlink_to(hb)
    else:
        hb.unlink()
        _make_not_a_file(hb, what)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert rc == cli.EXIT_FAILED and f"{db} {manifest_mod.LOST_MANIFEST_UNREAD}" in failed, failed
    assert doctor.LOST_MANIFEST_FIX in failed, failed
    assert not [ln for ln in out if "the next sync starts a new one" in ln], out
    beats = [ln for ln in out if ln.startswith("[warn] heartbeat ")]
    assert not [ln for ln in beats if ln.endswith("rewrites it")], beats
    if what != "a folder":  # a folder keeps its own FAIL, "no pass can write over it" (E39)
        assert [ln for ln in beats if doctor.HEARTBEAT_LOST_TAIL in ln], out
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    err = capsys.readouterr().err
    if what != "a folder":  # a folder stops the sync on its own move aside first, the person's too
        assert manifest_mod.LOST_MANIFEST_UNREAD in err, err
    assert not db.exists(), "no new manifest over earlier passes"
    hb.rename(tmp_path / "heartbeat.kept")  # the fix, followed
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert db.exists()


@pytest.mark.parametrize("body", [b"", b"x"])
def test_a_manifest_too_short_to_be_one_beside_earlier_passes_is_lost_never_a_new_start(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path, body: bytes
) -> None:
    """B13 round 28 I92 (ruling 20): manifest.sqlite as 0 bytes or 1 byte beside a heartbeat that records
    passes passed status, `purge --queue` ran a queued label escalation blind and erased a current page, and
    a sync started a new manifest over the mirror unasked: SQLite opens such a file as a new database. It is
    lost, "empty or too short", with the damaged manifest's fix (it aside with heartbeat.json); purge and sync
    refuse; following the fix starts the new manifest."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    db = expand(sp.db)
    page = "mirror/source/projects/sample.txt.md"
    sel = governance.PurgeSelector.parse(f"docs={page}", source_id=None)
    assert governance.enqueue_purge(expand(sp.root), sel, governance.PurgeReason.LABEL_ESCALATION)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    db.write_bytes(body)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert rc == cli.EXIT_FAILED and f"{db} {manifest_mod.LOST_MANIFEST_EMPTY}" in failed, failed
    assert doctor.MANIFEST_FIX in failed, failed
    assert "manifest: empty or too short (earlier syncs recorded; " in "\n".join(out), out
    assert not [ln for ln in out if "purge --queue --dry-run" in ln], "no purge is invited"
    for argv in (["purge", "--queue"], ["sync"]):
        capsys.readouterr()
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
        assert manifest_mod.LOST_MANIFEST_EMPTY in capsys.readouterr().err, argv
    assert db.read_bytes() == body, "no new manifest over earlier passes"
    assert _page_kept(initialised, page)
    db.rename(tmp_path / "manifest.kept")  # the fix, followed: it aside, and heartbeat.json with it
    expand(sp.heartbeat).rename(tmp_path / "heartbeat.kept")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()


def test_a_lost_manifest_beside_a_heartbeat_link_to_nothing_is_lost_unread(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 29 C118 (ruling 29): heartbeat.json as a link to nothing beside a missing manifest read as no
    heartbeat, a first start, so a sync started a new manifest over earlier passes unasked. agentsync renames
    a regular file there, so a person made the link: it is a heartbeat that cannot be read, lost-unread, and
    moving it aside (the link) starts the new manifest. B13 round 30 C310: status says so in one heartbeat
    warn, not an ok line per source."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    db, hb = expand(sp.db), expand(sp.heartbeat)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    hb.unlink()
    hb.symlink_to(tmp_path / "gone" / "heartbeat.json")
    assert manifest_mod.lost_words(db) == manifest_mod.LOST_MANIFEST_UNREAD
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert rc == cli.EXIT_FAILED and f"{db} {manifest_mod.LOST_MANIFEST_UNREAD}" in failed, failed
    # one heartbeat warn saying what the file is, never "no completed pass recorded yet" per source under a
    # FAIL saying earlier passes cannot be ruled out (B13 round 30 C310)
    (beat,) = [ln for ln in out if ln.startswith("[warn] heartbeat ")]
    assert doctor.HEARTBEAT_LOST_TAIL in beat and "does not exist" in beat and "(fix:" not in beat, beat
    assert not [ln for ln in out if ln.startswith("[ok  ] heartbeat.")], out
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert manifest_mod.LOST_MANIFEST_UNREAD in capsys.readouterr().err
    assert not db.exists() and hb.is_symlink(), "no new manifest, the link left where it is"
    db.write_bytes(b"")
    assert manifest_mod.lost_words(db) == manifest_mod.LOST_MANIFEST_EMPTY_UNREAD
    db.unlink()
    hb.rename(tmp_path / "heartbeat.kept")  # the fix, followed
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert db.exists()


def test_a_heartbeat_link_to_nothing_beside_a_good_manifest_keeps_its_per_source_lines(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 30 C310's other side: beside a manifest that reads, a heartbeat.json linked to nothing is no
    record yet, not the lost manifest's warn, and the next pass's rename replaces the link."""
    cfg = _synced(initialised)
    hb = expand(initialised.state_paths.heartbeat)
    hb.unlink()
    hb.symlink_to(tmp_path / "gone" / "heartbeat.json")
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("[warn] heartbeat ")], out
    assert [
        ln for ln in out if ln.startswith("[ok  ] heartbeat.") and "no completed pass recorded yet" in ln
    ], out
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()
    assert hb.is_file() and not hb.is_symlink()


@pytest.mark.parametrize("body", [b"", b"j" * 50])
def test_a_manifest_linked_to_a_file_too_short_to_be_one_is_lost(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path, body: bytes
) -> None:
    """B13 round 29 C202 (ruling 29): manifest.sqlite as a link to a 0-byte file beside a heartbeat that
    records passes passed status, and the sync built a new manifest in the link's target unasked: SQLite opens
    what the link reaches. It is lost-short, as the file itself is; the sync refuses and writes nothing
    there; a link to a manifest of 100 bytes or more is judged as before."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    target = tmp_path / "elsewhere" / "real.sqlite"
    target.parent.mkdir()
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    target.write_bytes(body)
    db.symlink_to(target)
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert rc == cli.EXIT_FAILED and manifest_mod.LOST_MANIFEST_EMPTY in failed, failed
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert manifest_mod.LOST_MANIFEST_EMPTY in capsys.readouterr().err
    assert target.read_bytes() == body and not target.with_name("real.sqlite-wal").exists()
    with pytest.raises(ManifestLostError) as raised:
        Manifest(db)
    assert raised.value.errno == errno.EINVAL
    target.write_bytes(b"j" * 100)
    assert manifest_mod.lost_words(db) is None


@pytest.mark.parametrize(
    "body", [b"jj", b"j" * 40, b"j" * 99, b"SQLite format 3\x00\x10\x00\x02\x02" + b"\x00" * 30]
)
def test_a_manifest_of_2_to_99_bytes_is_lost_in_every_command(
    initialised: Config, capsys: pytest.CaptureFixture[str], body: bytes
) -> None:
    """B13 round 29 C192, C203 (ruling 29): a 2 to 99 byte manifest beside earlier passes was lost to status
    and purge but "file is not a database" to sync, init, add-source, reconcile, accept-deletions and
    checkpoint, which exited 65 with no NEXT, and status FAILed it twice; a WAL header prefix got a -wal and
    -shm from each command. One state_dir.manifest FAIL, every command exit 1 with the lost words and a NEXT,
    the file unchanged, and no side file written beside it."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    db = expand(sp.db)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    db.write_bytes(body)
    toml = initialised.config_path.read_bytes()
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert rc == cli.EXIT_FAILED and manifest_mod.LOST_MANIFEST_EMPTY in failed, out
    commands = [
        ["sync"], ["init"], ["reconcile"], ["add-source", str(initialised.sources[0].path)],
        ["accept-deletions", "source"], ["checkpoint"], ["curate"], ["purge", "--queue"], ["compact-history"],
    ]  # fmt: skip
    for argv in commands:
        capsys.readouterr()
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
        said = capsys.readouterr()
        assert manifest_mod.LOST_MANIFEST_EMPTY in said.err, (argv, said.err)
        assert [ln for ln in said.out.splitlines() if ln.startswith("NEXT: ")], (argv, said.out)
    assert db.read_bytes() == body and initialised.config_path.read_bytes() == toml
    assert not [p for p in db.parent.iterdir() if p.name.startswith(db.name + "-")], list(db.parent.iterdir())


def test_a_lost_manifests_error_has_one_errno_per_kind(tmp_path: Path) -> None:
    """B13 round 29 C179: the lost manifest's error was built in two places, one always ENOENT; one helper
    builds it, EINVAL for a short file and ENOENT for a missing one."""
    db = tmp_path / "manifest.sqlite"
    assert manifest_mod.lost_error(db, manifest_mod.LOST_MANIFEST).errno == errno.ENOENT
    for short in manifest_mod.LOST_MANIFEST_SHORT:
        exc = manifest_mod.lost_error(db, short)
        assert exc.errno == errno.EINVAL and exc.reason == short and str(exc) == f"{db} {short}"


def test_beside_a_manifest_too_short_the_listing_note_never_says_missing() -> None:
    """B13 round 29 C128: beside a 0-byte manifest the heartbeat's incomplete-listing warn said "the state
    file is missing"; it says empty or too short, with the fix that moves it aside with heartbeat.json."""
    db = Path("/contoso/state/manifest.sqlite")
    warn = doctor.CheckResult(
        "heartbeat.source", False, f"{doctor.LISTING_INCOMPLETE} 5 passes", doctor.Severity.WARN, fix="x"
    )
    for lost in manifest_mod.LOST_MANIFEST_SHORT:
        fail = doctor.CheckResult("state_dir.manifest", False, f"{db} {lost}", doctor.Severity.ERROR)
        (_fail, beat) = cli._listings_unread([fail, warn], None)
        assert beat.note == doctor.LISTING_STATE_SHORT_NOTE and "is missing" not in beat.note, beat
    exc = manifest_mod.lost_error(db, manifest_mod.LOST_MANIFEST_EMPTY)
    (beat,) = cli._listings_unread([warn], exc)
    assert beat.note == doctor.LISTING_STATE_SHORT_NOTE
    fail = doctor.CheckResult(
        "state_dir.manifest", False, f"{db} {manifest_mod.LOST_MANIFEST}", doctor.Severity.ERROR
    )
    (_fail, beat) = cli._listings_unread([fail, warn], None)
    assert beat.note == doctor.LISTING_STATE_LOST_NOTE


@pytest.mark.parametrize(("body", "passed"), [(b"", True), (b"x", True), (b"", False)])
def test_a_manifest_too_short_beside_earlier_passes_is_not_judged_for_time_machine(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, body: bytes, passed: bool
) -> None:
    """B13 round 29 C129: beside earlier passes a 0-byte manifest got a Time Machine warn whose fix, a sync,
    refuses on it. It is not judged there; with no pass recorded (a first start) it still is."""
    db = expand(initialised.state_paths.db)
    mirror = expand(initialised.docs_repo) / "mirror"
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(body)
    if passed:
        expand(initialised.state_paths.heartbeat).write_text(
            '{"source": {"run_id": 3, "last_success_at": "2026-10-01T00:00:00Z"}}\n', encoding="utf-8"
        )
    monkeypatch.setattr(cli.governance, "time_machine_status", lambda config: [(db, False), (mirror, False)])
    out = cli._time_machine_checks(initialised)
    infos = [r.detail for r in out if r.severity is doctor.Severity.INFO]
    warns = [r for r in out if r.severity is doctor.Severity.WARN]
    said = (
        "not checked: the state file is empty or too short to be a manifest; the state_dir.manifest line "
        "says why"
    )
    if passed:
        assert infos == [said] and len(warns) == 1 and str(db) not in warns[0].detail, out
    else:
        assert not infos and str(db) in warns[0].detail, out


def test_a_short_manifest_with_no_earlier_pass_stays_a_first_start_and_junk_keeps_its_own_fail(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """I92's controls: with no heartbeat recording a pass, a 0-byte manifest is a first start; 50 bytes of
    junk keep their own "file is not a database" FAIL."""
    db = expand(initialised.state_paths.db)
    db.parent.mkdir(parents=True, exist_ok=True)
    db.write_bytes(b"")
    assert manifest_mod.lost_words(db) is None
    db.write_bytes(b"j" * 50)
    hb = expand(initialised.state_paths.heartbeat)
    hb.write_text('{"source": {"run_id": 3, "last_success_at": "2026-10-01T00:00:00Z"}}\n', encoding="utf-8")
    assert manifest_mod.lost_words(db) is not None  # under the header: never "not a database" alone
    db.write_bytes(b"j" * 200)
    assert manifest_mod.lost_words(db) is None
    capsys.readouterr()
    _rc, out = _status(str(initialised.config_path), capsys)
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    assert "file is not a database" in failed, failed


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize("passed", [True, False])
def test_a_heartbeat_shut_by_its_own_mode_beside_a_lost_manifest_takes_the_agents_chmod_first(
    initialised: Config, capsys: pytest.CaptureFixture[str], passed: bool
) -> None:
    """B13 round 28 I42 (ruling 21): with the manifest moved aside and heartbeat.json at 0000, status's NEXT
    gave the lost manifest's decision to the person, blind, and no NEXT handed the agent the heartbeat's
    `chmod 600`, which settles whether earlier passes exist. The chmod leads, the agent's; after it the
    manifest reads "records earlier passes" (the person's), or, with no pass recorded, a first start."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    db, hb = expand(sp.db), expand(sp.heartbeat)
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    if not passed:
        hb.write_text('{"source": {"run_id": 0}}\n', encoding="utf-8")
    hb.chmod(0o000)
    try:
        capsys.readouterr()
        _rc, out = _status(cfg, capsys)
        assert out[0] == "NEXT: " + cli._fail_step(
            next(r for r in doctor.run_checks(initialised) if r.name == "heartbeat" and not r.ok)
        ), out
        assert not doctor.is_persons_fix(f"chmod 600 {doctor._shell_path(hb)}")
        assert any(
            ln.startswith("[FAIL] heartbeat ") and f"(fix: chmod 600 {doctor._shell_path(hb)})" in ln
            for ln in out
        )
    finally:
        hb.chmod(0o600)  # the agent's chmod, run
    _rc, out = _status(cfg, capsys)
    manifest = [ln for ln in out if ln.startswith("[FAIL] state_dir.manifest ")]
    if passed:
        assert manifest and manifest_mod.LOST_MANIFEST in manifest[0], out
    else:
        assert not manifest, "no pass recorded: a first start"


def test_a_damaged_heartbeat_beside_a_manifest_still_heals_on_the_next_pass(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """P111's verifier: the new rule is about a missing manifest only; beside one that is there, a damaged
    heartbeat.json is rewritten by the next pass, as before."""
    cfg = _synced(initialised)
    hb = expand(initialised.state_paths.heartbeat)
    hb.write_bytes(b"{not json")
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    assert isinstance(json.loads(hb.read_text(encoding="utf-8")), dict)


# ---- B13 round 27 ruling 18: a linked manifest's sides are its target's (P42); P41 ----


def _link_the_manifest(config: Config) -> tuple[Path, Path]:
    """manifest.sqlite moved to real.sqlite in the state folder, sides with it, and a link in its place."""
    root = expand(config.state_paths.root)
    db = expand(config.state_paths.db)
    real = root / "real.sqlite"
    for name in ("", "-wal", "-shm"):
        here = db.with_name(db.name + name)
        if here.exists():
            here.rename(real.with_name(real.name + name))
    db.symlink_to(real)
    return db, real


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_beside_a_linked_manifest_a_folder_at_its_targets_side_is_the_persons_not_one_beside_the_link(
    initialised: Config, capsys: pytest.CaptureFixture[str], suffix: str
) -> None:
    """B13 round 27 P42 (ruling 18): sqlite keeps a linked manifest's -wal and -shm by the target. A folder
    at real.sqlite-shm passed status while every sync stopped on "attempt to write a readonly database", and
    a harmless folder at manifest.sqlite-shm beside the link FAILed status and blocked curate. The target's
    side is judged (status FAILs it, sync stops on that line, following the fix ends in a clean sync); the
    one beside the link is not."""
    cfg = _synced(initialised)
    db, real = _link_the_manifest(initialised)
    beside = db.with_name(db.name + suffix)
    beside.mkdir()  # a leftover beside the link: none of sqlite's business
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    assert not [ln for ln in out if ln.startswith("[FAIL] state_dir")], out
    for argv in (["sync"], ["curate"]):
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_OK, (argv, capsys.readouterr())
    side = real.with_name(real.name + suffix)
    side.unlink(missing_ok=True)
    side.mkdir()
    assert doctor.manifest_sides(db) == (real.with_name("real.sqlite-wal"), real.with_name("real.sqlite-shm"))
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    role = doctor.SIDE_ROLES[suffix]
    (failed,) = [ln for ln in out if ln.startswith("[FAIL] state_dir.files ")]
    assert rc == cli.EXIT_FAILED and f"{side} is a folder, not a file: {role} belongs there" in failed, out
    assert "aside, keeping a copy" in failed, failed
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    assert capsys.readouterr().err.splitlines() == ["error: state: " + failed.split(" — ", 1)[1]]
    side.rename(side.with_name(side.name + ".kept"))  # the fix, followed
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK, capsys.readouterr()


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_linked_manifests_side_this_account_cannot_open_is_named_by_its_own_folder(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """P42's verifier: the refused-file list and status's chmod name the target's side, by its own path."""
    _synced(initialised)
    _db, real = _link_the_manifest(initialised)
    wal = real.with_name("real.sqlite-wal")
    wal.write_bytes(b"")
    wal.chmod(0o000)
    try:
        assert wal in doctor.refused_state_files(initialised)
        shut = [r for r in doctor._check_state_dir(initialised) if r.name == "state_dir.files" and not r.ok]
        assert any(r.fix == f"chmod 600 {doctor._shell_path(wal)}" for r in shut), shut
    finally:
        wal.chmod(0o600)


def test_a_hold_over_a_lost_manifest_link_to_nothing_in_a_usable_folder_is_not_refused(
    initialised: Config, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """B13 round 27 P41: with heartbeat.json recording passes and manifest.sqlite a link to nothing in a
    usable folder, hold and its release were refused as a file that is not a file, while over a plain lost
    manifest they are not (E25: they change no page, and a hold blocks purges). Both run; curate and purge
    still stop on the lost line; nothing is created through the link; a link into a missing folder still
    refuses the hold."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    root = expand(initialised.state_paths.root)
    for name in ("", "-wal", "-shm"):
        here = db.with_name(db.name + name)
        if here.exists():
            here.rename(tmp_path / here.name)
    db.symlink_to(root / "gone.sqlite")
    hold = ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]
    capsys.readouterr()
    assert cli.main(hold) == cli.EXIT_OK, capsys.readouterr()
    assert governance.state_holds(root)
    assert cli.main(["hold", "all", "--release", "--owner", "Contoso Legal", "--config", cfg]) == cli.EXIT_OK
    for argv in (["curate"], ["purge", "--queue"]):
        capsys.readouterr()
        assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
        assert manifest_mod.LOST_MANIFEST in capsys.readouterr().err, argv
    assert not (root / "gone.sqlite").exists()
    db.unlink()
    db.symlink_to(root / "missing" / "gone.sqlite")
    capsys.readouterr()
    assert cli.main(hold) == cli.EXIT_FAILED
    assert "whose folder does not exist or refuses a write" in capsys.readouterr().err


# ---- B13 round 27: status, doctor and the commands after round 26 ----


def _stale_skill() -> None:
    for path in skill.skill_paths():
        path.write_text("an older skill\n", encoding="utf-8")


@pytest.mark.parametrize("where", ["lock", "heartbeat", "holds"])
def test_a_state_file_a_sync_stops_on_leads_status_ahead_of_the_skill_step(
    initialised: Config, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    """B13 round 27 P23: with the skill stale and a folder at the lock or heartbeat.json, status's NEXT was
    the skill's "run sync", whose sync stops on the folder and sends the agent back to status. The FAIL a sync
    stops on leads, in status and in the setup report's Loop hook alike."""
    cfg = _synced(initialised)
    sp = initialised.state_paths
    path, check = {
        "lock": (expand(sp.lock), "lock"),
        "heartbeat": (expand(sp.heartbeat), "heartbeat"),
        "holds": (governance._holds_file(expand(sp.root)), "governance.hold"),
    }[where]
    _stale_skill()
    _make_not_a_file(path, "a folder")
    capsys.readouterr()
    rc, out = _status(cfg, capsys)
    want = f"NEXT: the {check} check failed: its fix on the [FAIL] line below is the person's"
    assert rc == cli.EXIT_FAILED and out[0].startswith(want), out[0]
    hooks = cli._report_hooks()
    assert hooks.doctor is not None and hooks.loop_next is not None
    hooks.doctor(initialised)
    said = hooks.loop_next(initialised)
    lines = said.lines() if isinstance(said, loop.NextStep) else said
    assert lines[0] == out[0], (lines, out[0])


def test_a_fail_the_sync_reads_past_keeps_the_skill_step_first(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """P23's verifier: a loose mode on the manifest stops no sync, so it never leads over the skill's sync;
    with nothing a sync stops on, the skill's step still leads."""
    cfg = _synced(initialised)
    _stale_skill()
    loose = doctor.CheckResult(
        "state_dir.files",
        False,
        "readable by others: manifest.sqlite (0644)",
        doctor.Severity.ERROR,
        "chmod 600 x",
    )
    assert cli._state_stop_first(initialised, [loose]) is None
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert out[0].startswith("NEXT: the agentsync-docs skill is missing or out of date"), out[0]


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_a_queue_run_over_a_manifest_it_cannot_open_warns_once_in_words(
    initialised: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 27 P25: a queue run over a manifest this account cannot open logged two WARNINGs per entry,
    one with a PurgeSelector repr and the full path. One WARNING, counted, with its cause in words."""
    _synced(initialised)
    root = expand(initialised.state_paths.root)
    for n in range(3):
        sel = governance.PurgeSelector(source_id="source", stable_id=f"contoso-{n}")
        assert governance.enqueue_purge(root, sel, governance.PurgeReason.LABEL_ESCALATION)
    db = expand(initialised.state_paths.db)
    db.chmod(0o000)
    try:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="agentsync.governance"):
            reps = governance.run_purge_queue(initialised, dry_run=True)
    finally:
        db.chmod(0o600)
    assert [bool(r.not_run) for r in reps] == [True, True, True]
    warned = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warned) == 1, warned
    assert "3 queued purges" in warned[0] and "permission denied" in warned[0], warned
    assert "PurgeSelector(" not in warned[0] and str(Path.home()) not in warned[0], warned


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_status_over_a_manifest_it_cannot_open_warns_of_the_queue_once(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 28 I43: status over a 0000 manifest with queued purges printed the same timestamped
    "cannot tell which queued purges" WARNING four times before its NEXT (P25 fixed only the queue run).
    Once; the purge_queue line still names state_dir.files."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    for n in range(3):
        sel = governance.PurgeSelector(source_id="source", stable_id=f"contoso-{n}")
        assert governance.enqueue_purge(root, sel, governance.PurgeReason.LABEL_ESCALATION)
    db = expand(initialised.state_paths.db)
    db.chmod(0o000)
    try:
        capsys.readouterr()
        _rc, out = _status(cfg, capsys)
        err = capsys.readouterr().err
        cli.main(["status", "--config", cfg])
        err += capsys.readouterr().err
    finally:
        db.chmod(0o600)
    assert err.count("cannot tell which queued purges") <= 1, err
    assert any("governance.purge_queue" in ln and "state_dir.files" in ln for ln in out), out


def test_a_hold_and_its_release_print_their_result_once(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 28 I47: `hold` and `hold --release` printed their result twice, a timestamped WARNING
    logger line on stderr and the same text on stdout. stdout alone carries it; the audit trail records
    both."""
    cfg = _synced(initialised)
    capsys.readouterr()
    assert cli.main(["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]) == 0
    said = capsys.readouterr()
    assert (
        said.out.startswith("hold all (state): matter 8 — set by Contoso Legal") and "WARNING" not in said.err
    )
    assert cli.main(["hold", "all", "--release", "--owner", "Contoso Legal", "--config", cfg]) == 0
    said = capsys.readouterr()
    assert "hold all: released" in said.out and "WARNING" not in said.err, said
    actions = [r["action"] for r in governance.read_audit(expand(initialised.state_paths.root))]
    assert actions[-2:] == ["hold-set", "hold-released"]


def _queue_three_then_new_start(config: Config, tmp: Path) -> None:
    for n in range(3):
        _queue_upstream(config, None, stable_id=f"contoso-{n}")
    _new_start(config, tmp)


def _queue_run_warnings(config: Config, caplog: pytest.LogCaptureFixture) -> list[str]:
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="agentsync.governance"):
        reps = governance.run_purge_queue(config)
    assert [bool(r.not_run) for r in reps] == [True, True, True], reps
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_queue_run_after_the_new_start_warns_once_counted_never_once_per_entry(
    initialised: Config, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """B13 round 28 I65 (P25's class): after the new start a queue run logged one full WARNING per entry
    ("not judged yet: ..."), which P25 had fixed for "not judged: ". One WARNING, counted."""
    _synced(initialised)
    _queue_three_then_new_start(initialised, tmp_path)
    warned = _queue_run_warnings(initialised, caplog)
    assert warned == [f"governance: {governance.new_start_purges(3)}"], warned


def test_a_queue_run_that_keeps_entries_until_their_id_is_found_warns_once_counted(
    initialised: Config, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """B13 round 28 I65 (P112's kind): after the new start and a sync, a queue run that kept 3 entries whose
    id reaches nothing logged one full WARNING per entry. One WARNING, counted."""
    cfg = _synced(initialised)
    _queue_three_then_new_start(initialised, tmp_path)
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    warned = _queue_run_warnings(initialised, caplog)
    assert warned == [f"governance: {governance.unresolved_purges(3)}"], warned


def test_status_keeps_the_holds_it_read_beside_a_queue_or_hold_list_that_is_not_a_file(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 27 P44: one try read the holds and the queue, so a folder at purge-queue.json dropped the
    HOLD lines status had read, and a folder at holds.json dropped sources.toml's own hold. Each read keeps
    its own line. B13 round 28 I25, I49 (one defect): its pointer names the check that FAILs that file,
    never "its governance [FAIL] line", which names no check."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    assert cli.main(["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal", "--config", cfg]) == 0
    queue = governance._queue_file(root)
    _make_not_a_file(queue, "a folder")
    lines = cli._status_lines(initialised)
    assert any(ln.startswith("HOLD: hold all (state): matter 8") for ln in lines), lines
    unread = (
        f"{cli.STATUS_PARTLY_UNREAD}the purge queue is not a file; the governance.purge_queue [FAIL] line"
    )
    assert any(ln.startswith(unread) for ln in lines), lines
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert any(ln.startswith("[FAIL] governance.purge_queue ") for ln in out), out
    assert not [ln for ln in out if "its governance [FAIL]" in ln], out
    queue.rmdir()
    text = initialised.config_path.read_text(encoding="utf-8")
    initialised.config_path.write_text(
        text + '\n[governance]\nhold = true\nhold_reason = "matter 9"\nhold_owner = "Contoso Legal"\n',
        encoding="utf-8",
    )
    governance._holds_file(root).unlink()
    _make_not_a_file(governance._holds_file(root), "a folder")
    lines = cli._status_lines(load_config(initialised.config_path))
    assert any(ln.startswith("HOLD: hold all (config)") for ln in lines), lines
    held = f"{cli.STATUS_PARTLY_UNREAD}the hold list is not a file; the governance.hold [FAIL] line says why"
    assert held in lines, lines


def test_a_linked_manifests_side_outside_the_state_folder_points_at_the_state_dir_lines(
    initialised: Config, tmp_path: Path
) -> None:
    """B13 round 28 I70: P42's manifest_sides entries in _says_why sat behind the gate that returns None for
    any path outside the state folder, so a refused -wal beside a linked manifest's target there pointed at
    no line, while state_dir.files judges it. It points at the state_dir lines; a target inside the state
    folder still does, and any other outside path still names none."""
    db = expand(initialised.state_paths.db)
    store = tmp_path / "store"
    store.mkdir()
    target = store / "manifest.sqlite"
    target.write_bytes(b"")
    db.parent.mkdir(parents=True, exist_ok=True)
    db.unlink(missing_ok=True)
    db.symlink_to(target)
    wal = store / "manifest.sqlite-wal"
    exc = PermissionError(errno.EACCES, "Permission denied", str(wal))
    assert cli._says_why(initialised, wal) == "the state_dir lines say why"
    assert cli._unread_words(exc, config=initialised).endswith("the state_dir lines say why")
    assert cli._says_why(initialised, tmp_path / "elsewhere.txt") is None


def test_an_openable_wal_fifo_never_hides_a_folder_at_the_shm(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 28 I16: with a -wal fifo this account can open and a folder at the -shm, the guard judged
    only the first side and left the fifo to sqlite, so init passed the -shm folder and step 1's "stops at its
    config step" was false. Every side is judged; the openable fifo alone is still left to sqlite (P49)."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    wal, shm = db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")
    wal.unlink(missing_ok=True)
    os.mkfifo(wal, 0o600)
    shm.unlink(missing_ok=True)
    shm.mkdir()
    found = doctor.state_not_a_file(initialised)
    assert found is not None and found[0] == shm, found
    capsys.readouterr()
    assert cli.main(["init", "--config", cfg]) == cli.EXIT_FAILED
    assert capsys.readouterr().err.startswith(f"error: state: {shm} is a folder"), "init stops on the -shm"
    shm.rmdir()
    assert doctor.state_not_a_file(initialised) is None, "the openable -wal fifo alone is sqlite's"


def test_a_fifo_at_the_wal_this_account_cannot_open_stops_every_command_first(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 27 P49: the -wal fifo exemption (sqlite removes a fifo it can open) also passed one this
    account cannot open, so curate ran its work before stopping and hold ran over it. That fifo stops at the
    guard, as a folder does; one it can open is still left to sqlite."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    wal = db.with_name(db.name + "-wal")
    wal.unlink(missing_ok=True)
    os.mkfifo(wal, 0o600)
    assert doctor.state_not_a_file(initialised) is None
    wal.chmod(0o000)
    try:
        found = doctor.state_not_a_file(initialised)
        assert found is not None and found[0] == wal, found
        for argv in (["curate"], ["hold", "all", "--reason", "matter 8", "--owner", "Contoso Legal"]):
            capsys.readouterr()
            assert cli.main([*argv, "--config", cfg]) == cli.EXIT_FAILED, argv
            said = capsys.readouterr()
            assert said.err.startswith(f"error: state: {wal} is a fifo"), said.err
            assert "finding" not in said.out, said.out
    finally:
        wal.unlink()


def test_state_not_a_file_is_the_first_of_state_stops_c1301(initialised: Config) -> None:
    """B13 round 37 C1301 (ruling 124): doctor.state_stops yields each independent stop in the guard's order,
    the damaged reads only on regular files (a fifo at holds.json is never read, so this never blocks), and
    state_not_a_file's answer is unchanged: the first of them."""
    _synced(initialised)
    sp = initialised.state_paths
    db, state = expand(sp.db), expand(sp.root)
    shm = db.with_name(db.name + "-shm")
    shm.unlink(missing_ok=True)
    shm.mkdir()
    heartbeat = expand(sp.heartbeat)
    heartbeat.unlink(missing_ok=True)
    heartbeat.mkdir()
    gov = governance.governance_dir(state)
    gov.mkdir(mode=0o700, exist_ok=True)
    holds = gov / "holds.json"
    holds.unlink(missing_ok=True)
    os.mkfifo(holds, 0o600)
    (gov / "suppressed.json").write_text("[]\n", encoding="utf-8")  # the wrong shape: damaged
    record = governance.purge_record_file(state)
    record.unlink(missing_ok=True)
    record.mkdir()
    flags = {"damaged": True, "lost": True}
    stops = list(doctor.state_stops(initialised, **flags))
    assert [p for p, _ in stops] == [shm, heartbeat, holds, record, gov / "suppressed.json"], stops
    assert [r.name for _, r in stops][2:] == [
        "governance.hold",
        "governance.suppressed",
        "governance.suppressed",
    ]
    assert doctor.state_not_a_file(initialised, **flags) == stops[0]
    assert doctor.state_not_a_file(initialised) == stops[0]
    without = [p for p, _ in doctor.state_stops(initialised)]  # the kinds alone: no damaged read
    assert without == [shm, heartbeat, holds, record], without
    assert doctor.state_not_a_file(initialised, manifest=False, **flags) == stops[1]


@pytest.mark.parametrize(
    ("where", "kind", "check"),
    [
        ("lock", "folder", "lock"),
        ("lock", "fifo", "lock"),
        ("lock", "link", "lock"),
        ("heartbeat", "folder", "heartbeat"),
        ("governance", "file", "governance.hold"),
        ("governance", "fifo", "governance.hold"),
        ("governance", "link", "governance.hold"),
        ("holds", "folder", "governance.hold"),
        ("holds", "fifo", "governance.hold"),
        ("holds", "link", "governance.hold"),
        ("queue", "folder", "governance.purge_queue"),
        ("queue", "fifo", "governance.purge_queue"),
        ("queue", "link", "governance.purge_queue"),
        ("holds", "damaged", "governance.hold"),
    ],
)
def test_state_not_a_file_keeps_its_answer_beside_a_later_stop_c1301(
    initialised: Config, where: str, kind: str, check: str
) -> None:
    """B13 round 37 C1301's review: state_not_a_file is the first of state_stops, pinned by value: each
    state's (path, check) is the one the guard named before, with a later stop (a folder at
    purge-record.json) beside it, which state_stops names too and state_not_a_file never does."""
    _synced(initialised)
    sp = initialised.state_paths
    state = expand(sp.root)
    gov = governance.governance_dir(state)
    gov.mkdir(mode=0o700, exist_ok=True)
    path = {
        "lock": expand(sp.lock),
        "heartbeat": expand(sp.heartbeat),
        "governance": gov,
        "holds": gov / "holds.json",
        "queue": gov / "purge-queue.json",
    }[where]
    if path.is_dir():
        path.rename(path.with_name(path.name + ".aside"))  # governance/ itself: kept, never removed
    else:
        path.unlink(missing_ok=True)
    if kind == "folder":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(path, 0o600)
    elif kind == "link":
        path.symlink_to(path.with_name("gone-nowhere"))
    elif kind == "file":
        path.write_text("{}\n", encoding="utf-8")
    else:  # damaged: the wrong shape
        path.write_text("[]\n", encoding="utf-8")
    record = governance.purge_record_file(state)
    if kind != "damaged":  # every not-a-file stop comes before a damaged read, as it always did
        record.unlink(missing_ok=True)
        record.mkdir()
    flags = {"manifest": False, "damaged": True, "lost": True}
    found = doctor.state_not_a_file(initialised, **flags)
    assert found is not None and (found[0], found[1].name) == (path, check), found
    stops = list(doctor.state_stops(initialised, **flags))
    assert stops[0] == found, stops
    if kind == "damaged":  # the kinds alone: a damaged file is no stop without damaged=True
        assert stops == [found] and doctor.state_not_a_file(initialised) is None, stops
    else:
        assert stops[-1][0] == record, stops


def test_a_stale_lock_of_a_job_under_the_default_prefix_names_its_log(initialised: Config) -> None:
    """B13 round 27 P50: with the config's label prefix changed and the job still under the default one, the
    stale-lock fix named no log though com.agentsync.poll.err.log was there. The config's prefix first, then
    the default's."""
    config = dataclasses.replace(initialised, launchd_label_prefix="com.contoso.agentsync")
    lock = expand(config.state_paths.lock)
    lock.parent.mkdir(parents=True, exist_ok=True)
    info = lock_mod.LockInfo(pid=999_999, boot_time=1, started_at="2026-10-24T00:00:00Z", label="poll")
    lock.write_text(info.render() + "\n", encoding="utf-8")
    holder = {"pid": 999_999, "label": "poll", "started_by": "launchd"}
    lock_mod._holder_path(lock).write_text(json.dumps(holder), encoding="utf-8")
    log_dir = expand(config.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    old = log_dir / "com.agentsync.poll.err.log"
    old.write_text("Traceback\n", encoding="utf-8")
    (stale,) = doctor._check_lock(config)
    assert stale.fix == f"read the crash in {old}", stale
    new = log_dir / "com.contoso.agentsync.poll.err.log"
    new.write_text("Traceback\n", encoding="utf-8")
    (stale,) = doctor._check_lock(config)
    assert stale.fix == f"read the crash in {new}", "the current job's log first"


def test_only_doctor_has_a_state_not_a_file() -> None:
    """B13 round 27 P51: governance had a state_not_a_file that built words beside doctor's that finds the
    file; the builder is governance._not_a_file_words."""
    assert not hasattr(governance, "state_not_a_file") and callable(doctor.state_not_a_file)
    detail, fix = governance._not_a_file_words(Path("/x/holds.json"), "a fifo", "the hold list")
    assert detail == "/x/holds.json is a fifo, not a file: the hold list belongs there" and "aside" in fix


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 folder")
@pytest.mark.parametrize("how", ["mode 0000", "another account", "an ACL"])
def test_a_shut_state_folder_names_the_one_check_that_fails_it(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """B13 round 27 P122: over a shut state folder every not-checked line and status's tail said "the
    state_dir lines say why" over one line. They name the one state_dir check that FAILs: state_dir for its
    mode or another account's folder, state_dir.files when the owner bits are open and it still refuses (an
    ACL)."""
    _synced(initialised)
    root = expand(initialised.state_paths.root)
    real_stat = Path.stat
    if how == "mode 0000":
        root.chmod(0o000)
    else:  # its own lstat still refuses, as an ACL or another account's folder does
        me = os.getuid()

        def refused(self: Path, *a: Any, **k: Any) -> os.stat_result:
            if self != root and (self.parent == root or root in self.parents):
                raise PermissionError(errno.EACCES, "Permission denied", str(self))
            st = real_stat(self, *a, **k)
            if self == root and how == "another account":
                fields = list(st)
                fields[4] = me + 1
                return os.stat_result(fields)
            return st

        monkeypatch.setattr(Path, "stat", refused)
        monkeypatch.setattr(Path, "lstat", lambda self: refused(self, follow_symlinks=False))
    try:
        assert doctor.state_folder_shut(initialised)
        line = doctor.state_folder_shut_line(initialised)
        assert line == ("state_dir.files" if how == "an ACL" else "state_dir"), line
        words = doctor.state_folder_unchecked(initialised)
        said = (
            f"not checked: this account cannot look inside the state folder; the {line} [FAIL] line says why"
        )
        assert words == said, words
    finally:
        monkeypatch.undo()
        root.chmod(0o700)


@pytest.mark.parametrize("where", [("-wal",), ("-shm",), ("-wal", "-shm")], ids=["wal", "shm", "both"])
def test_the_listing_note_names_each_side_that_is_not_a_file_by_its_role(
    initialised: Config, where: tuple[str, ...]
) -> None:
    """B13 round 27 P16, P146 (one defect): beside a -wal or -shm that is not a file, the incomplete-listing
    note said "a side file of the state file" while the state_dir.files lines beside it named them. It names
    each by its role, both when both are, and keeps the tail readers key on, in the plural for both (C322)."""
    _synced(initialised)
    db = expand(initialised.state_paths.db)
    for suffix in where:
        side = db.with_name(db.name + suffix)
        side.unlink(missing_ok=True)
        side.mkdir(mode=0o700)
    warn = doctor.CheckResult(
        name="heartbeat.contoso",
        ok=False,
        detail=doctor.LISTING_INCOMPLETE + "3 passes",
        severity=doctor.Severity.WARN,
        fix="sync again",
    )
    exc = sqlite3.OperationalError("unable to open database file")
    exc.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN  # type: ignore[attr-defined]
    (out,) = cli._listings_unread([warn], exc, db.parent)
    assert out.note is not None and "a side file of the state file" not in out.note, out
    # one state_dir.files FAIL per side, so "lines say" for both (B13 round 30 C322)
    tail = doctor.LISTING_STATE_SIDE_TAIL if len(where) == 1 else doctor.LISTING_STATE_SIDES_TAIL
    assert out.note.endswith(tail), out.note
    if len(where) == 2:
        assert (
            "write-ahead log and shared-memory file are not files" in out.note
            and "moves them aside" in out.note
        )
    else:
        assert f"{doctor.SIDE_ROLES[where[0]]} is not a file" in out.note and "moves it aside" in out.note


# ---- B13 round 27 lane B's reviewer ----


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-000 folder")
def test_a_linked_manifest_in_a_folder_this_account_cannot_search_gets_that_folders_line(
    initialised: Config, tmp_path: Path
) -> None:
    """P42's reviewer: a link into a folder this account cannot search gave manifest_sides no sides, so the
    target folder's own state_dir.files line could never print."""
    _synced(initialised)
    db = expand(initialised.state_paths.db)
    other = tmp_path / "other"
    other.mkdir()
    for name in ("", "-wal", "-shm"):
        here = db.with_name(db.name + name)
        if here.exists():
            here.rename(other / f"real.sqlite{name}")
    db.symlink_to(other / "real.sqlite")
    other.chmod(0o000)
    try:
        assert doctor.manifest_sides(db) == (other / "real.sqlite-wal", other / "real.sqlite-shm")
        lines = [r for r in doctor._check_state_dir(initialised) if r.name == "state_dir.files" and not r.ok]
        assert any(r.detail.startswith(f"cannot look inside {other}: ") for r in lines), lines
    finally:
        other.chmod(0o700)


def test_a_queued_purge_stamped_with_no_zone_is_judged_never_a_traceback() -> None:
    """P112's reviewer: a naive enqueued_at against a "...Z" first run raised TypeError through status."""
    sel = governance.PurgeSelector(source_id="source", stable_id="contoso-1")
    q = governance.QueuedPurge(sel, governance.PurgeReason.UPSTREAM_DELETED, "2026-01-01T00:00:00")
    assert governance._queued_before(q, "2026-02-01T00:00:00Z") is True
    assert governance._queued_before(q, "2025-12-01T00:00:00Z") is False


def test_a_hold_list_of_the_wrong_shape_invites_no_purge_and_never_crashes_the_loop(
    initialised: Config,
) -> None:
    """P131's reviewer: the loop read holds.json for every queued purge, and a hold list of the wrong shape
    (valid JSON) raised out of next_step; it is a hold list that cannot be read, so no purge is invited."""
    _synced(initialised)
    root = expand(initialised.state_paths.root)
    sel = governance.PurgeSelector.parse("docs=mirror/source/README.txt.md", source_id=None)
    assert governance.enqueue_purge(root, sel, governance.PurgeReason.DLP_REMEDIATION)
    holds = governance._holds_file(root)
    holds.write_text("[]\n", encoding="utf-8")
    assert governance.hold_list_unread(root)
    step = loop.next_step(initialised)
    assert not [w for w in step.waits if "purge" in w], step.waits


def test_the_unjudged_words_over_a_side_that_is_not_a_file_name_the_files_line(initialised: Config) -> None:
    """P24's reviewer: over a readable manifest whose -wal is a folder the note named a state_dir.manifest
    line; status FAILs it under state_dir.files."""
    _synced(initialised)
    db = expand(initialised.state_paths.db)
    wal = db.with_name(db.name + "-wal")
    wal.unlink(missing_ok=True)
    wal.mkdir()
    assert governance._unjudged_check(db) == "state_dir.files"


def _manifest_files(db: Path) -> dict[str, tuple[str, int, int]]:
    """Each file at and beside the manifest ``db`` (its -wal, its -shm, a ``.pre-v`` copy) by name: its sha256
    (``folder`` for a folder), mode and mtime_ns."""
    return {
        p.name: (
            "folder" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest(),
            stat.S_IMODE(p.lstat().st_mode),
            p.lstat().st_mtime_ns,
        )
        for p in sorted(db.parent.glob(db.name + "*"))
    }


def _older_build(db: Path, key: str) -> None:
    """``db`` as an older build leaves it: a rollback journal, ``key`` at 0, mode 0644."""
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("UPDATE meta SET value = '0' WHERE key = ?", (key,))
    conn.commit()
    conn.close()
    db.chmod(0o644)


def _read_only_reads(config: Config) -> tuple[list[str], list[str], list[tuple[str, bool, str]]]:
    """Status's lines (the setup report's), the loop's step and doctor's manifest checks, all inside
    ``manifest.read_only_reads``, as the setup report's hooks run them."""
    with manifest_mod.read_only_reads():
        status = cli._status_lines(config, checks_beside=False)
        step = loop.next_step(config, count_queue=False).lines()
        checks = [
            *doctor._check_shared_content(config),
            *doctor._check_vanished_sources(config),
            *cli._skill_check(config),
        ]
    return status, step, [(r.name, r.ok, r.detail) for r in checks]


def _loop_line_of(config: Config) -> str:
    """The Summary's Loop line of a setup report built with the CLI's own hooks (B13 round 32 C638)."""
    text, _red = setup_report.build_report(config.config_path, hooks=cli._report_hooks())
    return next(ln for ln in text.splitlines() if ln.startswith("- Loop: "))


def test_status_the_loop_and_doctor_under_read_only_reads_write_nothing_beside_the_manifest_c560(
    initialised: Config, tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C560 (ruling 52): ruling 36 held only for the report's own queue split: its status hook
    (``_status_lines``, its queue split and held read), the loop's step and doctor's manifest checks opened a
    read-write ``Manifest``, so one report run migrated an older build's manifest, chmodded it 0600, switched
    it to WAL, cleared its cache index and left a ``.pre-v1`` copy. Under ``manifest.read_only_reads`` each
    leaves every manifest file byte for byte, mode and mtime, and leaves no copy folder: over an older
    manifest schema it says the schema note where it read nothing (the runs, the loop's step, the checks, the
    queued purge), over an older converter key schema, a WAL manifest with no -wal and one no run is recorded
    in, it reads as before."""
    other = tmp_path / "contoso-share"
    shutil.copytree(local_source_dir, other)
    cfg = str(initialised.config_path)
    assert cli.main(["add-source", str(other), "--config", cfg]) == cli.EXIT_OK
    _synced(initialised)
    config = load_config(initialised.config_path)
    db = expand(config.state_paths.db)
    root = expand(config.state_paths.root)
    sid = config.sources[0].id
    selector = governance.PurgeSelector(source_id=sid, stable_id="contoso-gone-1")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.UPSTREAM_DELETED)
    capsys.readouterr()

    def unchanged() -> tuple[list[str], list[str], list[tuple[str, bool, str]]]:
        before = _manifest_files(db)
        said = _read_only_reads(config)
        assert _manifest_files(db) == before, said
        assert not list(root.glob(manifest_mod.RO_COPY_PREFIX + "*"))
        return said

    status, step, checks = unchanged()  # a WAL manifest with no -wal, closed clean
    assert sorted(_manifest_files(db)) == ["manifest.sqlite"]
    assert any(ln.startswith("last runs: 1 ") for ln in status), status
    _older_build(db, "key_schema_version")  # its open only clears the cache index: read as it is
    status, step, checks = unchanged()
    assert any(ln.startswith("last runs: 1 ") for ln in status), status
    _older_build(db, "manifest_schema_version")
    status, step, checks = unchanged()
    assert f"last runs: {manifest_mod.SCHEMA_READ_NOTE}" in status, status
    assert any(governance.schema_purges(1) in ln for ln in status), status
    assert step[0] == (
        "NEXT: agentsync's state file is not yet at the schema this build reads (an upgrade the next sync "
        f"finishes): run `{loop.BIN} sync`"
    ), step
    # an [info] line, never [ok] over a manifest it did not read (B13 round 32 C642)
    assert ("config.vanished_sources", False, manifest_mod.SCHEMA_READ_NOTE) in checks, checks
    assert ("sources.shared_content", False, manifest_mod.SCHEMA_READ_NOTE) in checks, checks
    # the report's Loop line quotes status's read note when status printed no unread words (B13 round 32 C638)
    assert f"- Loop: not read: status says {manifest_mod.SCHEMA_READ_NOTE}; NEXT: " in _loop_line_of(config)
    assert not list(db.parent.glob(db.name + ".pre-v*"))
    # outside the context nothing changed: the next open migrates it, as before (the variable does not leak)
    Manifest(db).close()
    assert [p.name for p in db.parent.glob(db.name + ".pre-v*")] == [
        f"{db.name}.pre-v{MANIFEST_SCHEMA_VERSION}"
    ]
    assert stat.S_IMODE(db.stat().st_mode) == 0o600
    # a manifest no run is recorded in (a new start: heartbeat.json aside too)
    for leftover in db.parent.glob(db.name + "*"):
        leftover.unlink()
    expand(config.state_paths.heartbeat).unlink()
    Manifest(db).close()
    status, step, checks = unchanged()
    assert "last runs: none" in status, status


def test_a_manifest_busy_under_read_only_reads_reads_as_busy_and_a_newer_one_still_fails_c560(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """C560: a manifest that changed under every read (a sync writing it) says the busy note in place of the
    runs and the loop's step; a manifest a newer build wrote is still refused under
    ``manifest.read_only_reads``: the setup report's Doctor hook prints what it prints outside it, and the
    loop read's error (the report's ``state_error``) is the same ManifestSchemaError, never a note."""
    _synced(initialised)
    db = expand(initialised.state_paths.db)
    capsys.readouterr()

    def busy(path: Path, timeout: float, **_: object) -> sqlite3.Connection:
        raise manifest_mod.ManifestBusyError(f"{path} changed under every read")

    with monkeypatch.context() as patch:
        patch.setattr(manifest_mod, "read_only_snapshot", busy)
        status, step, checks = _read_only_reads(initialised)
        loop_line = _loop_line_of(initialised)
    assert f"last runs: {manifest_mod.BUSY_READ_NOTE}" in status, status
    assert f"- Loop: not read: status says {manifest_mod.BUSY_READ_NOTE}; NEXT: " in loop_line  # C638
    assert ("config.vanished_sources", False, manifest_mod.BUSY_READ_NOTE) in checks, checks  # C642
    assert step[0].startswith("NEXT: agentsync's state file changed while it was read"), step
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'manifest_schema_version'", (MANIFEST_SCHEMA_VERSION + 1,)
    )
    conn.commit()
    conn.close()
    hooks = cli._report_hooks()
    assert hooks.doctor is not None
    outside = hooks.doctor(initialised)
    assert isinstance(hooks.state_error(), ManifestSchemaError)
    with manifest_mod.read_only_reads():
        inside = hooks.doctor(initialised)
    # the loop read's error, which the report files under the state file, is the same refusal, never a note
    assert isinstance(hooks.state_error(), ManifestSchemaError), hooks.state_error()

    def aged(lines: list[str]) -> list[str]:
        # the heartbeat's age can tick a second between the two runs, and the free space moves with any other
        # writer on the disk
        lines = [re.sub(r"\(\d+s ago", "(Ns ago", ln) for ln in lines]
        return [re.sub(r"— [\d.]+ GiB free", "— N GiB free", ln) for ln in lines]

    assert aged(inside) == aged(outside)
    assert not any(manifest_mod.SCHEMA_READ_NOTE in ln for ln in inside), inside


@pytest.mark.parametrize(
    "state", ["a folder at the -wal", "a folder at the -journal", "a -wal at 0000", "a state folder at 0500"]
)
def test_status_says_the_same_state_and_next_under_read_only_reads_over_a_side_it_cannot_use_c560(
    initialised: Config, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    """C560's review: under ``manifest.read_only_reads`` (the setup report's status hook) a side the
    read-write open refuses raised an OSError of its own, so status lost the state_dir.files pointer (a folder
    at the -wal), printed no NEXT at all (a folder at the -journal) or other words (a -wal at 0000, a state
    folder it cannot write with -wal frames, "Input/output error"). Its "cannot read the state" line and its
    NEXT read the same inside the context as outside it."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    wal, journal = (db.with_name(db.name + s) for s in ("-wal", "-journal"))
    if state.endswith("-wal"):
        wal.unlink(missing_ok=True)
        wal.mkdir()
    elif state.endswith("-journal"):
        journal.mkdir()
    else:
        writer = sqlite3.connect(db)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO meta VALUES ('contoso', '1')")
        writer.commit()
        frames = wal.read_bytes()
        writer.close()  # its checkpoint removes the -wal: put the frames back
        wal.write_bytes(frames)
        if "0000" in state:
            wal.chmod(0)
        else:
            db.parent.chmod(0o500)
    capsys.readouterr()

    def said() -> list[str]:
        _rc, out = _status(cfg, capsys)
        return [ln for ln in out if ln.startswith(("NEXT: ", "status: cannot read the state"))]

    try:
        outside = said()
        with manifest_mod.read_only_reads():
            inside = said()
    finally:
        db.parent.chmod(0o700)
        if wal.is_file():
            wal.chmod(0o600)
    assert [ln for ln in outside if ln.startswith("NEXT: ")], outside
    assert [ln for ln in outside if ln.startswith("status: cannot read the state")], outside
    assert inside == outside


def test_the_report_hooks_leave_a_clean_wal_manifest_without_a_wal_or_shm_c526(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C526: after a sync the state folder held manifest.sqlite alone, and one setup report left
    an empty -wal and a 32 KB -shm beside it: doctor's damage probe, the report's last manifest open, read it
    with a plain ``mode=ro``. The setup report's Doctor, Status and Loop hooks, under
    ``manifest.read_only_reads``, and a status run leave the manifest alone and make neither side."""
    cfg = _synced(initialised)
    db = expand(initialised.state_paths.db)
    capsys.readouterr()
    assert sorted(_manifest_files(db)) == ["manifest.sqlite"]
    before = _manifest_files(db)
    hooks = cli._report_hooks()
    assert hooks.doctor is not None and hooks.status is not None and hooks.loop_next is not None
    with manifest_mod.read_only_reads():
        hooks.doctor(initialised)
        hooks.status(initialised)
        hooks.loop_next(initialised)
    assert _manifest_files(db) == before
    cli.main(["status", "--config", cfg])
    capsys.readouterr()
    assert sorted(_manifest_files(db)) == ["manifest.sqlite"]


def _hung_doctor_checks(monkeypatch: pytest.MonkeyPatch, ran: list[str]) -> None:
    """doctor._CHECKS as git, whose program outlives any report, then a healthy pandoc (B13 round 35 C952)."""

    def hung(_config: Config) -> list[doctor.CheckResult]:
        ran.append("git")
        doctor._run(["/bin/sleep", "600"], timeout=120)
        return []

    def healthy(_config: Config) -> list[doctor.CheckResult]:
        ran.append("pandoc")
        return [doctor.CheckResult("pandoc", True, "fine", doctor.Severity.INFO)]

    monkeypatch.setattr(doctor, "_CHECKS", (("git", hung), ("pandoc", healthy)))


def _wait_for_report_threads() -> None:
    """Wait (bounded) for every abandoned report call's thread to end."""
    for _ in range(300):
        if not [t for t in threading.enumerate() if t.name == "setup-report"]:
            return
        time.sleep(0.1)


def test_a_cut_off_doctor_names_the_check_it_was_in_and_runs_no_later_one_c952(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 35 C952, C978, C921 and C925 (ruling 105), through the real cli._report_hooks(): the report
    gave up on a doctor whose git hung, and the abandoned doctor ran on to pandoc and named it, so a healthy
    check was called slow or hung. A late _read_cut_off makes the race deterministic: the doctor stops at the
    call's deadline, still naming git, and pandoc never runs."""
    ran: list[str] = []
    _hung_doctor_checks(monkeypatch, ran)
    monkeypatch.setattr(setup_report, "_DOCTOR_GRACE_S", 2.0)
    real = setup_report._read_cut_off

    def late(r: setup_report._Run) -> None:
        time.sleep(1.0)
        real(r)

    monkeypatch.setattr(setup_report, "_read_cut_off", late)
    r = setup_report._Run(initialised.config_path, cli._report_hooks(), budget_s=2.0)
    lines = setup_report._doctor(r)
    _wait_for_report_threads()
    assert lines and lines[0].startswith("Cut off: the doctor call did not finish within "), lines
    assert r.facts.doctor_cut_off_at == "git", r.facts.doctor_cut_off_at
    assert ran == ["git"], ran
    assert "within 0s" not in " ".join(lines)
    assert not deadline._LIVE_CHILDREN
    capsys.readouterr()


def test_a_cut_off_doctor_hands_the_loop_line_no_fail_doctor_did_not_print_c953(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 35 C953 (ruling 105): the abandoned doctor ran on past the cut, wrote its FAIL steps into the
    hooks' fixes, and the report's Loop line then named a [FAIL] line Doctor never printed. A doctor past the
    deadline stops before `fixes[:]`, in run_checks, in _extra_checks and after _status_checks, so the Loop
    NEXT keeps the loop's own step. The cut lands in the last extra check too."""
    ran: list[str] = []
    _hung_doctor_checks(monkeypatch, ran)
    monkeypatch.setattr(doctor, "_CHECKS", doctor._CHECKS[:1])  # git alone: the cut comes after run_checks

    def hung_install(_config: Config) -> list[doctor.CheckResult]:
        ran.append("install.commit")
        doctor._run(["/bin/sleep", "600"], timeout=120)
        return []

    for hang_in in ("git", "install.commit"):
        ran.clear()
        if hang_in == "install.commit":
            monkeypatch.setattr(doctor, "_CHECKS", ())
            monkeypatch.setattr(cli, "_install_check", hung_install)
        monkeypatch.setattr(setup_report, "_DOCTOR_GRACE_S", 2.0)
        hooks = cli._report_hooks()
        r = setup_report._Run(initialised.config_path, hooks, budget_s=2.0)
        lines = setup_report._doctor(r)
        _wait_for_report_threads()
        assert lines and lines[0].startswith("Cut off: "), (hang_in, lines)
        assert r.facts.doctor_cut_off_at == hang_in, (hang_in, r.facts.doctor_cut_off_at)
        assert hooks.loop_next is not None
        step = hooks.loop_next(initialised)
        words = step.step if isinstance(step, loop.NextStep) else " ".join(step)
        assert "check failed" not in words and "[FAIL]" not in words, (hang_in, words)
    capsys.readouterr()


@pytest.mark.parametrize("held_in", ["_fail_steps", "_state_stop_first"])
def test_an_abandoned_doctor_publishes_no_fix_after_the_report_gave_up_c1030(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], held_in: str
) -> None:
    """B13 round 36 C1030 (ruling 117): C953's deadline check ran before the hook's post-processing, so a
    doctor the report cut while it worked out its fixes still handed them to the Loop line, which then named a
    [FAIL] line Doctor never printed. The fixes and the first stop are published together under one lock, and
    ReportHooks.doctor_abandoned, which the report calls when it cuts the call, drops them and every later
    publish, so loop_next keeps the loop's own step; the cut lands while either is being worked out."""
    _synced(initialised)
    entered, go = threading.Event(), threading.Event()

    def one_fail(_results: object) -> list[str]:
        return ["the person runs the Contoso fix"]

    monkeypatch.setattr(cli, "_fail_steps", one_fail)
    real = getattr(cli, held_in)

    def held(*a: object, **kw: object) -> object:
        entered.set()
        assert go.wait(30)
        return real(*a, **kw)

    monkeypatch.setattr(cli, held_in, held)
    for abandon in (False, True):
        entered.clear()
        go.clear()
        hooks = cli._report_hooks()
        assert hooks.doctor is not None and hooks.loop_next is not None
        assert hooks.doctor_abandoned is not None
        worker = threading.Thread(target=hooks.doctor, args=(initialised,), daemon=True)
        worker.start()
        assert entered.wait(60)
        if abandon:
            hooks.doctor_abandoned()
        go.set()
        worker.join(60)
        assert not worker.is_alive()
        step = hooks.loop_next(initialised)
        words = step.step if isinstance(step, loop.NextStep) else " ".join(step)
        assert ("Contoso fix" in words) != abandon, (abandon, words)
    capsys.readouterr()


def test_a_lost_sourceless_id_purge_needs_the_release_of_a_hold_on_the_source_its_id_reaches_c980(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 35 C980 (C874's step 3, promotion only): a lost sourceless `id=` purge named a hold on the
    source its id resolves to only as one a --dry-run may meet, though that hold refuses the purge for
    certain. The id resolved read-only promotes that hold to the release words; a hold on another source stays
    conditional and the purge runs past it; a manifest that cannot be read keeps the conditional words."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    assert governance.enqueue_purge(
        root, governance.PurgeSelector(stable_id=sid), governance.PurgeReason.ERASURE_REQUEST
    )
    queue = governance._queue_file(root)
    queue.rename(queue.with_suffix(".kept"))
    other = ["hold", "other-source", "--reason", "matter 9", "--owner", "Ada", "--config", cfg]
    assert cli.main(other) == cli.EXIT_OK
    lost = governance.queue_lost(root)
    assert lost is not None, lost
    assert "once the records owner decides to release " not in lost.fix, lost.fix
    assert "which the hold on source 'other-source' refuses only if it reaches that source" in lost.fix, (
        lost.fix
    )
    db = root / "manifest.sqlite"
    db.chmod(0o000)
    try:
        unread = governance.queue_lost(root)
    finally:
        db.chmod(0o600)
    assert unread is not None and "once the records owner decides to release " not in unread.fix, unread.fix
    mine = ["hold", "source", "--reason", "matter 9", "--owner", "Ada", "--config", cfg]
    assert cli.main(mine) == cli.EXIT_OK
    lost = governance.queue_lost(root)
    assert lost is not None
    assert "once the records owner decides to release the hold on source 'source' (" in lost.fix, lost.fix
    assert "the hold on source 'other-source' refuses only if it reaches that source" in lost.fix, lost.fix
    named = ["purge", f"id={sid}", "--reason", "erasure-request", "--config", cfg]
    assert cli.main([*named, "--dry-run"]) == cli.EXIT_FAILED  # the promoted hold really refuses it
    release = ["hold", "source", "--release", "--owner", "Ada", "--config", cfg]
    assert cli.main(release) == cli.EXIT_OK
    assert cli.main([*named, "--dry-run"]) == cli.EXIT_OK  # the hold on another source does not
    capsys.readouterr()


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_the_stop_named_beside_a_sync_is_the_one_it_meets_first_c933(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 35 C933 (ruling 109): with governance/ and purge-record.json both refused, the wait and the
    heartbeat named governance.suppressed, the record's, while the sync stopped on the folder first, so the
    fix they pointed at left the sync stopped. _sync_stopped_on reads in the sync's order: the lock, then the
    suppression list (a refused governance/ names governance.hold there), then the record; a missing
    governance/ is no stop."""
    cfg = str(initialised.config_path)
    _synced(initialised)
    root = expand(initialised.state_paths.root)
    gov = governance.governance_dir(root)
    if not gov.exists():
        assert loop._sync_stopped_on(initialised) is None  # a plain install: no governance/ is no stop
        gov.mkdir(mode=0o700)
    record = governance.purge_record_file(root)
    record.write_text('{"purges": []}\n', encoding="utf-8")
    lock = expand(initialised.state_paths.lock)
    lock.touch()
    record.chmod(0o000)
    lock.chmod(0o000)
    try:
        assert loop._sync_stopped_on(initialised) == "lock"  # the lock first, as the acquire meets it
        lock.chmod(0o600)
        gov.chmod(0o000)
        assert loop._sync_stopped_on(initialised) == "governance.hold"
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        gov.chmod(0o700)
        assert loop._sync_stopped_on(initialised) == "governance.suppressed"
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
        record.chmod(0o600)
        assert loop._sync_stopped_on(initialised) is None
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_OK
    finally:
        gov.chmod(0o700)
        record.chmod(0o600)
        lock.chmod(0o600)
    capsys.readouterr()


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
@pytest.mark.parametrize("shut", ["governance", "lock", "suppressed"])
def test_curate_beside_a_sync_stop_points_at_status_not_a_sync_c957(
    initialised: Config, capsys: pytest.CaptureFixture[str], shut: str
) -> None:
    """B13 round 35 C957 (ruling 109): curate under a refused governance folder printed nothing of it and its
    NEXT sent the reader to `agentsync sync`, which refuses. With a stop the sync's guard meets, curate's NEXT
    names that stop's [FAIL] line and sends the reader to status, whose NEXT gives its fix."""
    cfg = str(initialised.config_path)
    _synced(initialised)
    root = expand(initialised.state_paths.root)
    gov = governance.governance_dir(root)
    gov.mkdir(mode=0o700, exist_ok=True)
    target = {
        "governance": gov,
        "lock": expand(initialised.state_paths.lock),
        "suppressed": gov / "suppressed.json",
    }[shut]
    if shut == "suppressed":
        target.write_text(
            '{"version": 1, "globs": [], "stable_ids": [], "path_hashes": []}\n', encoding="utf-8"
        )
    elif shut == "lock":
        target.touch()
    stop = {"governance": "governance.hold", "lock": "lock", "suppressed": "governance.suppressed"}[shut]
    capsys.readouterr()
    target.chmod(0o000)
    try:
        assert loop._sync_stopped_on(initialised) == stop
        rc = cli.main(["curate", "--config", cfg])
        out = capsys.readouterr().out
    finally:
        target.chmod(0o700 if shut == "governance" else 0o600)
    (nxt,) = [ln for ln in out.splitlines() if ln.startswith("NEXT: ")]
    assert nxt == f"NEXT: {cli.curate_stop_fix(stop)}", out
    assert f"the {stop} [FAIL] line is fixed: run `{loop.BIN} status`" in nxt and "sync`" not in nxt, nxt
    assert rc == cli.EXIT_OK, out


def _unresolved_fail_pointers(lines: list[str]) -> list[str]:
    """Each `the <check> [FAIL] line` (or `lines`) a reader's output names with no `[FAIL] <check>` line of
    its own (B13 round 35 ruling 109: a pointer names only a line its reader prints)."""
    printed = {m.group(1) for ln in lines if (m := re.match(r"\[FAIL\] (\S+)", ln))}
    named: set[str] = set()
    for ln in lines:
        for m in re.finditer(r"the ((?:[\w.<>-]+(?:, | and )?)+) \[FAIL\] lines?", ln):
            named.update(n for n in re.split(r", | and ", m.group(1)) if n)
    return sorted(named - printed)


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-000 folder")
def test_a_refused_governance_table_beside_a_shut_folder_prints_the_line_its_pointers_name_c958(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 35 C958 (ruling 109): a [governance] that did not load printed governance.config's FAIL
    alone, so beside a shut governance folder status's NEXT and lines pointed at a governance.hold [FAIL] line
    it never printed. It prints the state's own not-ok governance lines over a default table too, never
    remote, compaction or time_machine, which judge the table; the NEXT goes to the folder's chmod first."""
    cfg = _synced(initialised)
    path = Path(cfg)
    path.write_text(path.read_text(encoding="utf-8") + '\n[governance]\nhold = "yes"\n', encoding="utf-8")
    root = expand(initialised.state_paths.root)
    gov = governance.governance_dir(root)
    gov.mkdir(mode=0o700, exist_ok=True)
    capsys.readouterr()
    gov.chmod(0o000)
    try:
        rc, out = _status(cfg, capsys)
    finally:
        gov.chmod(0o700)
    assert rc == cli.EXIT_FAILED
    assert [ln for ln in out if ln.startswith("[FAIL] governance.config ")], out
    assert [ln for ln in out if ln.startswith("[FAIL] governance.hold ")], out
    for judged in ("governance.remote", "governance.compaction", "governance.time_machine"):
        assert not [ln for ln in out if judged in ln.split(" — ")[0]], (judged, out)
    assert _unresolved_fail_pointers(out) == [], out
    (nxt,) = [ln for ln in out if ln.startswith("NEXT: ")]
    assert "chmod 700" in nxt or "governance.hold" in nxt, nxt


@pytest.mark.parametrize("hint_off", [False, True])
def test_a_refused_governance_table_invites_no_purge_run_c1026(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, hint_off: bool
) -> None:
    """B13 round 36 C1026 (ruling 116): under a [governance] that did not load, status judged a queued purge
    over a default table that knows no hold, and its warn, WAITING ON YOU and `queued purges:` lines invited a
    `purge --queue` that exits 78 on that same table. The count stays as an [info] line with no fix and no
    held split, and no line names `purge --queue` as a step."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    path = Path(cfg)
    path.write_text(path.read_text(encoding="utf-8") + "\n[governance]\nhold = true\n", encoding="utf-8")
    if hint_off:
        monkeypatch.setenv(loop.NO_NEXT_HINT_ENV, "1")
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert [ln for ln in out if ln.startswith("[FAIL] governance.config ")], out
    (info,) = [ln for ln in out if ln.startswith("[info] governance.purge_queue ")]
    assert info.startswith("[info] governance.purge_queue — 1 purge request queued (1 erasure-request"), info
    assert info.endswith(f"; {cli._QUEUE_NOT_JUDGED}"), info
    assert "(fix: " not in info and "hold" not in info, info
    assert not [ln for ln in out if ln.startswith("[warn] governance.purge_queue ")], out
    summary = [ln for ln in out if ln.startswith("queued purges")]
    want = [] if hint_off else [f"queued purges: 1 ({cli._SUMMARY_NOT_JUDGED})"]
    assert summary == want, out
    assert not [ln for ln in out if "purge --queue" in ln], out
    assert _unresolved_fail_pointers(out) == [], out
    # the queue file lost it: the lost-queue FAIL keeps its detail, its redo refused too, so its fix is
    # governance.config's, never a hand purge judged over no hold
    governance._queue_file(root).write_text('{"queue": []}\n', encoding="utf-8")
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (lost,) = [ln for ln in out if ln.startswith("[FAIL] governance.purge_queue ")]
    assert " no longer holds " in lost and lost.endswith(f"(fix: {cli.GOVERNANCE_FIX})"), lost
    assert not [ln for ln in out if "purge --queue" in ln or "purge id=" in ln], out


def test_a_state_hold_is_named_while_governance_does_not_load_c1247(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 37 C1247 (ruling 124): under a [governance] that did not load, a hold the state lists was an
    [ok] row the refused table's filter dropped, so status said nothing of a hold in force. It is named as an
    [info] line opening _HOLD_NOT_JUDGED (round 38 C1443: ending it, the report's cut took the clause as the
    reason and owner, with the time), with no fix and no [ok] line, every pointer resolved; with the table
    restored the [ok] line comes back."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    governance.set_hold(root, "all", reason="made-up litigation hold", owner="Contoso Legal")
    path = Path(cfg)
    table = path.read_text(encoding="utf-8")
    path.write_text(table + "\n[governance]\nhold = true\n", encoding="utf-8")  # refused: no hold_reason
    with pytest.raises(AgentSyncError):
        governance.load_governance(path)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert [ln for ln in out if ln.startswith("[FAIL] governance.config ")], out
    (held,) = [ln for ln in out if ln.startswith("[info] governance.hold ")]
    # B13 round 38 C1443: the clause first, the hold's own words ending the line, as both reports' cuts read
    want = f"{cli._HOLD_NOT_JUDGED}; hold all (state): made-up litigation hold"
    assert held.split(" — ", 1)[1].startswith(want) and "(fix: " not in held, held
    cut = setup_report._cut_holds(held)
    assert cut.startswith("[info] governance.hold ") and "(fix: " not in cut, cut
    assert cut.split(" — ", 1)[1].startswith(f"{cli._HOLD_NOT_JUDGED}; hold all (state) since "), cut
    assert cut.endswith(": reason and owner not shown"), cut
    assert "litigation" not in cut and "Contoso Legal" not in cut, cut
    assert not [ln for ln in out if ln.startswith("[ok  ] governance.hold")], out
    assert _unresolved_fail_pointers(out) == [], out
    path.write_text(table, encoding="utf-8")
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    (ok,) = [ln for ln in out if ln.startswith("[ok  ] governance.hold ")]
    assert ok.split(" — ", 1)[1].startswith("hold all (state): made-up litigation hold"), ok
    assert not [ln for ln in out if ln.startswith("[info] governance.hold ")], out


def test_a_remote_prefix_that_does_not_parse_is_governance_configs_fail_c1261(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 37 C1261 (ruling 124): a remote_url_prefixes entry with a port that is not a number raised
    ValueError out of parse_governance, so status printed `governance — check crashed` and no
    governance.config line, while C1026's `see governance.config` pointed at it. It is a ConfigError now: the
    FAIL prints, no check crashes, and every `see governance.config` names a printed line."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    path = Path(cfg)
    bad = '\n[governance]\nremote_url_prefixes = ["https://dev.azure.com:abc/contoso/"]\n'
    path.write_text(path.read_text(encoding="utf-8") + bad, encoding="utf-8")
    with pytest.raises(ConfigError, match="is not a remote URL"):
        governance.load_governance(path)
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert [ln for ln in out if ln.startswith("[FAIL] governance.config ")], out
    assert not [ln for ln in out if "check crashed" in ln or "ValueError" in ln], out
    printed = {m.group(1) for ln in out if (m := re.match(r"\[\w+ *\] (\S+)", ln))}
    named = {m.group(1) for ln in out for m in re.finditer(r"see (governance\.\w+)", ln)}
    assert named and named <= printed, (named, printed, out)
    assert _unresolved_fail_pointers(out) == [], out


@pytest.mark.parametrize(
    "prefix",
    [
        "https://ada:s3cret@git.contoso.com:abc/x",  # a port that is not a number
        "https://ada:s3cret@git.contoso\uff0fcom/x",  # urllib's NFKC error quotes the whole netloc
        "https://ada:s3cret@/x",  # a userinfo with no host: the old message printed the raw prefix
    ],
)
def test_a_remote_prefix_that_does_not_parse_never_prints_its_password_c1261(
    initialised: Config, capsys: pytest.CaptureFixture[str], prefix: str
) -> None:
    """B13 round 37 C1261 (ruling 124, makes worse True): the refusal names the prefix through _redact_url,
    and never quotes urllib's ValueError, whose NFKC text carries the netloc, so no password prints in the
    ConfigError, status or sync."""
    cfg = _synced(initialised)
    path = Path(cfg)
    table = f'\n[governance]\nremote_url_prefixes = ["{prefix}"]\n'
    path.write_text(path.read_text(encoding="utf-8") + table, encoding="utf-8")
    with pytest.raises(ConfigError) as raised:
        governance.load_governance(path)
    assert "s3cret" not in str(raised.value) and "***@" in str(raised.value), raised.value
    capsys.readouterr()
    _rc, out = _status(cfg, capsys)
    assert [ln for ln in out if ln.startswith("[FAIL] governance.config ")], out
    assert not [ln for ln in out if "s3cret" in ln], out
    capsys.readouterr()
    assert cli.main(["sync", "--config", cfg]) == cli.EXIT_CONFIG
    said = capsys.readouterr()
    assert "s3cret" not in said.out + said.err, said


def test_the_reports_purge_warn_names_no_waiting_on_you_line_it_does_not_hold_c903(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 35 C903 (amending ruling 84): with install.sh's hint off, Doctor's governance.purge_queue
    warn in the setup report said `yours: see WAITING ON YOU`, a line the report never holds, and with the
    Loop line not read nothing named it at all. The report's hook swaps in one note pointing at the Summary's
    Loop line and at status for a Loop line that says not read; status under install.sh keeps its own note."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    sid = _stable_id(initialised, "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(root, selector, governance.PurgeReason.ERASURE_REQUEST)
    monkeypatch.setenv(loop.NO_NEXT_HINT_ENV, "1")
    capsys.readouterr()
    hooks = cli._report_hooks()
    assert hooks.doctor is not None
    lines = hooks.doctor(initialised)
    (warn,) = [ln for ln in lines if ln.startswith("[warn] governance.purge_queue ")]
    assert warn.endswith(f"({cli._PURGE_YOURS_REPORT_NOTE})"), warn
    assert "(yours: see WAITING ON YOU)" not in warn, warn
    assert f"if that line says not read, {loop.BIN} status says" in warn, warn
    _rc, out = _status(cfg, capsys)
    (kept,) = [ln for ln in out if ln.startswith("[warn] governance.purge_queue ")]
    assert kept.endswith(f"({cli._PURGE_YOURS_NOTE})"), kept


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a folder of any mode")
@pytest.mark.parametrize("shut", ["folder-0000", "folder-0600", "suppressed-0000"])
def test_a_sync_stopped_by_the_governance_folder_records_the_folder_not_a_file_c935(
    initialised: Config, capsys: pytest.CaptureFixture[str], shut: str
) -> None:
    """B13 round 35 C935: a sync stopped by a governance folder this account cannot search recorded
    `file=governance`, so after the folder's chmod the report said `a governance file`. The writer judges it
    while the folder is still shut and records `file=governance-folder`; a file in a searchable folder keeps
    `file=governance`."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    gov = governance.governance_dir(root)
    gov.mkdir(mode=0o700, exist_ok=True)
    listed = gov / "suppressed.json"
    listed.write_text('{"version": 1, "globs": [], "stable_ids": [], "path_hashes": []}\n', encoding="utf-8")
    stops = setup_report.default_setup_log().parent / cli.SYNC_STOPS_LOG
    stops.parent.mkdir(parents=True, exist_ok=True)
    target, mode = (listed, 0o000) if shut == "suppressed-0000" else (gov, int(shut[-4:], 8))
    capsys.readouterr()
    target.chmod(mode)
    try:
        assert cli.main(["sync", "--config", cfg]) == cli.EXIT_FAILED
    finally:
        target.chmod(0o600 if target == listed else 0o700)
    capsys.readouterr()
    (line,) = stops.read_text(encoding="utf-8").splitlines()
    role = "governance" if shut == "suppressed-0000" else "governance-folder"
    assert re.fullmatch(rf"\S+ sync-stop file={role} rc=1 owner=agent kind=refused", line), line


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_status_names_the_agents_chmod_before_the_persons_fail_beside_it_c911(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 35 C911 (rehearsal state TRAIL0): a run purge's suppression list moved aside and the audit
    trail at 0000. install.sh's NEXT named the chmod first (C808), but `agentsync status` led with the
    person's governance.suppressed line as not a step for the agent, so an agent following status skipped a
    chmod of its own. Status names the chmod first and the person's line after it, never `not a step for the
    agent`; after the chmod the person's NEXT comes back."""
    cfg = _synced(initialised)
    root = expand(initialised.state_paths.root)
    purge = ["purge", "path=projects/sample.txt", "--reason", "erasure-request", "--config", cfg]
    assert cli.main(purge) == cli.EXIT_OK
    gov = governance.governance_dir(root)
    (gov / "suppressed.json").rename(gov / "suppressed.json.kept")
    audit = gov / "audit.jsonl"
    capsys.readouterr()
    audit.chmod(0o000)
    try:
        rc, out = _status(cfg, capsys)
    finally:
        audit.chmod(0o600)
    assert rc == cli.EXIT_FAILED
    assert [ln for ln in out if ln.startswith("[FAIL] governance.audit ")], out
    assert [ln for ln in out if ln.startswith("[FAIL] governance.suppressed ")], out
    nxt = out[0]
    assert nxt == (
        "NEXT: the governance.audit check failed: do what the fix on its [FAIL] line below says, "
        "then show the person the governance.suppressed [FAIL] line: its fix is theirs"
    ), nxt
    assert "not a step for the agent" not in nxt and "chmod" not in nxt, nxt
    _rc, after = _status(cfg, capsys)
    assert after[0].startswith("NEXT: the governance.suppressed check failed: ") and (
        "not a step for the agent" in after[0]
    ), after[0]


def test_the_chmod_goes_first_only_beside_the_persons_fails_alone_c911() -> None:
    """C911's rule, as install.sh's mixed_chmods: every blocking FAIL is the person's or a state chmod, one of
    each; a third kind of FAIL keeps today's lead."""
    person = doctor.CheckResult(
        "governance.suppressed", False, "lost", doctor.Severity.ERROR, fix="the person puts it back"
    )
    assert doctor.is_persons_fix(person.fix)
    refused = "cannot be opened: Permission denied"
    chmod = doctor.CheckResult("heartbeat", False, refused, doctor.Severity.ERROR, fix="chmod 600 ~/x")
    loose = doctor.CheckResult(
        "state_dir",
        False,
        "~/s has mode 0755; cursors and tokens need 0700",
        doctor.Severity.ERROR,
        fix="chmod 700 ~/s",
    )
    queue = doctor.CheckResult(
        "governance.purge_queue", False, refused, doctor.Severity.ERROR, fix="chmod 600 ~/q"
    )
    other = doctor.CheckResult(
        "skill", False, "stale", doctor.Severity.ERROR, fix="~/.local/bin/agentsync sync"
    )
    assert cli._chmod_beside_persons([person, chmod]) is chmod
    assert cli._chmod_beside_persons([queue, person]) is queue
    assert cli._chmod_beside_persons([person, chmod, other]) is None
    assert cli._chmod_beside_persons([person]) is None
    assert cli._chmod_beside_persons([person, loose]) is None  # a loose mode the sync reads past (C177)
    assert cli._chmod_beside_persons([chmod]) is None


_SPLITLINES_BREAKS = ("\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
"""Every code point ``str.splitlines()`` ends a line at besides ``\\n`` (B13 round 38 C1431, ruling 126)."""


@pytest.mark.parametrize("brk", _SPLITLINES_BREAKS, ids=[f"U+{ord(c):04X}" for c in _SPLITLINES_BREAKS])
def test_doctor_lines_split_at_a_newline_alone_through_the_real_report_hooks_c1431(
    initialised: Config,
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    brk: str,
) -> None:
    """B13 round 38 C1431 (ruling 126; privacy): the report's Doctor hook and status split doctor's text with
    ``str.splitlines()``, so a source folder ``Contoso<break>Merger Board`` that went missing printed its
    listable and volume FAILs in two pieces and ``Merger Board does not exist`` in clear on a line of its own.
    Both now split at ``\\n`` alone: each FAIL is one line ending in its fix, and no piece of the name
    prints."""
    # two doctor runs are compared below: free disk space must not move between them (C1462's race)
    monkeypatch.setattr(doctor, "_disk_free", lambda _anchor: 8 << 30)
    gone = tmp_path / f"Contoso{brk}Merger Board"
    shutil.copytree(local_source_dir, gone)
    cfg = str(initialised.config_path)
    assert cli.main(["add-source", str(gone), "--config", cfg]) == cli.EXIT_OK
    shutil.rmtree(gone)
    capsys.readouterr()
    config = load_config(initialised.config_path)
    text, _red = setup_report.build_report(initialised.config_path, hooks=cli._report_hooks())
    assert "Merger" not in text and brk not in text.replace("\r\n", "\n"), text
    doctor_part = text.split("\n## Doctor", 1)[1].split("\n## ", 1)[0]
    tagged = re.compile(r"\[FAIL\] source\.\S+\.(listable|volume) ")
    fails = [ln for ln in doctor_part.split("\n") if tagged.match(ln)]
    assert len(fails) >= 2 and all(ln.endswith(")") and "(fix: " in ln for ln in fails), fails
    joined = doctor.format_results(list(cli._status_checks(config, offline=True)))
    assert cli._report_hooks().doctor(config) == joined.split("\n")
    assert doctor.format_lines([]) == []


@pytest.mark.parametrize("brk", _SPLITLINES_BREAKS, ids=[f"U+{ord(c):04X}" for c in _SPLITLINES_BREAKS])
def test_a_check_holding_a_raw_break_is_one_line_in_status_and_the_reports_doctor_hook_c1642(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, brk: str
) -> None:
    """B13 round 39 C1642: since C1414 list-spells a missing folder's details, no real check in the C1431
    test above carries a raw break, so it passed with ``format_lines`` back on ``str.splitlines()``, leaving
    status's ``check_lines`` and the report's Doctor hook unguarded. A patched check whose detail holds the
    raw break goes through both: one line each, the name whole, ending in its fix."""
    monkeypatch.setattr(doctor, "_disk_free", lambda _anchor: 8 << 30)
    config = load_config(initialised.config_path)
    raw = doctor.CheckResult(
        "source.contoso.listable",
        False,
        f"~/Contoso{brk}Merger Board does not exist",
        doctor.Severity.ERROR,
        fix='fix path in [[source]] id = "contoso"',
    )
    real = cli._status_checks
    monkeypatch.setattr(cli, "_status_checks", lambda *a, **k: [*real(*a, **k), raw])
    lines = cli._report_hooks().doctor(config)
    fails = [ln for ln in lines if ln.startswith("[FAIL] source.contoso.listable ")]
    assert len(fails) == 1 and f"Contoso{brk}Merger Board" in fails[0] and fails[0].endswith(")"), lines
    st = cli._Status((), "", (raw,), (), ())
    assert st.check_lines() == doctor.format_results([raw]).split("\n") and len(st.check_lines()) == 1


def _attribute_doc(module: Any, name: str) -> str:
    """The docstring under a module attribute ``name = ...`` (the string statement right after it)."""
    body = ast.parse(inspect.getsource(module)).body
    for at, node in enumerate(body[:-1]):
        targets = node.targets if isinstance(node, ast.Assign) else []
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            doc = body[at + 1]
            assert isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant)
            return " ".join(str(doc.value.value).split())
    raise AssertionError(name)


def test_three_docstrings_say_what_the_code_does_c1644() -> None:
    """B13 round 39 C1644: ``_keeps_ocr_page`` said a label rule stops it, but one never withholds a
    recording, which waits and is kept under one too; ``EMPTY_FOLDER_DETAIL`` said never an inbox, but a cloud
    inbox outside a domain gets the tail (only the fix leaves an inbox out); ``_config_tail`` said every
    re-run command takes the tail, but the fixed state-stop NEXT steps name a bare ``status``."""
    keeps = " ".join((inspect.getdoc(cycle_mod._Cycle._keeps_ocr_page) or "").split())
    assert "for a recording, under a label rule too" in keeps and "Only with no label rule" not in keeps
    empty = _attribute_doc(doctor, "EMPTY_FOLDER_DETAIL")
    assert "never an inbox" not in empty and "a cloud inbox outside a domain gets this tail too" in empty
    tail = " ".join((inspect.getdoc(cli._config_tail) or "").split())
    assert "every command a handler prints" not in tail, tail
    steps = (
        "STATE_REFUSED_STEP",
        "STATE_MISPLACED_STEP",
        "STATE_MISPLACED_COMMAND_STEP",
        "HEARTBEAT_REFUSED_STEP",
    )
    for step in steps:
        assert step in tail and "--config" not in getattr(cli, step), step


@pytest.mark.parametrize("brk", _SPLITLINES_BREAKS, ids=[f"U+{ord(c):04X}" for c in _SPLITLINES_BREAKS])
def test_the_reports_evidence_damage_line_splits_at_a_newline_alone_c1431(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    brk: str,
) -> None:
    """B13 round 38 C1431 (ruling 126): _with_evidence_damage split its state_dir.manifest FAIL with
    ``str.splitlines()``, and its detail names the manifest's path, so a state folder under a folder whose
    name holds a line break code point other than ``\\n`` reached Doctor's section in two lines. It is one."""
    home = tmp_path / f"Contoso{brk}Merger Board"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))  # the state folder sits under it
    cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["add-source", str(local_source_dir), "--config", str(cfg)]) == cli.EXIT_OK
    capsys.readouterr()
    config = load_config(cfg)
    r = setup_report._Run(cfg, cli._report_hooks(), budget_s=2.0)
    r.evidence_unreadable = sqlite3.DatabaseError("file is not a database")
    lines = ["[ok  ] state_dir.files — manifest.sqlite is 0600", "[ok  ] python — 3.12"]
    got = setup_report._with_evidence_damage(r, config, lines)
    assert len(got) == len(lines) + 1, got
    (failed,) = [ln for ln in got if ln.startswith("[FAIL] state_dir.manifest ")]
    assert f"Contoso{brk}Merger Board" in failed and failed.endswith(")"), failed


def test_a_folder_named_with_del_leaves_a_sources_toml_that_loads_r39_b1(
    initialised: Config, tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 39 R39-B1 (lane RB's note; found by ruling 133's property test): the source tables wrote the
    path with ``json.dumps(..., ensure_ascii=False)``, which leaves DEL (U+007F) raw, and TOML 1.0 forbids it
    in a basic string, so ``add-source`` on a folder whose name holds one wrote a sources.toml no later
    command could load. Every TOML string agentsync writes goes through ``config.toml_string``: the file
    loads and gives the path back, and exclude-empty's list and discover's TOML take the same form."""
    folder = tmp_path / "Contoso\x7fBoard"
    shutil.copytree(local_source_dir, folder)
    cfg = str(initialised.config_path)
    assert cli.main(["add-source", str(folder), "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    text = initialised.config_path.read_text(encoding="utf-8")
    assert "\x7f" not in text and "\\u007F" in text, text
    loaded = tomllib.loads(text)
    assert canonical_source_root(folder).as_posix() in [t.get("path") for t in loaded["source"]], loaded
    config = load_config(initialised.config_path)
    (src,) = [s for s in config.sources if s.path == canonical_source_root(folder)]
    assert cli.main(["status", "--config", cfg]) in (cli.EXIT_OK, cli.EXIT_FAILED)  # it loads
    capsys.readouterr()
    glob = "/Empty\x7fFolder/"
    set_source_exclude(initialised.config_path, src.id, [glob])
    assert glob in load_config(initialised.config_path).source(src.id).exclude
    assert tomllib.loads(f"t = {inbox_source_table('inbox-2', folder).split('path = ')[1]}")["t"] == str(
        folder
    )
    assert tomllib.loads(f"g = {discover._toml_str(glob)}")["g"] == glob
    for text_ in ("a\x7fb", 'q"\\b\n\t', "Caf\u00e9\x85\u2028"):
        assert tomllib.loads(f"v = {toml_string(text_)}")["v"] == text_, text_


@pytest.mark.parametrize(
    ("char", "spelled"),
    [("\u2028", "\\u2028"), ("\u2029", "\\u2029"), ("\x85", "\\u0085")],
    ids=["U+2028", "U+2029", "U+0085"],
)
def test_a_folder_named_with_a_line_separator_is_written_escaped_r41_b1(
    initialised: Config,
    tmp_path: Path,
    local_source_dir: Path,
    capsys: pytest.CaptureFixture[str],
    char: str,
    spelled: str,
) -> None:
    """B13 round 41 R41-B1 (lane RA's measurement): ``config.toml_string`` wrote U+2028, U+2029 and U+0085
    raw, which TOML takes, but both reports split a line at each, so a configured name holding one printed its
    pieces in clear. It writes them escaped, ``\\u2028``, ``\\u2029`` and ``\\u0085`` (the spellings
    report_cuts aliases): the sources.toml ``add-source`` writes holds none raw, loads, and gives the path
    back."""
    folder = tmp_path / f"Contoso{char}Board"
    shutil.copytree(local_source_dir, folder)
    cfg = str(initialised.config_path)
    assert cli.main(["add-source", str(folder), "--config", cfg]) == cli.EXIT_OK
    capsys.readouterr()
    text = initialised.config_path.read_text(encoding="utf-8")
    assert char not in text and spelled in text, text
    loaded = tomllib.loads(text)
    assert canonical_source_root(folder).as_posix() in [t.get("path") for t in loaded["source"]], loaded
    assert any(s.path == canonical_source_root(folder) for s in load_config(initialised.config_path).sources)
    assert toml_string(f"a{char}b") == f'"a{spelled}b"'
    assert tomllib.loads(f"v = {toml_string(f'a{char}b')}")["v"] == f"a{char}b"
