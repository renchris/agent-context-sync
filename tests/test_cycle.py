"""cycle.py mechanics: recovery after crashes, cursor ordering, source isolation, the lock, dry-run,
retirement.  Crashes are simulated with a BaseException the cycle does not catch (like a SIGKILL mid-cycle:
no cleanup code runs), so the next cycle's ``recover`` sees exactly what a dead process leaves behind."""

from __future__ import annotations

import ast
import contextlib
import dataclasses
import errno
import hashlib
import inspect
import io
import itertools
import json
import logging
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import zlib
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn
from unittest.mock import ANY

import httpx
import pytest
from pptx import Presentation
from pptx.util import Inches

from agentsync import arm_local as al
from agentsync import cli, curate, gitops, governance, lints, loop, materialise, setup_report, slug
from agentsync import convert as convert_mod
from agentsync import cycle as cycle_mod
from agentsync import loop as loop_mod
from agentsync import policy as content_policy
from agentsync import publish as publish_mod
from agentsync.arm_local import LocalArm
from agentsync.config import Config, SourceConfig, parse_config
from agentsync.convert import _common as convert_common
from agentsync.convert import diagram as diagram_mod
from agentsync.convert import eml as eml_mod
from agentsync.convert import image as image_mod
from agentsync.convert import msg as msg_mod
from agentsync.convert import ocr
from agentsync.convert import pandoc as pandoc_mod
from agentsync.convert import pdf as pdf_mod
from agentsync.convert import pptx as pptx_mod
from agentsync.convert import recording as recording_mod
from agentsync.convert import text as text_mod
from agentsync.convert import vtt as vtt_mod
from agentsync.convert.base import estimate_tokens, rendered_sha256
from agentsync.convert.media import MediaEngine, MediaError
from agentsync.convert.pieces import PieceStore
from agentsync.convert.recording import Allowance, RecordingConverter, RecordingNotFinished
from agentsync.convert.registry import Registry
from agentsync.convert.speech import SpeechEngine
from agentsync.cycle import RecoveryAction, recover, run_cycle
from agentsync.errors import ConversionError, DatalessRefusedError, LockHeldError, MaterialiseError
from agentsync.frontmatter import parse_frontmatter, render_frontmatter, split_frontmatter
from agentsync.graph.client import GraphClient
from agentsync.graph.drive import DriveArm
from agentsync.manifest import ItemRow, Manifest, OutputRow, parse_convert_options
from agentsync.model import (
    ChangeOp,
    CycleMode,
    CycleReport,
    MirrorChange,
    OutputStatus,
    PassKind,
    RenderedUnit,
    RowState,
    ScanResult,
    SourceKind,
    UnitKind,
    Verdict,
)
from agentsync.ops import doctor
from agentsync.ops.lock import SingleWriterLock, read_heartbeat
from agentsync.paths import DocsLayout
from agentsync.policy import UNTRUSTED_BANNER
from agentsync.publish import Publisher, sidecar_rel
from agentsync.text import plural
from conftest import config_text
from test_cli import _notadb
from test_convert_builders import (
    build_annotated_pdf,
    build_drawio,
    build_picture_pdf,
    build_potx,
    build_vsdx,
    build_xlsx_rich,
    eml_bytes,
    msg_bytes,
    page_picture,
    pandoc_build,
    shade_engine,
)
from test_convert_family import _older_zero_byte_answers
from test_convert_image import picture, picture_bytes, reads, text_png
from test_e2e import (
    GRAPH_SOURCE,
    LABEL,
    SID,
    FakeDrive,
    FakeTokens,
    clock,
    config_with,
    git,
    label_ooxml,
    page,
    porcelain,
    source_report,
)
from test_ocr import calls, fake_engine, write_fake
from test_review_fixes import committed_blobs_containing


class Crash(BaseException):
    """Raised to kill a cycle mid-flight without running its except handlers."""


def run(config: Config, **kwargs: Any) -> CycleReport:
    return run_cycle(config, mode=kwargs.pop("mode", CycleMode.POLL), now=clock, **kwargs)


def crash(*_a: object, **_k: object) -> None:
    raise Crash


@pytest.fixture(autouse=True)
def _no_media_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """No cycle finds a media helper unless its test gives it one, as on a Mac whose installer built none."""
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: None)


@pytest.fixture
def drive_env(tmp_path: Path, local_source_dir: Path, fixture_files: dict[str, Path]) -> Iterator[Any]:
    config = config_with(tmp_path, local_source_dir, GRAPH_SOURCE)
    drive = FakeDrive({"I1": ("notes.md", b"# Notes\n\nfirst version\n")})
    client = GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    )
    yield config, drive, client
    client.close()


def edit_i1(drive: FakeDrive, text: bytes) -> None:
    drive.version["I1"] += 1
    drive.qx["I1"] = f"qx-I1-{drive.version['I1']}"
    drive.files["I1"] = ("notes.md", text)


def cursor(config: Config, sid: str = "drive") -> tuple[str | None, str | None]:
    with Manifest(config.state_paths.db) as m:
        c = m.get_cursor(sid)
        return (c.current, c.pending) if c is not None else (None, None)


# ---------------------------------------------------------------------------------------------------------
# cursor ordering and crash recovery
# ---------------------------------------------------------------------------------------------------------


def test_crash_after_commit_before_promotion_adopts_the_pending_cursor(
    drive_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, drive, client = drive_env
    assert run(config, client=client, only=["drive"]).exit_code == 0
    assert cursor(config)[0] is not None and cursor(config)[0].endswith("token=T1")  # type: ignore[union-attr]
    edit_i1(drive, b"# Notes\n\nsecond version\n")
    monkeypatch.setattr(Manifest, "promote_cursors", crash)
    with pytest.raises(Crash):
        run(config, client=client, only=["drive"])
    monkeypatch.undo()
    head_msg = git(config.docs_repo, "log", "-1", "--format=%B")
    assert "Agentsync-Run: 2" in head_msg  # the commit landed ...
    current, pending = cursor(config)
    assert current is not None and current.endswith("token=T1") and pending is not None  # ... unpromoted
    with Manifest(config.state_paths.db) as m:
        action = recover(config, m)
        assert action is RecoveryAction.ADOPT_PENDING
        c = m.get_cursor("drive")
        assert (
            c is not None and c.current is not None and c.current.endswith("token=T2") and c.pending is None
        )
        assert m.last_runs(1)[0][2] == "aborted"
    after = run(config, client=client, only=["drive"])
    assert after.exit_code == 0 and after.commit_sha is None  # nothing re-applied, nothing lost
    assert "second version" in page(config.docs_repo, "mirror/drive/projects/notes.md")[1]


def test_crash_before_commit_discards_the_cursor_and_the_next_cycle_commits(
    drive_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, drive, client = drive_env
    run(config, client=client, only=["drive"])
    head = git(config.docs_repo, "rev-parse", "HEAD")
    edit_i1(drive, b"# Notes\n\nthird version\n")
    monkeypatch.setattr(gitops, "commit_cycle", crash)
    with pytest.raises(Crash):
        run(config, client=client, only=["drive"])
    monkeypatch.undo()
    assert git(config.docs_repo, "rev-parse", "HEAD") == head
    assert porcelain(config.docs_repo) != ""  # published, never committed
    current, pending = cursor(config)
    assert current is not None and current.endswith("token=T1") and pending is not None
    with Manifest(config.state_paths.db) as m:
        assert recover(config, m) is RecoveryAction.DISCARD_PENDING
        c = m.get_cursor("drive")
        assert (
            c is not None and c.pending is None and c.current is not None and c.current.endswith("token=T1")
        )
    report = run(config, client=client, only=["drive"])
    assert report.exit_code == 0 and report.commit_sha is not None
    assert "third version" in page(config.docs_repo, "mirror/drive/projects/notes.md")[1]
    assert porcelain(config.docs_repo) == ""
    current, _ = cursor(config)
    assert current is not None and current.endswith("token=T3")  # the replayed round's cursor


def test_blocking_lint_commits_nothing_and_promotes_no_cursor(drive_env: Any) -> None:
    config, _drive, client = drive_env
    repo = config.docs_repo
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "topics").mkdir(parents=True, exist_ok=True)
    (repo / "topics" / "escape").symlink_to("/etc")
    report = run(config, client=client)
    assert report.exit_code == 1 and report.commit_sha is None
    assert any(f.code == "SYMLINK" and f.blocking for f in report.lint_findings)
    assert all(not s.cursor_advanced for s in report.sources)
    assert cursor(config) == (None, None)
    assert gitops.head_sha(repo) is None
    assert "BLOCKING SYMLINK" in (repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    (repo / "topics" / "escape").unlink()
    healed = run(config, client=client)
    assert healed.exit_code == 0 and healed.commit_sha is not None
    current, _ = cursor(config)
    assert current is not None


def test_head_moved_by_hand_resets_generated_paths_and_republishes(
    sample_config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    repo = sample_config.docs_repo
    run(sample_config)
    victim = f"mirror/{SID}/projects/sample.docx.md"
    git(repo, "rm", "-q", victim)
    git(repo, "commit", "-q", "-m", "manual: someone deleted a generated page")
    assert not (repo / victim).exists()
    with Manifest(sample_config.state_paths.db) as m, caplog.at_level(logging.WARNING, logger="agentsync"):
        orphaned: list[str] = []
        assert recover(sample_config, m, orphaned=orphaned) is RecoveryAction.RESET_GENERATED
    # an existing manifest whose tree HEAD disagrees with keeps its WARNING (B13 round 24 B37's control)
    assert any("resetting generated paths" in r.getMessage() for r in caplog.records), caplog.records
    assert (repo / victim).is_file()  # re-published from the converter cache
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert victim in git(repo, "ls-files")
    assert porcelain(repo) == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file of any mode")
def test_a_purge_queue_this_account_cannot_open_keeps_the_deletion_and_queues_it_next_pass(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 22 Z54: with purge-queue.json at 0000, the confirming pass tombstoned the file before its
    purge was queued, then failed on a GovernanceError traceback while its alarm said "purge queued"; the
    next pass found a tombstone, so the purge was never queued. The purge is queued before the tombstone: a
    refused queue fails the source in words, keeps the page and says the purge was not queued, and the next
    complete pass confirms the file again and queues it."""
    root = sample_config.state_paths.root
    repo = sample_config.docs_repo
    page = f"mirror/{SID}/projects/sample.txt.md"
    run(sample_config)
    (local_source_dir / "projects" / "sample.txt").unlink()
    run(sample_config)  # the first complete pass that misses it marks it absent
    governance._write_queue(root, [])
    queue = governance._queue_file(root)
    queue.chmod(0)
    try:
        refused = run(sample_config, mode=CycleMode.RECONCILE)
        fix = doctor.state_path_fix(Path(os.path.realpath(root)), Path(os.path.realpath(queue)))
    finally:
        queue.chmod(0o600)
    rep = source_report(refused)
    assert fix.startswith("chmod 600 "), fix  # status's own fix for this account's file at 0000
    assert refused.exit_code == 1 and rep.errors == (
        f"purge queue: purge-queue.json cannot be opened: Permission denied; fix: {fix}",
    ), rep.errors
    assert not any("purge queued" in a or "GovernanceError" in a for a in rep.alarms), rep.alarms
    assert "1 file deleted upstream kept its page(s): purge NOT queued; retried next pass" in rep.alarms
    assert "status: deleted" not in (repo / page).read_text(encoding="utf-8")
    again = run(sample_config, mode=CycleMode.RECONCILE)
    assert again.exit_code == 0, source_report(again).errors
    queued = governance.pending_purges(root)
    assert len(queued) == 1 and queued[0].selector.source_id == SID, queued
    assert any("(deleted upstream; purge queued)" in a for a in source_report(again).alarms)


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a mode-000 file")
def test_an_accept_over_no_breaker_with_a_refused_queue_does_not_say_a_breaker_holds_them(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 23 A55: an accept-deletions run whose source has no breaker recorded, with the purge queue
    refused, said "the breaker still holds them": the clause tested ``breaker_held or accepting``. The advice
    to accept again once the queue opens stands; the breaker is named only where one is recorded."""
    root = sample_config.state_paths.root
    run(sample_config)
    (local_source_dir / "projects" / "sample.txt").unlink()
    with Manifest(sample_config.state_paths.db) as m:
        assert m.get_source(SID).breaker_tripped_at is None  # type: ignore[union-attr]
    governance._write_queue(root, [])
    queue = governance._queue_file(root)
    queue.chmod(0)
    try:
        refused = run(sample_config, mode=CycleMode.RECONCILE, accept_deletions=[SID])
    finally:
        queue.chmod(0o600)
    rep = source_report(refused)
    assert refused.exit_code == 1 and rep.errors[0].startswith("purge queue: "), rep.errors
    (alarm,) = [a for a in rep.alarms if "purge NOT queued" in a]
    assert alarm.endswith(
        f"purge NOT queued; run `~/.local/bin/agentsync accept-deletions {SID}` again once the queue opens"
    ), alarm
    assert "breaker" not in alarm, alarm


def test_a_refused_audit_line_is_one_error_with_its_count_and_every_purge_is_still_queued(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 23 A56: with the audit line refused after the queue was written (a full disk), each confirmed
    deletion appended the same error and logged it again, three times for three files. Every purge is still
    queued (skipping the later ones would lose them), and the source says it once with the count."""
    names = ("contoso-a.txt", "contoso-b.txt", "contoso-c.txt")
    for name in names:
        (local_source_dir / "projects" / name).write_text(f"Contoso {name}\n", encoding="utf-8")
    run(sample_config)
    for name in names:
        (local_source_dir / "projects" / name).unlink()
    run(sample_config)  # the first complete pass that misses them marks them absent
    root = sample_config.state_paths.root
    real = governance._audit_appender

    @contextlib.contextmanager
    def full(state_dir: Path) -> Iterator[Any]:
        with real(state_dir):

            def write(_record: Mapping[str, object]) -> None:
                raise OSError(errno.ENOSPC, "No space left on device")

            yield write

    monkeypatch.setattr(governance, "_audit_appender", full)
    report = run(sample_config, mode=CycleMode.RECONCILE)
    monkeypatch.undo()
    rep = source_report(report)
    audits = [e for e in rep.errors if e.startswith("purge audit: ")]
    assert audits == [
        "purge audit: 3 queued purges have no audit line: [Errno 28] No space left on device"
    ], rep.errors
    assert report.exit_code == 1 and len(governance.pending_purges(root)) == 3


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a mode-0500 folder")
def test_a_queue_holding_another_reasons_purge_of_the_file_is_no_queued_deletion_when_its_write_is_refused(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 23 A57: ``_queued`` matched the selector only, so with a label escalation already queued for
    the same file and the queue's folder refusing the write, the refused upstream-deleted write read as
    "purge queued, its audit line not written": the row was tombstoned and the alarm skipped. It matches the
    reason too now, so the queue's refusal is said, the row kept and the cursor dropped."""
    root = sample_config.state_paths.root
    run(sample_config)
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, "projects/sample.txt")
    assert row is not None
    governance.enqueue_purge(
        root,
        governance.PurgeSelector(source_id=SID, stable_id=row.stable_id),
        governance.PurgeReason.LABEL_ESCALATION,
    )
    (local_source_dir / "projects" / "sample.txt").unlink()
    run(sample_config)
    folder = governance._queue_file(root).parent
    folder.chmod(0o500)
    try:
        refused = run(sample_config, mode=CycleMode.RECONCILE)
    finally:
        folder.chmod(0o700)
    rep = source_report(refused)
    assert refused.exit_code == 1 and rep.errors[0].startswith("purge queue: "), rep.errors
    assert not any(e.startswith("purge audit: ") for e in rep.errors), rep.errors
    assert any("purge NOT queued" in a for a in rep.alarms), rep.alarms
    with Manifest(sample_config.state_paths.db) as m:
        kept = m.item_by_path(SID, "projects/sample.txt")
    assert kept is not None and kept.state is RowState.LIVE, kept
    assert [q.reason for q in governance.pending_purges(root)] == [governance.PurgeReason.LABEL_ESCALATION]


def test_archive_on_upstream_delete_survives_a_head_moved_by_hand(
    sample_config: Config, local_source_dir: Path
) -> None:
    """[governance] archive: the cycle copies a deleted page to archive/, queues no purge, skips compaction,
    and the repair path re-renders the mirror tombstone still naming the archive copy."""
    cfg = sample_config.config_path
    cfg.write_text(cfg.read_text(encoding="utf-8") + "\n[governance]\narchive = true\n", encoding="utf-8")
    repo = sample_config.docs_repo
    run(sample_config)
    victim, kept = f"mirror/{SID}/projects/sample.txt.md", f"archive/{SID}/projects/sample.txt.md"
    (local_source_dir / "projects" / "sample.txt").unlink()
    run(sample_config)
    report = run(sample_config, mode=CycleMode.RECONCILE)
    assert report.exit_code == 0 and kept in git(repo, "ls-files")
    # archive queues no purge, so the alarm does not claim one
    assert (
        "1 file still absent from this complete pass: its page(s) are now deletion notice(s) "
        "(deleted upstream)"
    ) in source_report(report).alarms
    assert "\nstatus: archived\n" in (repo / kept).read_text(encoding="utf-8")
    assert "- archive on: history is kept" in (repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert governance.pending_purges(sample_config.state_paths.root) == []
    git(repo, "rm", "-q", victim)
    git(repo, "commit", "-q", "-m", "manual: someone deleted a tombstone")
    with Manifest(sample_config.state_paths.db) as m:
        assert recover(sample_config, m) is RecoveryAction.RESET_GENERATED
    assert f"kept, searchable, at {kept}" in (repo / victim).read_text(encoding="utf-8")
    assert run(sample_config).exit_code == 0 and porcelain(repo) == ""


def test_crash_between_observation_and_rename_publish_is_repaired(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = sample_config.docs_repo
    run(sample_config)
    (local_source_dir / "projects" / "acme").rename(local_source_dir / "projects" / "Acme Corp")
    monkeypatch.setattr(Publisher, "rewrite_frontmatter", crash)
    with pytest.raises(Crash):
        run(sample_config)
    monkeypatch.undo()
    # The observation transaction committed the new rel_path; the page still sits at the old one.
    assert (repo / f"mirror/{SID}/projects/acme/kickoff-notes.docx.md").is_file()
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert (repo / f"mirror/{SID}/projects/acme-corp/kickoff-notes.docx.md").is_file()
    assert not (repo / f"mirror/{SID}/projects/acme").exists()
    assert porcelain(repo) == ""


def test_cycle_level_failure_is_reported_not_raised(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(Publisher, "write_index", boom)
    report = run(sample_config)
    assert report.exit_code == 1 and report.commit_sha is None
    assert any(f.code == "CYCLE" and "disk full" in f.message for f in report.lint_findings)
    with Manifest(sample_config.state_paths.db) as m:
        assert m.last_runs(1)[0][2] == "failed"
    monkeypatch.undo()
    assert run(sample_config).commit_sha is not None


# ---------------------------------------------------------------------------------------------------------
# isolation, lock, dry run, paused/retired
# ---------------------------------------------------------------------------------------------------------


def two_source_config(tmp_path: Path, a: Path, b: Path) -> Config:
    text = config_text(tmp_path / "docs", tmp_path / "state", tmp_path / "cache", a)
    text += f'\n[[source]]\nid = "second"\nkind = "local"\npath = "{b}"\n'
    path = tmp_path / "sources.toml"
    path.write_text(text, encoding="utf-8")
    return parse_config(text, config_path=path)


def test_a_failing_source_does_not_stop_the_others(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    (other / "note.txt").write_text("second source\n", encoding="utf-8")
    config = two_source_config(tmp_path, local_source_dir, other)
    real_scan = LocalArm.scan

    def scan(self: LocalArm, cursor: str | None, *, full: bool) -> ScanResult:
        if self.source_id == "second":
            raise RuntimeError("provider exploded")
        return real_scan(self, cursor, full=full)

    monkeypatch.setattr(LocalArm, "scan", scan)
    report = run(config)
    assert report.exit_code == 1
    good = next(s for s in report.sources if s.source_id == SID)
    bad = next(s for s in report.sources if s.source_id == "second")
    assert good.errors == () and bad.errors and "provider exploded" in bad.errors[0]
    assert report.commit_sha is not None  # the healthy source still published
    assert (config.docs_repo / f"mirror/{SID}/projects/sample.docx.md").is_file()
    assert not (config.docs_repo / "mirror/second").exists()
    with Manifest(config.state_paths.db) as m:
        assert m.last_runs(1)[0][2] == "partial"
    hb = read_heartbeat(config.state_paths.heartbeat)
    assert hb[SID]["ok"] is True and hb["second"]["ok"] is False
    monkeypatch.undo()
    healed = run(config)
    assert healed.exit_code == 0 and (config.docs_repo / "mirror/second/note.txt.md").is_file()


def test_a_failing_item_is_a_row_not_a_crash(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_fetch = LocalArm.fetch

    def fetch(self: LocalArm, item: Any, dest_dir: Path, budget: Any) -> Any:
        if item.name == "sample.pdf":
            raise OSError(5, "Input/output error")
        return real_fetch(self, item, dest_dir, budget)

    monkeypatch.setattr(LocalArm, "fetch", fetch)
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    s = report.sources[0]
    assert s.counts.get(Verdict.ERROR) == 1 and any("sample.pdf" in e for e in s.errors)
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, "projects/sample.pdf")
        assert row is not None and row.last_verdict is Verdict.ERROR
    monkeypatch.undo()
    retry = run(sample_config)
    assert [c.path for c in retry.changes] == [f"mirror/{SID}/projects/sample.pdf.md"]


def test_a_failed_fetch_quotes_the_name_so_the_report_cuts_it_whole_ruling_232(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B13 round 49 ruling 232 (C3634 with C3646; privacy): the fetch warning, ``<sid>: fetch of %s failed``,
    and the sync's ``<rel_path>: <error>`` line put the name in raw, so a ``: `` inside it (a mail subject
    ``RE: Fabrikam acquisition: draft terms``) was read by the report's cut as a field break and the middle
    of the name reached the report. Both name it quoted (``%r``): the report's quoted-span pass cuts it whole,
    from the cycle's own lines to the report's."""
    name = "RE: Fabrikam acquisition: draft terms.txt"
    (local_source_dir / "projects" / name).write_text("terms\n", encoding="utf-8")
    real_fetch = LocalArm.fetch

    def fetch(self: LocalArm, item: Any, dest_dir: Path, budget: Any) -> Any:
        if item.name == name:
            raise OSError(5, "Input/output error")
        return real_fetch(self, item, dest_dir, budget)

    monkeypatch.setattr(LocalArm, "fetch", fetch)
    with caplog.at_level(logging.WARNING, "agentsync"):
        report = run(sample_config)
    rel = f"projects/{name}"
    [error] = [e for e in report.sources[0].errors if "Fabrikam" in e]
    assert error == f"{rel!r}: OSError: [Errno 5] Input/output error", error
    [warned] = [r.getMessage() for r in caplog.records if "fetch of" in r.getMessage()]
    assert warned == f"{SID}: fetch of {rel!r} failed: [Errno 5] Input/output error", warned
    for said in (f"2026-11-28 10:00:00,000 WARNING agentsync.cycle: {warned}", f"    error: {error}"):
        cut = setup_report._scrub_item_paths(said)
        assert "Fabrikam" not in cut and "draft" not in cut and "'<path>'" in cut, cut


def test_a_long_quoted_name_keeps_its_closing_quote_when_its_line_is_cut_ruling_232() -> None:
    """B13 round 49 ruling 232 (lane RA's find): ``_one_line`` cut an error line at 300 characters, so a long
    rel_path given ``!r`` lost its closing quote, the report's quoted-span pass did not match, and the part of
    the name before its first ``: `` printed in clear. The cut falls after a leading quoted name, which stays
    whole, and the report cuts it whole."""
    rel = "Zephyr Kestrel: Board Papers/" + "Contoso quarterly minutes " * 12 + "/minutes.docx"
    said = cycle_mod._one_line(f"{rel!r}: MaterialiseError: " + "x " * 200)
    assert said == repr(rel) + "…", said  # the cut falls right after the name's closing quote
    assert cycle_mod._one_line("a" * 400).endswith("…") and len(cycle_mod._one_line("a" * 400)) == 300
    cut = setup_report._scrub_item_paths(f"    error: {said}")
    assert "Zephyr" not in cut and "Kestrel" not in cut and "'<path>'" in cut, cut
    assert cycle_mod._one_line(f"{rel!r}") == repr(rel)  # a line that is all name keeps it, no mark


def test_cycle_report_keeps_the_failed_runs_and_no_failed_pages_field_c3615() -> None:
    """B13 round 49 C3615 (makes worse True for reading it): ``CycleReport.carried_failed`` was written by
    the cycle and read by nothing, the run line counting carried pages once (C3445). The field is deleted;
    ``carried_failed_runs`` stays, and CONTRACTS' §15 stub names no ``carried_failed`` field."""
    from agentsync.model import CycleReport  # noqa: PLC0415

    names = {f.name for f in dataclasses.fields(CycleReport)}
    assert "carried_failed" not in names and {"carried", "carried_runs", "carried_failed_runs"} <= names
    contracts = (Path(cycle_mod.__file__).parents[2] / "docs" / "design" / "CONTRACTS.md").read_text(
        encoding="utf-8"
    )
    assert "    carried_failed: tuple[MirrorChange, ...]" not in contracts
    assert "_carried_failed " not in Path(cycle_mod.__file__).read_text(encoding="utf-8")


def test_lock_held_raises_lock_held_error(sample_config: Config) -> None:
    lock = SingleWriterLock(sample_config.state_paths.lock, "other")
    lock.acquire()
    try:
        with pytest.raises(LockHeldError):
            run(sample_config)
    finally:
        lock.release()
    assert run(sample_config).exit_code == 0


def test_dry_run_classifies_without_writing(sample_config: Config) -> None:
    repo = sample_config.docs_repo
    report = run(sample_config, mode=CycleMode.DRY_RUN)
    assert report.exit_code == 0 and report.commit_sha is None and report.changes == ()
    assert report.sources[0].counts.get(Verdict.CREATED) == 14
    assert gitops.head_sha(repo) is None and not (repo / "mirror").exists()
    with Manifest(sample_config.state_paths.db) as m:
        assert list(m.iter_items(SID)) == [] and m.last_runs(1) == []
    assert run(sample_config).commit_sha is not None


def test_a_cycle_stores_the_empty_cloud_folders_its_walk_found(
    tmp_path: Path, tmp_docs_repo: Path, tmp_state_dir: Path
) -> None:
    """``loop.next_step`` names the folders that keep a listing incomplete from manifest meta, so status and
    STATE.md never walk the source a second time. Each real pass rewrites the list (empty once the walk
    finds none, or cannot walk); a dry run writes nothing."""
    root = Path.home() / "Library" / "CloudStorage" / "OneDrive-Contoso" / "Work"
    (root / "Bids" / "Old").mkdir(parents=True)
    (root / "README.txt").write_text("sentinel\n", encoding="utf-8")
    text = config_text(tmp_docs_repo, tmp_state_dir, tmp_path / "cache", root)
    config = parse_config(text, config_path=tmp_path / "sources.toml")
    key = cycle_mod._EMPTY_DIRS_META + SID

    def stored() -> str | None:
        with Manifest(config.state_paths.db) as m:
            return m.get_meta(key)

    report = run(config)
    assert not report.sources[0].enumeration_complete
    assert stored() == '["Bids/Old"]'
    (root / "Plans — Draft").mkdir()
    assert run(config, mode=CycleMode.DRY_RUN).exit_code == 0
    assert stored() == '["Bids/Old"]', "a dry run stores nothing"
    run(config)
    assert stored() == '["Bids/Old", "Plans — Draft"]', "sorted, names as they are"
    (root / "Bids" / "Old" / "a.txt").write_text("x\n", encoding="utf-8")
    (root / "Plans — Draft").rmdir()
    assert run(config).sources[0].enumeration_complete
    assert stored() == ""
    (root / "Bids" / "Empty").mkdir()
    run(config)
    assert stored() == '["Bids/Empty"]'
    root.rename(root.with_name("Work moved"))
    assert not run(config).sources[0].enumeration_complete
    assert stored() == "", "a walk that could not run knows no empty folder"


SYNC_FIX = "run ~/.local/bin/agentsync sync, which makes these owner-only"
"""``docs_repo.permissions``'s fix when a sync clears every path it found: a command a setup agent may run."""


def permissions(config: Config) -> doctor.CheckResult:
    [result] = doctor._check_permissions(config)
    return result


def mode(path: Path) -> int:
    return path.lstat().st_mode & 0o777


def own_config(tmp_path: Path, repo: Path) -> Config:
    """A config for ``repo`` alone: the cache and log folders are tmp folders that need not exist, and the
    config's own folder does not hold the docs repo."""
    text = config_text(repo, tmp_path / "state", tmp_path / "cache", tmp_path / "source")
    return parse_config(text, config_path=tmp_path / "config" / "sources.toml")


def test_a_cycle_makes_its_own_paths_owner_only_and_a_dry_run_does_not(sample_config: Config) -> None:
    """Field reports 2026-10-06 and 2026-10-07: the baseline draft, written by an agent under umask 022,
    left ``_eval/`` readable by group and other, and the next status ended on a ``docs_repo.permissions``
    FAIL. A cache folder and a log that something else made do the same. The fix on the FAIL names the
    sync, and one cycle clears them all."""
    repo = sample_config.docs_repo
    run(sample_config)
    eval_dir, topic_dir = repo / "_eval", repo / "topics" / "contoso" / "notes"
    old_build, log_dir = sample_config.cache_dir / "old-build", sample_config.log_dir
    eval_dir.mkdir()
    topic_dir.mkdir(parents=True)
    old_build.mkdir()
    log_dir.mkdir(exist_ok=True)
    log = log_dir / "poll.out.log"
    files = [eval_dir / "questions.md", topic_dir / "scratch.txt", repo / "NOTES.txt", log]
    for f in files:
        f.write_text("1. What did Contoso decide?\n", encoding="utf-8")
        f.chmod(0o644)
    script = topic_dir / "run.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    dirs = [eval_dir, topic_dir, topic_dir.parent, old_build, log_dir, repo, repo.parent]
    for d in dirs:
        d.chmod(0o755)
    git(repo, "config", "--local", "--unset", "core.sharedRepository")  # a repo from before the setting

    def modes(paths: list[Path]) -> set[int]:
        return {mode(p) for p in paths}

    found = permissions(sample_config)
    assert not found.ok and "_eval" in found.detail and found.fix == SYNC_FIX
    assert run(sample_config, mode=CycleMode.DRY_RUN).exit_code == 0
    assert modes(files) == {0o644} and modes(dirs) == {0o755} and not permissions(sample_config).ok

    assert run(sample_config).exit_code == 0
    assert modes(files) == {0o600} and modes(dirs) == {0o700} and modes([script]) == {0o700}
    assert permissions(sample_config).ok, permissions(sample_config).detail
    assert git(repo, "config", "--local", "core.sharedRepository").strip() == "0600"
    # The draft rode in the cycle's commit and a mode change dirties nothing; the stray file is not a
    # path the cycle commits.
    assert porcelain(repo) == "?? NOTES.txt\n"


def test_tightening_follows_no_symlink_and_walks_the_mirror_c3536(tmp_path: Path) -> None:
    """The mirror was left to the publisher, so a page chmod 644 by hand stayed so through every sync that did
    not write it; it is walked now, as the agent's trees are (B13 round 48 C3536, ruling 224)."""
    repo, outside = tmp_path / "docs", tmp_path / "outside"
    for d in (repo / "_eval", repo / "topics", repo / "mirror" / "src", repo / "other" / "deep", outside):
        d.mkdir(parents=True)
    loose = [outside / "kept.txt", repo / "mirror" / "src" / "page.md", repo / "other" / "deep" / "f.txt"]
    for f in loose:
        f.write_text("x\n", encoding="utf-8")
        f.chmod(0o644)
    for d in (outside, repo / "mirror" / "src", repo / "other" / "deep", repo / "other", repo / "mirror"):
        d.chmod(0o755)
    (repo / "_eval" / "file-link").symlink_to(outside / "kept.txt")
    (repo / "topics" / "dir-link").symlink_to(outside, target_is_directory=True)
    (repo / "top-link").symlink_to(outside / "kept.txt")
    config = own_config(tmp_path, repo)
    config.cache_dir.symlink_to(outside, target_is_directory=True)  # a cache folder that is a link
    # the two top-level folders themselves, and below mirror/ its folder and its page
    assert cycle_mod._tighten_own_paths(config) == 4
    assert mode(repo / "mirror") == mode(repo / "other") == mode(repo / "mirror" / "src") == 0o700
    assert mode(repo / "mirror" / "src" / "page.md") == 0o600
    assert {mode(f) for f in (loose[0], loose[2])} == {0o644}
    assert mode(outside) == 0o755
    # What a sync leaves is the chmod's: the fix names no sync that would not clear it.
    left = cycle_mod._sync_leaves(config, [*loose[1:], repo / "mirror" / "src", repo / "_eval" / "file-link"])
    assert left == [loose[2], repo / "_eval" / "file-link"]
    assert "chmod -R go-rwx" in (permissions(config).fix or "")
    assert cycle_mod._tighten_own_paths(config) == 0
    assert cycle_mod._tighten_own_paths(own_config(tmp_path, tmp_path / "missing")) == 0


def test_the_permissions_sample_is_not_spent_in_trees_walked_on_their_own(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§16.39 N30 (triage 2026-10-06): the docs repo's walk counted ``.git/objects`` and ``mirror/`` against
    its 500 entries, though both are walked again as roots of their own, so in a repo with a few hundred
    committed pages it stopped before ``_eval/`` and status passed a file group and other could read. A file
    system lists a folder in an order of its own (APFS and ext4 both by a hash of the name; on APFS ``.git``
    comes before ``_eval`` and ``topics``, and ``mirror`` after them): the walk here takes the agent's folder
    last, the order that hid it. The rest of ``.git`` is walked by nothing else, so it stays in the repo's
    walk."""
    repo = sample_config.docs_repo
    for tree in (repo / ".git" / "objects" / "ab", repo / "mirror" / "contoso"):
        tree.mkdir(parents=True, exist_ok=True)
        for i in range(doctor._PERM_SAMPLE):
            (tree / f"page-{i:03d}").write_text("x\n", encoding="utf-8")
            (tree / f"page-{i:03d}").chmod(0o600)
    loose = repo / "_eval" / "questions.md"
    loose.parent.mkdir(mode=0o700)
    loose.write_text("1. What did Contoso decide?\n", encoding="utf-8")
    loose.chmod(0o644)
    walk = os.walk

    def agent_folder_last(top: str, **kwargs: Any) -> Iterator[tuple[str, list[str], list[str]]]:
        for dirpath, dirnames, filenames in walk(top, **kwargs):
            dirnames.sort(key=lambda name: name == "_eval")
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(os, "walk", agent_folder_last)
    found = permissions(sample_config)
    assert not found.ok and str(loose) in found.detail and found.fix == SYNC_FIX, found.detail
    loose.chmod(0o600)
    head = repo / ".git" / "HEAD"
    head.chmod(0o644)
    found = permissions(sample_config)
    assert not found.ok and str(head) in found.detail and "chmod -R go-rwx" in (found.fix or ""), found.detail


def test_a_cache_folder_above_the_context_folder_does_not_hide_what_is_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§16.39 N30 (review, 2026-10-11): the context folder (the one that holds sources.toml and the docs
    repo) is checked for its own mode and never walked. A walk that left it out, as it leaves out a folder
    walked on its own, looked at nothing beside the docs repo when the cache folder was configured above
    it, and a saved mail group and other could read passed. The docs repo inside is still left to its own
    walk: with 500 pages in it listed first, the loose file is reached."""
    cache = tmp_path / "b"
    ctx = cache / "agent-context"
    repo = ctx / "docs"
    pages = repo / "pages"
    pages.mkdir(parents=True, mode=0o700)
    for i in range(doctor._PERM_SAMPLE):
        (pages / f"page-{i:03d}").write_text("x\n", encoding="utf-8")
        (pages / f"page-{i:03d}").chmod(0o600)
    loose = ctx / "inbox" / "mail.eml"
    loose.parent.mkdir(mode=0o700)
    loose.write_text("Subject: Contoso bid\n", encoding="utf-8")
    loose.chmod(0o644)
    text = config_text(repo, tmp_path / "state", cache, tmp_path / "source")
    config = parse_config(text, config_path=ctx / "sources.toml")
    assert config.cache_dir == cache and ctx in config.docs_repo.parents
    walk = os.walk

    def docs_repo_first(top: str, **kwargs: Any) -> Iterator[tuple[str, list[str], list[str]]]:
        for dirpath, dirnames, filenames in walk(top, **kwargs):
            dirnames.sort(key=lambda name: name != "docs")
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(os, "walk", docs_repo_first)
    found = permissions(config)
    assert not found.ok and str(loose) in found.detail, found.detail
    loose.chmod(0o600)
    assert permissions(config).ok


def test_tightening_leaves_a_log_folder_that_is_the_home_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A config may name any folder for its cache and its logs. One that is the home folder, or holds it,
    is not agentsync's alone, so nothing in it is changed: the check reports the config key, and offers no
    chmod of it (§16.45 R79). The file system says which folder a path is, not its spelling (review,
    2026-10-07): ``~/x/..``, a path through a symlink and, where the volume takes a name in any case, another
    case all passed a comparison of the paths as written, and the home folder and what is in it were made
    owner-only."""
    repo, home = tmp_path / "docs", tmp_path / "volume" / "people" / "me"
    repo.mkdir()
    (home / "x").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    mine = home / "notes.txt"
    mine.write_text("x\n", encoding="utf-8")
    loose = {home.parent: 0o755, home: 0o755, home / "x": 0o755, mine: 0o644}
    for path, bits in loose.items():
        path.chmod(bits)
    (tmp_path / "link").symlink_to(home.parent, target_is_directory=True)
    spellings = [home, home.parent, home / "x" / "..", home / "..", tmp_path / "link" / "me"]
    spellings += [p for p in (home.with_name("ME"),) if p.is_dir()]  # a volume that takes any case
    for log_dir in spellings:
        config = dataclasses.replace(own_config(tmp_path, repo), log_dir=log_dir)
        assert cycle_mod._holds_home(log_dir), log_dir
        assert cycle_mod._tighten_own_paths(config) == 0, log_dir
        assert {path: mode(path) for path in loose} == loose, log_dir
        assert cycle_mod._sync_leaves(config, [mine]) == [mine]
    assert not cycle_mod._holds_home(home / "x") and not cycle_mod._holds_home(tmp_path / "missing")
    results = {r.name: r for r in doctor._check_permissions(dataclasses.replace(config, log_dir=home))}
    assert results["config.log_dir"].fix is not None and "chmod" not in results["config.log_dir"].fix
    assert "~" not in (results["docs_repo.permissions"].fix or "").split()
    monkeypatch.setenv("HOME", str(tmp_path / "link" / "me"))  # a home folder reached through a symlink
    assert cycle_mod._holds_home(tmp_path / "volume"), "the folder above where it really is holds it too"
    assert cycle_mod._holds_home(home) and not cycle_mod._holds_home(repo)


def test_tightening_never_widens_a_mode(tmp_path: Path) -> None:
    """Only group and other bits are cleared: what the owner may do with a path is what it was."""
    repo = tmp_path / "docs"
    (repo / "_eval").mkdir(parents=True)
    before = {"read-only.md": 0o444, "private.md": 0o600, "sealed.md": 0o400, "tool.sh": 0o750}
    for name, bits in before.items():
        (repo / "_eval" / name).write_text("x\n", encoding="utf-8")
        (repo / "_eval" / name).chmod(bits)
    assert cycle_mod._tighten_own_paths(own_config(tmp_path, repo)) == 2
    after = {name: mode(repo / "_eval" / name) for name in before}
    assert after == {"read-only.md": 0o400, "private.md": 0o600, "sealed.md": 0o400, "tool.sh": 0o700}


def test_tightening_looks_at_a_bounded_number_of_entries_below_each_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cache holds a few entries per converted file, so a sync does not walk all of it: it looks at a
    fixed number of entries below each tree. What the walk does not reach stays the check's to report,
    and its fix is then the chmod, not a sync that would not clear it."""
    repo = tmp_path / "docs"
    repo.mkdir()
    config = own_config(tmp_path, repo)
    config.log_dir.mkdir(parents=True)
    logs = [config.log_dir / f"job-{n}.log" for n in range(5)]
    for f in logs:
        f.write_text("x\n", encoding="utf-8")
        f.chmod(0o644)
    monkeypatch.setattr(cycle_mod, "_OWN_WALK", 3)
    assert cycle_mod._tighten_own_paths(config) == 3
    still = [f for f in logs if mode(f) == 0o644]
    assert len(still) == 2 and cycle_mod._tighten_own_paths(config) == 0
    found = permissions(config)
    assert not found.ok and all(str(f) in found.detail for f in still)
    assert "chmod -R go-rwx" in (found.fix or "")
    monkeypatch.undo()
    assert permissions(config).fix == SYNC_FIX
    assert cycle_mod._tighten_own_paths(config) == 2 and permissions(config).ok
    assert cycle_mod._OWN_WALK >= doctor._PERM_SAMPLE, "a sync reaches every entry the check samples"


def test_tightening_walks_a_tree_in_the_order_the_check_does_and_leaves_no_descriptor_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk goes from descriptor to descriptor, and the check from path to path (``os.walk``). The bound
    holds only while both list a tree in one order: the first entries the check samples are then the first
    the sync reaches. A folder that is a symlink is listed and not entered by either."""
    tree, outside = tmp_path / "cache", tmp_path / "outside"
    for d in (tree / "b" / "deep" / "deeper", tree / "a", tree / "c" / "empty", outside / "inner"):
        d.mkdir(parents=True)
    for f in (tree / "z.txt", tree / "b" / "y.txt", tree / "b" / "deep" / "x.txt", outside / "kept.txt"):
        f.write_text("x\n", encoding="utf-8")
    (tree / "a" / "dir-link").symlink_to(outside, target_is_directory=True)
    (tree / "c" / "gone-link").symlink_to(tmp_path / "missing")
    as_the_check = [Path(at) / name for at, dirs, files in os.walk(tree) for name in (*dirs, *files)]
    assert len(as_the_check) == 11 and tree / "a" / "dir-link" in as_the_check

    def open_descriptors() -> int:
        return len(list(Path("/dev/fd").iterdir()))

    before = open_descriptors()
    assert [path for path, _name, _dir_fd in cycle_mod._below(tree, tree)] == as_the_check
    monkeypatch.setattr(cycle_mod, "_OWN_WALK", 4)
    stopped = cycle_mod._below(tree, tree)
    assert [path for path, _name, _dir_fd in stopped] == as_the_check[:4]
    left = cycle_mod._below(tree, tree)  # a caller that stops asking: closing it closes what it had open
    assert next(left)[0] == as_the_check[0] and open_descriptors() > before
    left.close()
    assert open_descriptors() == before


def test_a_path_of_another_users_keeps_its_fail_and_the_chmod(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No false green: only its owner may change a mode, so a path of another user's is left as it is, the
    cycle says so once, and the check still fails with the chmod as its fix (a sync would not clear it)."""
    repo = sample_config.docs_repo
    run(sample_config)
    theirs = repo / "_eval" / "questions.md"
    theirs.parent.mkdir()
    theirs.write_text("1. What did Contoso decide?\n", encoding="utf-8")
    theirs.chmod(0o644)
    assert permissions(sample_config).fix == SYNC_FIX, "this user's: a sync clears it"

    def not_the_owner(_fd: int, _mode: int) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", not_the_owner)  # what the kernel answers for a file of another user
    monkeypatch.setattr(os, "geteuid", lambda: theirs.stat().st_uid + 1)
    with caplog.at_level(logging.WARNING, logger="agentsync.cycle"):
        assert cycle_mod._tighten_own_paths(sample_config) == 0
    assert "1 path(s) could not be made owner-only" in caplog.text
    found = permissions(sample_config)
    assert mode(theirs) == 0o644 and not found.ok and str(theirs) in found.detail
    assert (found.fix or "").startswith("chmod -R go-rwx ") and "agentsync sync" not in (found.fix or "")


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file whatever its mode")
def test_a_path_its_owner_may_not_read_keeps_its_fail_and_the_chmod(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Review, 2026-10-07: a mode is changed through a descriptor, and opening one takes the owner's read
    bit. A file at 0044 and a folder at 0333 are this user's and still not paths a sync changes, so a fix
    that named the sync sent a setup run round in a circle: sync, status, the same FAIL. Their fix is the
    chmod, which needs no read bit."""
    repo = tmp_path / "docs"
    unread, sealed = repo / "_eval" / "unread.md", repo / "_eval" / "sealed"
    sealed.mkdir(parents=True)
    unread.write_text("1. What did Contoso decide?\n", encoding="utf-8")
    config = own_config(tmp_path, repo)
    unread.chmod(0o644)
    assert permissions(config).fix == SYNC_FIX, "readable by its owner: a sync clears it"
    was = {unread: 0o044, sealed: 0o333}
    for path, bits in was.items():
        path.chmod(bits)
    try:
        with caplog.at_level(logging.WARNING, logger="agentsync.cycle"):
            assert cycle_mod._tighten_own_paths(config) == 0
        assert "2 path(s) could not be made owner-only" in caplog.text
        found = permissions(config)
        assert {path: mode(path) for path in was} == was and not found.ok
        assert all(str(path) in found.detail for path in was)
        assert (found.fix or "").startswith("chmod -R go-rwx ") and "agentsync sync" not in (found.fix or "")
        for path, bits in was.items():  # what that chmod does to them
            path.chmod(bits & ~0o077)
        assert permissions(config).ok
    finally:
        sealed.chmod(0o700)  # the tmp folder can be removed again


def test_tightening_never_follows_an_entry_swapped_for_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entries it tightens are the ones others can still write, so one can be replaced between the look
    and the change. The mode is changed through a descriptor opened without following a link: a symlink put
    there in between is an error for that path, and its target outside the docs repo keeps its mode."""
    repo, outside = tmp_path / "docs", tmp_path / "outside"
    (repo / "_eval").mkdir(parents=True)
    outside.mkdir()
    outside.chmod(0o755)
    before = tmp_path / "before.md"
    before.write_text("1. What did Contoso decide?\n", encoding="utf-8")
    before.chmod(0o644)
    swapped = repo / "_eval" / "notes.md"
    swapped.symlink_to(outside, target_is_directory=True)
    lstat = os.lstat

    def first_look(path: str | Path, *, dir_fd: int | None = None) -> os.stat_result:
        """What the entry was before the swap: a loose file."""
        return lstat(before) if Path(path).name == swapped.name else lstat(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "lstat", first_look)
    with pytest.raises(OSError):
        cycle_mod._clear_group_other(swapped)
    cycle_mod._tighten_own_paths(own_config(tmp_path, repo))
    assert outside.stat().st_mode & 0o777 == 0o755


@pytest.mark.parametrize("swapped", ["a folder in _eval", "the docs repo"])
def test_tightening_never_follows_a_folder_swapped_for_a_symlink_above_an_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swapped: str
) -> None:
    """Review, 2026-10-07: ``O_NOFOLLOW`` covers an entry, not the folders above it. An entry opened by its
    full path after a folder above it had become a symlink was changed in the link's target: files outside
    the docs repo went from 0644 to 0600. Each entry is opened by its name from a descriptor on the folder
    that holds it, so what the walk listed is what is changed, wherever that folder is by then, and
    nothing where the link points."""

    def loose_tree(root: Path) -> tuple[list[Path], list[Path]]:
        folders = [root, root / "_eval", root / "_eval" / "sub"]
        folders[-1].mkdir(parents=True)
        files = [root / "NOTES.txt", root / "PLAN.txt", *(folders[-1] / f"{n}.txt" for n in "abc")]
        for f in files:
            f.write_text("1. What did Contoso decide?\n", encoding="utf-8")
            f.chmod(0o644)
        for d in folders:
            d.chmod(0o755)
        return folders, files

    repo, outside, moved = tmp_path / "docs", tmp_path / "outside", tmp_path / "moved"
    _, files = loose_tree(repo)
    outside_folders, outside_files = loose_tree(outside)
    if swapped == "the docs repo":  # while the entries at its top are made owner-only
        was, link_to, after = repo, outside, [moved / f.relative_to(repo) for f in files]
        watched = {p.stat().st_ino for p in repo.iterdir()}
    else:  # while the three files in it are
        was, link_to, after = repo / "_eval" / "sub", outside / "_eval" / "sub", files[:2]
        after += [moved / f.name for f in files[2:]]
        watched = {f.stat().st_ino for f in files[2:]}
    fchmod = os.fchmod

    def swap_at_the_first_change(fd: int, bits: int) -> None:
        if not was.is_symlink() and os.fstat(fd).st_ino in watched:
            was.rename(moved)
            was.symlink_to(link_to, target_is_directory=True)
        fchmod(fd, bits)

    monkeypatch.setattr(os, "fchmod", swap_at_the_first_change)
    cycle_mod._tighten_own_paths(own_config(tmp_path, repo))
    assert was.is_symlink(), "the folder was swapped while its entries were being changed"
    assert {mode(f) for f in outside_files} == {0o644} and {mode(d) for d in outside_folders} == {0o755}
    assert {mode(f) for f in after} == {0o600}, "every file the walk listed, where it is now"


def test_paused_source_is_skipped_and_retired_source_is_tombstoned_with_banners(
    tmp_path: Path, local_source_dir: Path
) -> None:
    config = config_with(tmp_path, local_source_dir)
    run(config)
    repo = config.docs_repo
    topic = repo / "topics" / "acme" / "acme-plan.md"
    topic.parent.mkdir(parents=True)
    fm, _ = page(repo, f"mirror/{SID}/projects/sample.docx.md")
    topic.write_text(
        "---\nkind: plan\nentity: acme\nsources:\n"
        f"  - path: ../../mirror/{SID}/projects/sample.docx.md\n"
        f"    at_rendered_sha256: {fm['rendered_sha256']}\n    role: primary\n---\n# Acme plan\n\nBody.\n",
        encoding="utf-8",
    )
    assert run(config).commit_sha is not None  # the curated page + DEPENDS.tsv ride in a commit
    assert "topics/acme/acme-plan.md" in (repo / "DEPENDS.tsv").read_text(encoding="utf-8")

    paused_text = config.config_path.read_text(encoding="utf-8").replace(
        'kind = "local"', 'kind = "local"\nstate = "paused"'
    )
    paused = parse_config(paused_text, config_path=config.config_path)
    report = run(paused)
    assert report.sources[0].skipped_reason == "paused" and report.changes == ()
    if report.commit_sha is not None:  # only the surface that names the state moves (INDEX/README)
        touched = set(git(repo, "show", "--name-only", "--format=", "HEAD").split())
        assert touched <= {"INDEX.md", "README.md", "_sync/STATE.snapshot.md"}, touched
    assert run(paused).commit_sha is None

    retired_text = config.config_path.read_text(encoding="utf-8").replace(
        'kind = "local"', 'kind = "local"\nstate = "retired"\nretired_reason = "project closed"'
    )
    retired = parse_config(retired_text, config_path=config.config_path)
    report = run(retired)
    assert report.commit_sha is not None
    assert report.changes and all(c.op.value == "D" for c in report.changes)
    fm2, _ = page(repo, f"mirror/{SID}/projects/sample.docx.md")
    assert fm2["status"] == "deleted" and fm2["reason"] == "retired:project closed"
    assert "SOURCE RETIRED — project closed" in topic.read_text(encoding="utf-8")
    assert porcelain(repo) == ""


def test_git_log_holds_only_real_change(sample_config: Config, local_source_dir: Path) -> None:
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    assert int(git(repo, "rev-list", "--count", "HEAD").strip()) == 1
    (local_source_dir / "projects" / "sample.txt").write_text("new\n", encoding="utf-8")
    run(sample_config)
    run(sample_config)
    log = git(repo, "log", "--format=%s").splitlines()
    assert len(log) == 2 and log[0] == f"sync: 0a 1m 0r 0d {SID}"
    body = git(repo, "log", "-1", "--format=%B")
    assert "Agentsync-Run: 4" in body and "Agentsync-Mode: poll" in body
    assert subprocess.run(["git", "-C", str(repo), "diff", "--quiet", "HEAD"], check=False).returncode == 0


def _head_bytes(repo: Path, rel: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), "show", f"HEAD:{rel}"], check=True, capture_output=True
    ).stdout


def _mirror_name_status(repo: Path) -> list[str]:
    """The ``git diff --name-status`` lines of HEAD's own commit under ``mirror/``."""
    out = git(repo, "diff", "--name-status", "--no-renames", "HEAD~1", "HEAD", "--", "mirror")
    return out.splitlines()


def test_a_mirror_page_deleted_by_hand_is_put_back_from_head_with_a_warning_and_a_body_note(
    sample_config: Config, local_source_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 48 C3534, ruling 224: a page moved away by hand while its source is unchanged was committed
    as a deletion under ``sync: 0a 0m 0r 0d`` and never written back. The cycle puts it back from HEAD
    before the land gate, byte for byte and owner-only, says it by a WARNING and a commit-body note, and the
    commit holds no deletion of it."""
    repo = sample_config.docs_repo
    run(sample_config)
    gone = f"mirror/{SID}/projects/sample.docx.md"
    changed = f"mirror/{SID}/projects/sample.txt.md"
    committed = _head_bytes(repo, gone)
    (repo / gone).unlink()
    (local_source_dir / "projects" / "sample.txt").write_text("new\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert (repo / gone).read_bytes() == committed
    assert mode(repo / gone) == 0o600
    assert _mirror_name_status(repo) == [f"M\t{changed}"]
    assert git(repo, "log", "-1", "--format=%s").strip() == f"sync: 0a 1m 0r 0d {SID}"
    body = git(repo, "log", "-1", "--format=%B")
    note = f"{SID}: 1 mirror page deleted by hand was restored; to drop a page, exclude its source file"
    assert note in body.splitlines(), body
    said = [r.getMessage() for r in caplog.records if "deleted by hand" in r.getMessage()]
    # HEAD's bytes hash to the row's page_sha256: the plain words (B13 round 49 C3655 review)
    assert said == [
        f"{SID}: {gone} was deleted by hand; restored from the last commit (to drop a page, exclude its "
        "source file)"
    ], said
    assert porcelain(repo) == ""


def test_a_mirror_page_deleted_by_hand_alone_is_put_back_and_nothing_is_committed(
    sample_config: Config,
) -> None:
    """C3534: with no other change the page put back leaves nothing to land: no commit, HEAD unchanged."""
    repo = sample_config.docs_repo
    run(sample_config)
    head = git(repo, "rev-parse", "HEAD").strip()
    gone = f"mirror/{SID}/projects/sample.docx.md"
    committed = _head_bytes(repo, gone)
    git(repo, "rm", "-q", gone)  # staged by hand too: the index is put back with the file
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is None
    assert git(repo, "rev-parse", "HEAD").strip() == head
    assert (repo / gone).read_bytes() == committed
    assert porcelain(repo) == ""


def test_a_put_back_that_fails_is_logged_as_a_count_never_its_argv_c3613(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 49 C3613, ruling 236: a put-back git refused logged its GitError whole, about 1 MB of
    pathspecs a run. It is a count, the first page and git's first stderr line; the commit is refused."""
    repo = sample_config.docs_repo
    run(sample_config)
    gone = f"mirror/{SID}/projects/sample.docx.md"
    (repo / gone).unlink()

    def overflow(_repo: Path, paths: list[str]) -> list[str]:
        raise cycle_mod.GitError(
            ["checkout", "-q", "HEAD", "--", *(f":(literal){p}" for p in paths * 500)],
            127,
            "[Errno 7] Argument list too long: 'git'\nmore",
        )

    monkeypatch.setattr(cycle_mod.gitops, "restore_from_head", overflow)
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    assert report.commit_sha is None
    said = [r.getMessage() for r in caplog.records if "could not be put back" in r.getMessage()]
    assert said == [
        f"1 mirror file deleted by hand could not be put back from the last commit (first: {gone}): git "
        "checkout failed (127): [Errno 7] Argument list too long: 'git'; the next sync tries again"
    ]


def test_a_staged_deletion_of_a_page_this_sync_wrote_again_commits_as_a_change_c3639(
    sample_config: Config, local_source_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 49 C3639, ruling 236: a page deleted by ``git rm`` and written again by this sync from its
    edited source was taken for a page deleted by hand and put back from HEAD over the new bytes, under a
    ``1m`` subject whose commit held no change. Only a path with no entry on disk is a deletion: the page
    commits as ``M`` with the new text, and no "deleted by hand" WARNING is logged."""
    repo = sample_config.docs_repo
    run(sample_config)
    page = f"mirror/{SID}/projects/sample.txt.md"
    git(repo, "rm", "-q", page)
    (local_source_dir / "projects" / "sample.txt").write_text("edited after the git rm\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert _mirror_name_status(repo) == [f"M\t{page}"]
    assert b"edited after the git rm" in _head_bytes(repo, page)
    assert (repo / page).read_bytes() == _head_bytes(repo, page)
    assert git(repo, "log", "-1", "--format=%s").strip() == f"sync: 0a 1m 0r 0d {SID}"
    assert not any("deleted by hand" in r.getMessage() for r in caplog.records)
    assert porcelain(repo) == ""


def test_a_page_the_run_renames_is_still_deleted_when_it_was_also_deleted_by_hand(
    sample_config: Config, local_source_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """C3534's sibling: a deletion the run accounts for (a rename's old path) is committed, never put back."""
    repo = sample_config.docs_repo
    run(sample_config)
    old = f"mirror/{SID}/projects/sample.pptx.md"
    new = f"mirror/{SID}/projects/acme/q3-deck.pptx.md"
    (repo / old).unlink()
    (local_source_dir / "projects" / "sample.pptx").rename(
        local_source_dir / "projects" / "acme" / "Q3 Deck.pptx"
    )
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert not (repo / old).exists() and (repo / new).is_file()
    assert sorted(_mirror_name_status(repo)) == [f"A\t{new}", f"D\t{old}"]
    assert git(repo, "log", "-1", "--format=%s").strip() == f"sync: 0a 0m 1r 0d {SID}"
    assert not any("deleted by hand" in r.getMessage() for r in caplog.records)


def test_a_page_recovery_removes_is_counted_in_the_subject_it_is_committed_under(
    sample_config: Config,
) -> None:
    """C3534, ruling 224: the subject counts every mirror page the commit deletes. A page no output row owns,
    committed by hand, is removed by recovery's repair; the commit said ``0d`` over its ``D``."""
    repo = sample_config.docs_repo
    run(sample_config)
    stray = f"mirror/{SID}/projects/stray.md"
    (repo / stray).write_text("# stray\n", encoding="utf-8")
    git(repo, "add", stray)
    git(repo, "commit", "-q", "-m", "manual: a page no source holds")
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert not (repo / stray).exists()
    assert _mirror_name_status(repo) == [f"D\t{stray}"]
    assert git(repo, "log", "-1", "--format=%s").strip() == f"sync: 0a 0m 0r 1d {SID}"


def test_a_walk_that_times_out_on_a_privacy_prompt_tombstones_nothing(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Field report N8: a listing macOS holds for an Allow prompt ends at its time limit as an incomplete
    source with a "click Allow" alarm. Nothing under the unlisted folder is read as gone."""
    assert run(sample_config).commit_sha is not None
    with Manifest(sample_config.state_paths.db) as m:
        before = {r.stable_id: r.state for r in m.iter_items("local-fixture")}
    assert before and RowState.TOMBSTONE not in before.values()
    real = al._list_dir
    release = threading.Event()

    def held(path: Path, *, dir_dataless: bool) -> list[os.DirEntry[str]]:
        if path == local_source_dir / "projects":
            release.wait(5.0)
        return real(path, dir_dataless=dir_dataless)

    monkeypatch.setattr(al, "_list_dir", held)
    monkeypatch.setattr(al, "LISTING_TIMEOUT_S", 0.2, raising=False)
    try:
        report = run(sample_config)
    finally:
        release.set()
    src = report.sources[0]
    assert not src.enumeration_complete
    assert any("click Allow" in a for a in src.alarms), src.alarms
    assert not any(c.op.value == "D" for c in report.changes), report.changes
    with Manifest(sample_config.state_paths.db) as m:
        after = {r.stable_id: r.state for r in m.iter_items("local-fixture")}
    assert after == before


def test_a_held_walk_fetches_nothing_under_the_held_root(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Field N8 review: once a walk times out, a fetch would lstat and read under the root macOS is holding
    and wait as the walk did. The pass fetches nothing, the pending row stays queued, and the pass is recorded
    as held (next-step says click Allow)."""
    assert run(sample_config).commit_sha is not None
    with Manifest(sample_config.state_paths.db) as m:
        sid = next(r.stable_id for r in m.iter_items("local-fixture") if not r.is_dir)
        m.set_verdict("local-fixture", sid, Verdict.DEFERRED)
    real = al._list_dir
    release = threading.Event()
    fetched: list[Path] = []

    def held(path: Path, *, dir_dataless: bool) -> list[os.DirEntry[str]]:
        if path == local_source_dir / "projects":
            release.wait(5.0)
        return real(path, dir_dataless=dir_dataless)

    def blocked(src: Path, dest: Path, budget: object) -> object:
        fetched.append(src)
        release.wait(5.0)
        raise AssertionError("fetched under a held root")

    monkeypatch.setattr(al, "_list_dir", held)
    monkeypatch.setattr(al, "materialise", blocked)
    monkeypatch.setattr(al, "LISTING_TIMEOUT_S", 0.2, raising=False)
    try:
        report = run(sample_config)
    finally:
        release.set()
    assert fetched == []
    assert any("click Allow" in a for a in report.sources[0].alarms), report.sources[0].alarms
    with Manifest(sample_config.state_paths.db) as m:
        row = m.get_item("local-fixture", sid)
        last = m.last_source_pass("local-fixture")
    assert row is not None and row.last_verdict is Verdict.DEFERRED
    assert last is not None and (last.skipped_reason or "").startswith(cycle_mod.LISTING_HELD)


def test_a_held_root_read_ends_in_the_same_click_allow_pass(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Field N8 review: the root's own metadata reads (lstat, volume UUID) share the listings' time limit, so
    a prompt holding them ends in the click-Allow pass instead of a sync that never returns.  The read is held
    for two minutes and the sync must end within one: a gap no loaded Mac closes (B13 round 4 Q82; held for
    5 s against a 4 s bound, it failed at 50 to 70 runnable processes per core)."""
    assert run(sample_config).commit_sha is not None
    release = threading.Event()
    real = al.volume_uuid

    def held(path: Path) -> str:
        release.wait(120.0)
        return real(path)

    monkeypatch.setattr(al, "volume_uuid", held)
    monkeypatch.setattr(al, "LISTING_TIMEOUT_S", 0.2, raising=False)
    started = time.monotonic()
    try:
        report = run(sample_config)
    finally:
        release.set()
    assert time.monotonic() - started < 60.0, "the sync waited out the held read"
    src = report.sources[0]
    assert not src.enumeration_complete and any("click Allow" in a for a in src.alarms), src.alarms
    assert not any(c.op.value == "D" for c in report.changes), report.changes


# ---------------------------------------------------------------------------------------------------------
# performance paths: H0 fast path, batched writes, the land gate on a clean tree; inbox (name, size) dedup
# ---------------------------------------------------------------------------------------------------------


def test_noop_cycle_takes_the_h0_fast_path_for_every_file(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run(sample_config).commit_sha is not None
    upserted: list[int] = []
    touched: list[int] = []
    real_many, real_touch = Manifest.upsert_observed_many, Manifest.touch_observed

    def many(self: Manifest, observations: Any, **kw: Any) -> None:
        upserted.append(len(observations))
        real_many(self, observations, **kw)

    def touch(self: Manifest, source_id: str, ids: Any, **kw: Any) -> int:
        n = real_touch(self, source_id, ids, **kw)
        touched.append(n)
        return n

    monkeypatch.setattr(Manifest, "upsert_observed_many", many)
    monkeypatch.setattr(Manifest, "touch_observed", touch)
    noop = run(sample_config)
    assert noop.exit_code == 0 and noop.commit_sha is None
    files = sum(1 for p in local_source_dir.rglob("*") if p.is_file() and not p.name.startswith("~$"))
    assert upserted == [0] and touched == [files]  # nothing decoded or rewritten, every row stamped
    with Manifest(sample_config.state_paths.db) as m:
        rows = [r for r in m.iter_items(SID) if not r.is_dir]
        run_id = m.last_runs(1)[0][0]
    assert {r.last_seen_run for r in rows} == {run_id} and {r.last_verdict for r in rows} == {
        Verdict.UNCHANGED
    }
    # an edit after the fast pass is still seen (stat tuple moved) and published
    (local_source_dir / "projects" / "sample.md").write_text("# Sample\n\nedited after a fast pass\n")
    edited = run(sample_config)
    assert edited.commit_sha is not None and upserted[-1] == 1


def test_land_gate_is_skipped_only_when_nothing_can_land(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentsync import lints  # noqa: PLC0415

    gates: list[int] = []
    real = lints.run_land_gate

    def spy(repo: Path, changed: Any, **kwargs: Any) -> Any:
        gates.append(len(changed))
        return real(repo, changed, **kwargs)

    monkeypatch.setattr(lints, "run_land_gate", spy)
    run(sample_config)
    assert len(gates) == 1  # first sync: content to land
    run(sample_config)
    assert len(gates) == 1  # clean POLL: nothing would be committed, no gate
    run(sample_config, mode=CycleMode.RECONCILE)
    assert len(gates) == 2  # RECONCILE always runs it
    (sample_config.docs_repo / "mirror" / "hand-edit.md").write_text("x\n")  # dirty tree, no change reported
    report = run(sample_config)
    assert len(gates) == 3 and report.commit_sha is None


def _blocked_runs_then_a_clean_one(
    config: Config, source: Path, *, undo: bool
) -> tuple[list[int], CycleReport]:
    """Run 1 lands; runs 2 and 3 are clean polls; a hand edit of one page blocks runs 4 and 5, which change
    ``sample.txt`` and ``sample.md``; the edit is put back (with ``undo`` run 4's page too), then run 6."""
    repo = config.docs_repo
    run(config)
    run(config)
    run(config)
    pages = {p.name: p for p in (repo / "mirror").rglob("*.md")}
    hand = pages["sample.csv.md"]
    hand.write_text(hand.read_text(encoding="utf-8") + "edited by hand\n", encoding="utf-8")
    blocked = []
    for name in ("sample.txt", "sample.md"):
        (source / "projects" / name).write_text(f"{name} changed in a blocked run\n", encoding="utf-8")
        report = run(config)
        assert report.commit_sha is None and any(f.blocking for f in report.lint_findings), report
        blocked.append(report.run_id)
    restore = [hand.relative_to(repo).as_posix()]
    if undo:
        restore.append(pages["sample.txt.md"].relative_to(repo).as_posix())
    subprocess.run(["git", "-C", str(repo), "checkout", "--", *restore], check=True)
    return blocked, run(config)


def test_a_commit_counts_and_names_the_blocked_runs_whose_pages_it_lands_c3228(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 47 C3228, ruling 212: a run the land gate blocks keeps its changes' rows, but the next run's
    commit, which holds their pages, was titled from its own changes alone, ``sync: 0a 0m 0r 0d``. It counts
    them, net per page, and names those runs in its body, never with an ``Agentsync-Run`` key, and the
    CHANGELOG they already wrote gets no second line."""
    blocked, report = _blocked_runs_then_a_clean_one(sample_config, local_source_dir, undo=False)
    assert blocked == [4, 5]
    assert report.commit_sha is not None and report.changes == ()
    assert report.carried_runs == (4, 5) and len(report.carried) == 2
    repo = sample_config.docs_repo
    subject, body = git(repo, "log", "-1", "--format=%s%n%b").split("\n", 1)
    assert subject == "sync: 0a 2m 0r 0d local-fixture"
    assert "carried from blocked runs 4-5: local-fixture 0a 2m 0r 0d" in body.splitlines(), body
    assert [x for x in body.splitlines() if x.startswith("Agentsync-Run:")] == [
        f"Agentsync-Run: {report.run_id}"
    ]
    detail = "".join(p.read_text(encoding="utf-8") for p in sorted((repo / "CHANGELOG").glob("*.md")))
    for carried in report.carried:  # run 4's or run 5's M line, and no other
        assert detail.count(f"- M `{carried.path}`") == 1, (carried.path, detail)
    assert f"run {report.run_id}" not in (repo / "CHANGELOG.md").read_text(encoding="utf-8") + detail


def _net_row(op: str, path: str, prev: str | None = None) -> MirrorChange:
    return MirrorChange(ChangeOp(op), path, "contoso", f"id-{prev or path}", prev_path=prev)


@pytest.mark.parametrize(
    ("rows", "want"),
    [
        ([("A", "a"), ("M", "a")], [("A", "a", None)]),
        ([("A", "a"), ("D", "a")], []),
        ([("M", "a"), ("D", "a")], [("D", "a", None)]),
        ([("D", "a"), ("A", "a")], [("M", "a", None)]),
        ([("A", "a"), ("R", "b", "a")], [("A", "b", None)]),
        ([("R", "b", "a"), ("M", "b")], [("R", "b", "a")]),
        ([("R", "b", "a"), ("R", "c", "b")], [("R", "c", "a")]),
        ([("R", "b", "a"), ("R", "a", "b")], [("M", "a", None)]),  # moved back: a change, never a→a
        ([("R", "a", "x"), ("D", "a"), ("A", "a")], [("D", "x", None), ("A", "a", None)]),  # x's delete kept
        ([("R", "a", "x"), ("D", "a")], [("D", "x", None)]),
    ],
    ids=[
        "add-change",
        "add-delete",
        "change-delete",
        "delete-add",
        "add-rename",
        "rename-change",
        "rename-rename",
        "rename-back",
        "rename-delete-add",
        "rename-delete",
    ],
)
def test_blocked_runs_changes_net_per_page_c3228(
    rows: list[tuple[str, ...]], want: list[tuple[str, str, str | None]]
) -> None:
    """B13 round 47 C3228: the blocked runs' changes count once per page, net. A page renamed away and back
    is a change at most (the dirty filter drops it when its bytes are HEAD's), and a page renamed onto a
    path, deleted, and added there again keeps the old path's delete."""
    net = cycle_mod._net_changes([_net_row(*r) for r in rows])
    assert sorted((c.op.value, c.path, c.prev_path) for c in net) == sorted(want)


@pytest.mark.parametrize(
    ("rows", "want"),
    [
        (
            [(1, "R", "b", "a"), (2, "R", "c", "b"), (3, "R", "d", "c")],
            [("R", "d", "a", (1, 2, 3))],
        ),
        ([(1, "A", "a"), (2, "R", "b", "a")], [("A", "b", None, (1, 2))]),
        ([(1, "R", "b", "a"), (2, "D", "b")], [("D", "a", None, (1, 2))]),
        ([(1, "A", "a"), (2, "M", "a")], [("A", "a", None, (1, 2))]),
        ([(1, "D", "a"), (2, "A", "a")], [("M", "a", None, (1, 2))]),
        ([(1, "A", "a"), (2, "D", "a")], []),
        ([(1, "M", "x"), (2, "M", "y")], [("M", "x", None, (1,)), ("M", "y", None, (2,))]),
    ],
    ids=["rename-chain", "add-rename", "rename-delete", "add-change", "delete-add", "add-delete", "apart"],
)
def test_a_net_change_names_every_run_it_passed_through_c3445(
    rows: list[tuple[Any, ...]], want: list[tuple[str, str, str | None, tuple[int, ...]]]
) -> None:
    """B13 round 48 C3445, ruling 224: the runs a commit names were found again by matching the net change's
    paths, so a rename chain a→b→c→d named runs 1 and 3, an add then a rename only the renaming run and a
    rename then a delete only the renaming one. Each net change keeps every run it passed through, and the
    changes alone are :func:`_net_changes`'s, unchanged."""
    pairs = cycle_mod._net_changes_runs([(r[0], _net_row(*r[1:])) for r in rows])
    got = sorted((c.op.value, c.path, c.prev_path, tuple(sorted(runs))) for c, runs in pairs)
    assert got == sorted(want)
    alone = cycle_mod._net_changes([_net_row(*r[1:]) for r in rows])
    assert [c for c, _ in pairs] == alone


def test_a_page_a_blocked_run_added_and_this_run_edited_is_an_add_in_the_subject_c3443(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 48 C3443, ruling 224: a page a blocked run added and the landing run edited was titled
    ``sync: 0a 1m 0r 0d`` over its ``A``: the blocked add was dropped for any page this run changed. The
    subject nets the blocked rows with this run's changes against HEAD; the report keeps this run's ``M``."""
    repo = sample_config.docs_repo
    run(sample_config)
    run(sample_config)
    pages = {p.name: p for p in (repo / "mirror").rglob("*.md")}
    hand = pages["sample.csv.md"]
    hand.write_text(hand.read_text(encoding="utf-8") + "edited by hand\n", encoding="utf-8")
    new = local_source_dir / "projects" / "newpage.md"
    new.write_text("# New page\n\nfirst\n", encoding="utf-8")
    blocked = run(sample_config)
    assert blocked.commit_sha is None and [c.op for c in blocked.changes] == [ChangeOp.ADDED]
    subprocess.run(["git", "-C", str(repo), "checkout", "--", hand.relative_to(repo).as_posix()], check=True)
    new.write_text("# New page\n\nsecond\n", encoding="utf-8")
    report = run(sample_config)
    assert report.commit_sha is not None
    assert [c.op for c in report.changes] == [ChangeOp.MODIFIED]
    page = f"mirror/{SID}/projects/newpage.md"
    assert _mirror_name_status(repo) == [f"A\t{page}"]
    assert git(repo, "log", "-1", "--format=%s").strip() == f"sync: 1a 0m 0r 0d {SID}"


def test_a_blocked_change_undone_by_git_checkout_is_not_carried_c3228(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 47 C3228, ruling 212: only the blocked runs' pages the commit still holds are counted: one
    put back by ``git checkout`` is not, and the run that made only that change is not named."""
    _blocked, report = _blocked_runs_then_a_clean_one(sample_config, local_source_dir, undo=True)
    assert report.carried_runs == (5,) and [c.op for c in report.carried] == [ChangeOp.MODIFIED]
    subject, body = git(sample_config.docs_repo, "log", "-1", "--format=%s%n%b").split("\n", 1)
    assert subject == "sync: 0a 1m 0r 0d local-fixture"
    assert "carried from blocked run 5: local-fixture 0a 1m 0r 0d" in body.splitlines(), body


def test_a_hand_commit_with_a_run_trailer_moves_the_tag_and_the_numbers_and_says_why_c3540(
    sample_config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 48 C3540, ruling 224: a hand-made commit whose message carries ``Agentsync-Run: 900`` moved
    the published tag and made the next run 901, both by rule (the trailer is how agentsync knows its own
    commit after a crash; P137 never reuses a recorded number), with a WARNING that named neither the commit
    nor the trailer. Both lines now say it."""
    repo = sample_config.docs_repo
    run(sample_config)
    run(sample_config)
    tagged = git(repo, "rev-parse", "published^{commit}").strip()
    git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "made by hand",
        "-m",
        "Agentsync-Run: 900",
    )
    head = git(repo, "rev-parse", "HEAD").strip()
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    assert report.run_id == 901
    said = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert (
        f"run numbers continue after run 900, the Agentsync-Run trailer of commit {head[:12]} "
        "(the manifest's last run was 2)"
    ) in said, said
    assert (
        f"published tag moved to HEAD {head[:12]} (it lagged at {tagged[:12]}): HEAD's message carries "
        "Agentsync-Run: 900"
    ) in said, said
    assert git(repo, "rev-parse", "published^{commit}").strip() == head


def test_a_new_start_continues_the_numbers_with_no_warning_c3540(
    sample_config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """C3540: E9's new start (no runs in the manifest) continues the repo's numbers quietly (B37)."""
    run(sample_config)
    db = sample_config.state_paths.db
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    heartbeat = sample_config.state_paths.heartbeat
    heartbeat.rename(heartbeat.with_name("heartbeat.kept.json"))
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    assert report.run_id == 2
    assert not any("run numbers continue" in r.getMessage() for r in caplog.records)


def test_a_crashed_run_after_a_blocked_one_forgets_only_its_own_rows_c3411(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 48 C3411, ruling 224: the run after a crash carried the crashed run's changes and then
    forgot every run's rows up to it, a blocked run's too, so its commit landed the blocked run's page with no
    count and no name (C3228 again). Only the crashed run's own rows are forgotten."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    pages = {p.name: p for p in (repo / "mirror").rglob("*.md")}
    hand = pages["sample.csv.md"]
    hand.write_text(hand.read_text(encoding="utf-8") + "edited by hand\n", encoding="utf-8")
    (local_source_dir / "projects" / "sample.txt").write_text("changed in a blocked run\n", encoding="utf-8")
    blocked = run(sample_config)
    assert blocked.run_id == 4 and blocked.commit_sha is None
    subprocess.run(["git", "-C", str(repo), "checkout", "--", hand.relative_to(repo).as_posix()], check=True)
    (local_source_dir / "projects" / "sample.md").write_text("changed in a crashed run\n", encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(cycle_mod.gitops, "commit_cycle", crash)
        with pytest.raises(Crash):
            run(sample_config)
    report = run(sample_config)
    assert report.run_id == 6 and report.commit_sha is not None
    assert report.carried_runs == (4,)
    subject, body = git(repo, "log", "-1", "--format=%s%n%b").split("\n", 1)
    assert subject == "sync: 0a 2m 0r 0d local-fixture"
    assert "carried from blocked run 4: local-fixture 0a 1m 0r 0d" in body.splitlines(), body
    held = git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()
    assert pages["sample.txt.md"].relative_to(repo).as_posix() in held, held


def test_a_run_that_failed_after_the_gate_is_carried_as_failed_never_as_blocked_c3444(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 48 C3444, ruling 222: every run that ended ``failed`` was carried as one the land gate
    blocked, so a commit that failed after the gate passed went into history as ``carried from blocked run``.
    A gate block is stored as ``land_gate_blocked: 1`` in the run's counts; any other failed run is carried
    as ``failed``, in the commit body and on the console."""
    repo = sample_config.docs_repo
    run(sample_config)
    (local_source_dir / "projects" / "sample.txt").write_text("changed in a failed run\n", encoding="utf-8")

    def refuse(*_a: object, **_k: object) -> None:
        raise OSError("the commit could not be made")

    with monkeypatch.context() as m:
        m.setattr(cycle_mod.gitops, "commit_cycle", refuse)
        failed = run(sample_config)
    assert failed.commit_sha is None and not failed.land_gate_blocked
    with Manifest(sample_config.state_paths.db) as man:
        assert man.failed_runs_by_cause(failed.run_id + 1) == [(failed.run_id, "failed")]
    report = run(sample_config)
    assert report.commit_sha is not None
    assert report.carried_runs == report.carried_failed_runs == (failed.run_id,)
    body = git(repo, "log", "-1", "--format=%b").splitlines()
    assert f"carried from failed run {failed.run_id}: local-fixture 0a 1m 0r 0d" in body, body
    assert not any(x.startswith("carried from blocked") for x in body), body
    capsys.readouterr()
    cli._print_report(report)
    line = capsys.readouterr().out.splitlines()[0]
    assert line.endswith(
        f"0 changes this run; 1 mirror page from failed run {failed.run_id} lands in this commit"
    ), line


def test_the_carried_notes_say_each_cause_apart_c3444() -> None:
    """C3444: with blocked and failed runs both carried, one line per cause and source, never one span."""
    a, b, c = (_net_row("M", p) for p in ("a", "b", "c"))
    causes = {4: "blocked", 5: "blocked", 6: "failed"}
    assert cycle_mod._carried_notes([(a, {4}), (b, {5}), (c, {6})], causes) == [
        "carried from blocked runs 4-5: contoso 0a 2m 0r 0d",
        "carried from failed run 6: contoso 0a 1m 0r 0d",
    ]


def test_a_blocked_run_whose_only_page_a_failed_run_changed_again_is_still_named_c3444() -> None:
    """C3444 with C3445: blocked run 4 changed x, failed run 5 changed x again; the page took run 5's cause,
    so run 4, whose change this commit lands, was named on no line. Each run is named under its own cause."""
    x = _net_row("M", "x")
    assert cycle_mod._carried_notes([(x, {4, 5})], {4: "blocked", 5: "failed"}) == [
        "carried from blocked run 4: contoso 0a 1m 0r 0d",
        "carried from failed run 5: contoso 0a 1m 0r 0d",
    ]


def _hand_edit(repo: Path) -> str:
    """Edit ``sample.csv.md`` by hand, which blocks the land gate; its path, for ``git checkout`` after."""
    hand = next(p for p in (repo / "mirror").rglob("sample.csv.md"))
    hand.write_text(hand.read_text(encoding="utf-8") + "edited by hand\n", encoding="utf-8")
    return hand.relative_to(repo).as_posix()


def _undo(repo: Path, *rels: str) -> None:
    subprocess.run(["git", "-C", str(repo), "checkout", "--", *rels], check=True)


def test_a_page_a_blocked_run_changed_and_the_person_deleted_is_put_back_c3534(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 48 C3534, ruling 224: a page a blocked run rewrote was "accounted for" by that run's
    ``MODIFIED`` row, so once deleted by hand it was committed as a deletion under ``sync: 0a 1m 0r 0d``
    while its row stayed live. Only a delete's path or a rename's old path accounts for a removal: the page is
    put back as its row's current output, rebuilt from the converter cache (C3655), and the commit holds it
    as the blocked run's ``M``, never a deletion."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    head = git(repo, "rev-parse", "HEAD").strip()
    hand = _hand_edit(repo)
    page = f"mirror/{SID}/projects/sample.txt.md"
    committed = _head_bytes(repo, page)
    (local_source_dir / "projects" / "sample.txt").write_text("changed in a blocked run\n", encoding="utf-8")
    blocked = run(sample_config)
    assert blocked.commit_sha is None and [c.path for c in blocked.changes] == [page]
    _undo(repo, hand)
    (repo / page).unlink()
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    # B13 round 49 C3655, ruling 236: put back as the row's current output, never HEAD's older copy
    assert b"changed in a blocked run" in (repo / page).read_bytes()
    assert (repo / page).read_bytes() == _head_bytes(repo, page) != committed
    assert git(repo, "log", "-1", "--format=%s").strip() == f"sync: 0a 1m 0r 0d {SID}"
    assert "carried from blocked run" in git(repo, "log", "-1", "--format=%B")
    assert git(repo, "log", "--name-status", "--format=", f"{head}..HEAD", "--", "mirror").split() == [
        "M",
        page,
    ]
    assert porcelain(repo) == ""


def test_a_page_a_blocked_run_changed_with_no_cache_copy_is_put_back_from_head_and_fetched_again_c3655(
    sample_config: Config, local_source_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 49 C3655, ruling 236: when the converter cache cannot rebuild a page a blocked run rewrote
    and the person deleted, the page is HEAD's copy (never left deleted, which refuses the whole commit), its
    item is MAYBE_CHANGED, the WARNING says it is not yet the source's latest version, and the next sync
    commits the new text."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    hand = _hand_edit(repo)
    page = f"mirror/{SID}/projects/sample.txt.md"
    committed = _head_bytes(repo, page)
    (local_source_dir / "projects" / "sample.txt").write_text("changed in a blocked run\n", encoding="utf-8")
    blocked = run(sample_config)
    assert blocked.commit_sha is None and [c.path for c in blocked.changes] == [page]
    _undo(repo, hand)
    (repo / page).unlink()
    shutil.rmtree(sample_config.cache_dir)
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    assert report.exit_code == 0
    assert (repo / page).read_bytes() == committed == _head_bytes(repo, page)
    said = [r.getMessage() for r in caplog.records if "deleted by hand" in r.getMessage()]
    assert said == [
        f"{SID}: {page} was deleted by hand; restored from the last commit, which is not yet its source's "
        "latest version; the next sync fetches it again (to drop a page, exclude its source file)"
    ]
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, "projects/sample.txt")
        assert row is not None and row.last_verdict is Verdict.MAYBE_CHANGED
    again = run(sample_config)
    assert again.exit_code == 0 and again.commit_sha is not None
    assert b"changed in a blocked run" in _head_bytes(repo, page)
    assert (repo / page).read_bytes() == _head_bytes(repo, page)
    assert _mirror_name_status(repo) == [f"M\t{page}"]


_NEW_PAGE = f"mirror/{SID}/projects/contoso-new.txt.md"
_REBUILT = (
    "was deleted by hand; rebuilt as its source's current version from the converter cache (to drop a page, "
    "exclude its source file)"
)


def _blocked_add(sample_config: Config, local_source_dir: Path, *, edit_new: bool = False) -> tuple[str, int]:
    """Three runs, then a run the land gate blocks (a hand edit of ``sample.csv.md``) that adds a page HEAD
    never held; with ``edit_new``, the new page is edited by hand too and a second blocked run names it. The
    hand edit of ``sample.csv.md`` undone: the hand edit's path and the first blocked run's id."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    hand = _hand_edit(repo)
    (local_source_dir / "projects" / "contoso-new.txt").write_text("A new Contoso note.\n", encoding="utf-8")
    blocked = run(sample_config)
    assert blocked.commit_sha is None and _NEW_PAGE in [c.path for c in blocked.changes]
    assert git(repo, "ls-tree", "--name-only", "HEAD", "--", _NEW_PAGE).strip() == ""
    if edit_new:
        new = repo / _NEW_PAGE
        new.write_text(new.read_text(encoding="utf-8") + "edited by hand\n", encoding="utf-8")
        again = run(sample_config)
        assert again.commit_sha is None and again.land_gate_blocked
        new.write_bytes(new.read_bytes().replace(b"edited by hand\n", b""))
    _undo(repo, hand)
    return hand, blocked.run_id


def _assert_new_page_back(sample_config: Config, report: CycleReport, blocked_run: int | None) -> None:
    repo = sample_config.docs_repo
    assert report.exit_code == 0 and report.commit_sha is not None
    with Manifest(sample_config.state_paths.db) as m:
        out = m.output_by_path(_NEW_PAGE)
    assert out is not None and out.page_sha256 == hashlib.sha256((repo / _NEW_PAGE).read_bytes()).hexdigest()
    assert (repo / _NEW_PAGE).read_bytes() == _head_bytes(repo, _NEW_PAGE)
    assert git(repo, "log", "-1", "--format=%s").strip() == f"sync: 1a 0m 0r 0d {SID}"
    if blocked_run is not None:
        assert f"carried from blocked run {blocked_run}" in git(repo, "log", "-1", "--format=%B")
    assert _mirror_name_status(repo) == [f"A\t{_NEW_PAGE}"]
    assert porcelain(repo) == ""


@pytest.mark.parametrize("edit_new", [False, True], ids=["moved-out", "hand-edited-then-moved-out"])
def test_a_blocked_runs_new_page_moved_out_by_hand_is_rebuilt_and_committed_as_an_add_c3912(
    sample_config: Config, local_source_dir: Path, caplog: pytest.LogCaptureFixture, edit_new: bool
) -> None:
    """B13 round 50 C3912, ruling 256: a page a blocked run added was an untracked file, so once moved out by
    hand git reported no ``D``, nothing put it back, its item stayed live and unchanged and the next commit
    read ``sync: 0a 0m 0r 0d``, the page in neither the work tree nor history. It is rebuilt from the
    converter cache with the WARNING, and the commit lands the blocked run's add."""
    _hand, blocked_run = _blocked_add(sample_config, local_source_dir, edit_new=edit_new)
    (sample_config.docs_repo / _NEW_PAGE).unlink()
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"{SID}: {_NEW_PAGE} ")]
    assert said == [f"{SID}: {_NEW_PAGE} {_REBUILT}"], said
    _assert_new_page_back(sample_config, report, blocked_run)


def test_a_moved_out_new_page_with_no_cache_copy_is_left_for_the_next_sync_to_convert_c3912(
    sample_config: Config, local_source_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 50 C3912: with no converter cache copy and no committed one, the page stays absent this run,
    its item turns MAYBE_CHANGED and the WARNING says the next sync converts it again, never ``restored from
    the last commit``; the next sync commits it as an add."""
    repo = sample_config.docs_repo
    _blocked_add(sample_config, local_source_dir)
    (repo / _NEW_PAGE).unlink()
    shutil.rmtree(sample_config.cache_dir)
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    assert report.exit_code == 0 and not (repo / _NEW_PAGE).exists()
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"{SID}: {_NEW_PAGE} ")]
    assert said == [
        f"{SID}: {_NEW_PAGE} was deleted by hand and has no committed copy; it could not be rebuilt from the "
        "converter cache, so the next sync converts its source again"
    ], said
    assert not any("restored from the last commit" in r.getMessage() for r in caplog.records)
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, "projects/contoso-new.txt")
        assert row is not None and row.last_verdict is Verdict.MAYBE_CHANGED
    _assert_new_page_back(sample_config, run(sample_config), None)


def test_a_reconcile_heals_a_new_page_a_zero_changes_commit_already_lost_c3912(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 50 C3912: a home already hit, whose blocked rows a ``0 changes`` run cleared, has no failed
    run to name the page: a POLL cannot find it, and a RECONCILE, which sweeps every live output row,
    rebuilds it and commits it as an add."""
    repo = sample_config.docs_repo
    _hand, blocked_run = _blocked_add(sample_config, local_source_dir)
    (repo / _NEW_PAGE).unlink()
    with Manifest(sample_config.state_paths.db) as m:
        m.clear_run_changes(blocked_run)  # today's 0-changes commit cleared them
    run(sample_config)
    assert not (repo / _NEW_PAGE).exists()
    _assert_new_page_back(sample_config, run(sample_config, mode=CycleMode.RECONCILE), None)


def test_a_moved_out_new_page_whose_source_was_deleted_is_not_brought_back_c3912(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 50 C3912: the rebuild keys on a current output row of a live item, never the stale blocked
    add, so a page whose source file is gone since stays gone."""
    repo = sample_config.docs_repo
    _blocked_add(sample_config, local_source_dir)
    (repo / _NEW_PAGE).unlink()
    (local_source_dir / "projects" / "contoso-new.txt").unlink()
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, "projects/contoso-new.txt")
        assert row is not None
        m.set_state(SID, row.stable_id, RowState.TOMBSTONE, None)  # its deletion, output row left behind
    report = run(sample_config)
    assert report.exit_code == 0
    assert not (repo / _NEW_PAGE).exists()
    assert git(repo, "ls-tree", "--name-only", "HEAD", "--", _NEW_PAGE).strip() == ""
    assert porcelain(repo) == ""


@pytest.mark.parametrize("head", ["argv-limit", "unreadable"])
def test_a_reconcile_over_hand_deleted_committed_pages_puts_every_one_back_rc1129(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, head: str
) -> None:
    """Release candidate 2026-11-29 (the C3912 range's verification): a RECONCILE asked HEAD about every
    missing page in one argv, so past the argv limit (about 6,000 pages) git's error read as "HEAD holds
    none": no page was put back, two false "has no committed copy" WARNINGs each, and the commit refused. The
    lookup is batched, and a HEAD that cannot be read takes no page for one HEAD never held: HEAD's copies
    come back."""
    repo = sample_config.docs_repo
    assert run(sample_config).exit_code == 0
    listed = git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", f"mirror/{SID}")
    pages = [p for p in listed.split("\0") if p.endswith(".md")]
    assert len(pages) >= 3, pages
    for gone in pages:
        (repo / gone).unlink()
    real = cycle_mod.gitops.run_git

    def limited(repo_: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        if args[:4] == ("ls-tree", "-r", "-z", "--name-only") and len(args) - args.index("--") - 1 > 1:
            raise cycle_mod.GitError(list(args), 127, "[Errno 7] Argument list too long: 'git'")
        return real(repo_, *args, check=check)

    def unreadable(_repo: Path, _paths: list[str]) -> set[str]:
        raise cycle_mod.GitError(["ls-tree"], 128, "fatal: unable to read tree")

    if head == "argv-limit":
        monkeypatch.setattr(cycle_mod.gitops, "_ARGV_SPEC_BYTES", 1)  # one pathspec a batch
        monkeypatch.setattr(cycle_mod.gitops, "run_git", limited)
    else:
        monkeypatch.setattr(cycle_mod.gitops, "head_files", unreadable)
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config, mode=CycleMode.RECONCILE)
    assert not any("has no committed copy" in r.getMessage() for r in caplog.records)
    assert all((repo / p).exists() for p in pages), [p for p in pages if not (repo / p).exists()]
    assert report.exit_code == 0, report


def _blocked_rewrite_then_deleted(sample_config: Config, local_source_dir: Path) -> tuple[str, bytes]:
    """Three runs, a blocked run rewriting ``sample.txt.md``, the hand edit undone, then the page deleted by
    hand: its path and HEAD's (older) bytes."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    hand = _hand_edit(repo)
    page = f"mirror/{SID}/projects/sample.txt.md"
    committed = _head_bytes(repo, page)
    (local_source_dir / "projects" / "sample.txt").write_text("changed in a blocked run\n", encoding="utf-8")
    assert run(sample_config).commit_sha is None
    _undo(repo, hand)
    (repo / page).unlink()
    return page, committed


_BEHIND = (
    "was deleted by hand; restored from the last commit, which is not yet its source's latest version; the "
    "next sync fetches it again (to drop a page, exclude its source file)"
)


def _put_back_behind(
    sample_config: Config, page: str, committed: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """The page is HEAD's copy, said as behind its source, and its item is MAYBE_CHANGED."""
    repo = sample_config.docs_repo
    with caplog.at_level(logging.WARNING, logger="agentsync"):
        report = run(sample_config)
    assert report.exit_code == 0
    assert (repo / page).read_bytes() == committed
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"{SID}: {page} ")]
    assert said == [f"{SID}: {page} {_BEHIND}"], said
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, "projects/sample.txt")
        assert row is not None and row.last_verdict is Verdict.MAYBE_CHANGED


def test_a_cache_rebuild_that_raises_puts_back_heads_copy_and_fetches_again_c3655(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B13 round 49 C3655 review: a rebuild from the converter cache that raises leaves the page to HEAD's
    copy, its item MAYBE_CHANGED and the WARNING saying it is not yet the source's latest version."""
    page, committed = _blocked_rewrite_then_deleted(sample_config, local_source_dir)

    def broken(*_a: object, **_k: object) -> None:
        raise OSError("the cache could not be read")

    monkeypatch.setattr(cycle_mod, "_republish_from_cache", broken)
    _put_back_behind(sample_config, page, committed, caplog)


def test_heads_hashes_unreadable_put_back_heads_copy_and_fetch_again_c3655(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B13 round 49 C3655 review: when HEAD's hashes cannot be read (cut-off ``cat-file`` output is a
    GitError now), the code cannot know HEAD's copy is current: the page is HEAD's copy, said as behind its
    source, its item MAYBE_CHANGED, never the plain "restored from the last commit"."""
    page, committed = _blocked_rewrite_then_deleted(sample_config, local_source_dir)

    def unreadable(*_a: object, **_k: object) -> dict[str, str]:
        raise cycle_mod.GitError(["cat-file", "--batch"], 0, "cut-off output at byte 0")

    monkeypatch.setattr(cycle_mod.gitops, "head_blob_sha256s", unreadable)
    _put_back_behind(sample_config, page, committed, caplog)


_RESTORED_TAIL = "; to drop a page, exclude its source file"


def _restore_lines(repo: Path) -> list[str]:
    return [x for x in git(repo, "log", "-1", "--format=%b").splitlines() if "deleted by hand" in x]


def test_a_page_restored_in_a_blocked_run_is_named_in_the_commit_that_lands_it_c3714(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 49 C3714, ruling 236: a page put back in a run the land gate blocked was noted only in
    memory, so the commit that later landed that run's changes said nothing of it. Each restore is a row in
    ``run_restores``, and the landing commit names the blocked run, with no ``Agentsync-Run`` trailer for
    it."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    hand = _hand_edit(repo)
    gone = f"mirror/{SID}/projects/sample.docx.md"
    (repo / gone).unlink()
    (local_source_dir / "projects" / "sample.txt").write_text("changed in a blocked run\n", encoding="utf-8")
    blocked = run(sample_config)
    assert blocked.run_id == 4 and blocked.commit_sha is None and blocked.land_gate_blocked
    assert (repo / gone).is_file()
    with Manifest(sample_config.state_paths.db) as man:
        assert man.run_restores(4) == [(SID, gone)]
    _undo(repo, hand)
    report = run(sample_config)
    assert report.run_id == 5 and report.commit_sha is not None
    body = git(repo, "log", "-1", "--format=%b").splitlines()
    assert f"carried from blocked run 4: {SID} 0a 1m 0r 0d" in body, body
    assert _restore_lines(repo) == [
        f"{SID}: 1 mirror page deleted by hand was restored in blocked run 4{_RESTORED_TAIL}"
    ]
    assert [x for x in body if x.startswith("Agentsync-Run:")] == ["Agentsync-Run: 5"], body
    with Manifest(sample_config.state_paths.db) as man:
        assert man.run_restores(4) == []


def test_a_restore_in_a_run_with_nothing_to_land_leaves_no_stale_note_c3714(
    sample_config: Config, local_source_dir: Path
) -> None:
    """C3714: a run that puts a page back and ends unblocked with nothing to land makes no commit and no note
    (the accepted behavior) and clears its restore rows with its changes, so a later landing names none."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    (repo / f"mirror/{SID}/projects/sample.docx.md").unlink()
    idle = run(sample_config)
    assert idle.run_id == 4 and idle.commit_sha is None and not idle.land_gate_blocked
    with Manifest(sample_config.state_paths.db) as man:
        assert man.run_restores(4) == []
    (local_source_dir / "projects" / "sample.txt").write_text("changed later\n", encoding="utf-8")
    report = run(sample_config)
    assert report.commit_sha is not None
    assert _restore_lines(repo) == []


def test_a_blocked_runs_restore_an_older_build_landed_is_never_named_c3714(
    sample_config: Config, local_source_dir: Path
) -> None:
    """C3714: an older installed build's landing clears ``run_changes`` but not ``run_restores``; the
    restores are read only for the runs whose changes the landing carries, so no stale note follows."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    hand = _hand_edit(repo)
    (repo / f"mirror/{SID}/projects/sample.docx.md").unlink()
    (local_source_dir / "projects" / "sample.txt").write_text("changed in a blocked run\n", encoding="utf-8")
    blocked = run(sample_config)
    assert blocked.run_id == 4 and blocked.commit_sha is None
    _undo(repo, hand)
    conn = sqlite3.connect(sample_config.state_paths.db)
    conn.execute("DELETE FROM run_changes")  # what the older build's landing clears
    conn.commit()
    conn.close()
    report = run(sample_config)
    assert report.commit_sha is not None
    assert _restore_lines(repo) == []


def test_a_page_restored_in_a_run_that_failed_after_the_gate_is_named_under_failed_c3714(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C3714 with C3444: a run that fails after the put-back (its commit refused) is named under its own
    cause, ``failed run N``, in the commit that lands its changes."""
    repo = sample_config.docs_repo
    run(sample_config)
    (repo / f"mirror/{SID}/projects/sample.docx.md").unlink()
    (local_source_dir / "projects" / "sample.txt").write_text("changed in a failed run\n", encoding="utf-8")

    def refuse(*_a: object, **_k: object) -> None:
        raise OSError("the commit could not be made")

    with monkeypatch.context() as m:
        m.setattr(cycle_mod.gitops, "commit_cycle", refuse)
        failed = run(sample_config)
    assert failed.commit_sha is None and not failed.land_gate_blocked
    report = run(sample_config)
    assert report.commit_sha is not None
    body = git(repo, "log", "-1", "--format=%b").splitlines()
    assert f"carried from failed run {failed.run_id}: {SID} 0a 1m 0r 0d" in body, body
    assert _restore_lines(repo) == [
        f"{SID}: 1 mirror page deleted by hand was restored in failed run {failed.run_id}{_RESTORED_TAIL}"
    ]


def test_the_carried_restore_notes_count_a_page_once_per_line_and_say_each_cause_apart_c3714() -> None:
    """C3714: one line per cause and source; a page two blocked runs restored is one page on that line."""
    restores = {
        4: [("contoso", "a.md"), ("contoso", "b.md")],
        5: [("contoso", "a.md")],
        6: [("fabrikam", "c.md")],
    }
    causes = {4: "blocked", 5: "blocked", 6: "failed"}
    assert cycle_mod._carried_restore_notes(restores, causes) == [
        f"contoso: 2 mirror pages deleted by hand were restored in blocked runs 4-5{_RESTORED_TAIL}",
        f"fabrikam: 1 mirror page deleted by hand was restored in failed run 6{_RESTORED_TAIL}",
    ]


def test_a_blocked_rename_this_run_continues_counts_its_old_path_once_c3534(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 48 C3534 with C3443: the extra-delete count named only this run's and the carried changes'
    paths, so a blocked rename a→b that this run's edit of b continues (left out of the carried, netted into
    the subject) also counted a as an uncounted deletion: ``1r 1d`` for one renamed page. The paths the
    subject's netted changes name are never counted again."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    hand = _hand_edit(repo)
    src = local_source_dir / "projects"
    (src / "sample.txt").rename(src / "renamed.txt")
    blocked = run(sample_config)
    assert blocked.commit_sha is None and [c.op for c in blocked.changes] == [ChangeOp.RENAMED]
    _undo(repo, hand)
    (src / "renamed.txt").write_text("edited after the rename\n", encoding="utf-8")
    report = run(sample_config)
    assert report.commit_sha is not None and [c.op for c in report.changes] == [ChangeOp.MODIFIED]
    old, new = f"mirror/{SID}/projects/sample.txt.md", f"mirror/{SID}/projects/renamed.txt.md"
    assert sorted(_mirror_name_status(repo)) == [f"A\t{new}", f"D\t{old}"]
    assert git(repo, "log", "-1", "--format=%s").strip() == f"sync: 0a 0m 1r 0d {SID}"


def test_a_blocked_add_a_landed_crashed_commit_held_is_not_netted_again_c3443(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 48 C3443 with C3411: a blocked run's rows outlive a later run killed after its commit landed
    (only the crashed run's own rows are forgotten), and the subject netted that stale ``ADDED`` row with the
    next run's edit of the page: ``1a`` over an ``M``. Only blocked rows still uncommitted against HEAD are
    netted."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    hand = _hand_edit(repo)
    new = local_source_dir / "projects" / "newpage.md"
    new.write_text("# New page\n\nfirst\n", encoding="utf-8")
    blocked = run(sample_config)
    assert blocked.commit_sha is None and [c.op for c in blocked.changes] == [ChangeOp.ADDED]
    _undo(repo, hand)
    with monkeypatch.context() as m:
        m.setattr(cycle_mod.gitops, "tag_published", crash)
        with pytest.raises(Crash):
            run(sample_config)
    page = f"mirror/{SID}/projects/newpage.md"
    assert _mirror_name_status(repo) == [f"A\t{page}"]  # the killed run's commit landed
    new.write_text("# New page\n\nsecond\n", encoding="utf-8")
    report = run(sample_config)
    assert report.commit_sha is not None
    assert _mirror_name_status(repo) == [f"M\t{page}"]
    assert git(repo, "log", "-1", "--format=%s").strip() == f"sync: 0a 1m 0r 0d {SID}"


def test_every_run_a_carried_page_passed_through_is_named_under_its_own_cause_c3444(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 48 C3444 with C3445: a page took its latest run's cause, so blocked run 4, whose page failed
    run 5 changed again, was named only beside blocked run 6's page, which it never touched. Each cause's line
    counts the pages that passed through its runs and names those runs; the console counts each page once."""
    repo = sample_config.docs_repo
    for _ in range(3):
        run(sample_config)
    src = local_source_dir / "projects"
    hand = _hand_edit(repo)
    (src / "sample.txt").write_text("changed in blocked run 4\n", encoding="utf-8")
    assert run(sample_config).run_id == 4
    _undo(repo, hand)
    (src / "sample.txt").write_text("changed again in failed run 5\n", encoding="utf-8")

    def refuse(*_a: object, **_k: object) -> None:
        raise OSError("the commit could not be made")

    with monkeypatch.context() as m:
        m.setattr(cycle_mod.gitops, "commit_cycle", refuse)
        failed = run(sample_config)
    assert failed.run_id == 5 and failed.commit_sha is None and not failed.land_gate_blocked
    hand = _hand_edit(repo)
    (src / "sample.md").write_text("changed in blocked run 6\n", encoding="utf-8")
    assert run(sample_config).land_gate_blocked
    _undo(repo, hand)
    report = run(sample_config)
    assert report.run_id == 7 and report.commit_sha is not None
    body = git(repo, "log", "-1", "--format=%b").splitlines()
    assert [x for x in body if x.startswith("carried from")] == [
        "carried from blocked runs 4, 6: local-fixture 0a 2m 0r 0d",
        "carried from failed run 5: local-fixture 0a 1m 0r 0d",
    ], body
    assert git(repo, "log", "-1", "--format=%s").strip() == "sync: 0a 2m 0r 0d local-fixture"
    capsys.readouterr()
    cli._print_report(report)
    line = capsys.readouterr().out.splitlines()[0]
    assert line.endswith(
        "0 changes this run; 2 mirror pages from blocked runs 4, 6 and failed run 5 land in this commit"
    ), line


INBOX_SOURCE = """
[[source]]
id = "inbox"
kind = "inbox"
path = "{path}"
quiescence_s = 0
"""


def test_an_atomic_re_export_converts_within_one_interactive_sync(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Field N4: a writer that follows the contract (temp name, then rename) is converted by the sync that
    sees it, not the one after: an interactive sync waits once for the inbox to settle; launchd never does."""
    sleeps: list[float] = []
    start = time.time_ns()

    class FakeClockInbox(al.InboxArm):
        def __init__(self, cfg: Any) -> None:
            super().__init__(cfg)
            self._clock = lambda: start + int(sum(sleeps) * 1e9)
            self._sleep = sleeps.append

    monkeypatch.setattr(cycle_mod, "InboxArm", FakeClockInbox)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    config = config_with(
        tmp_path, local_source_dir, INBOX_SOURCE.format(path=inbox).replace("quiescence_s = 0", "")
    )
    page_rel = "mirror/inbox/export.md"

    def export(text: str) -> None:
        (inbox / "export.md.tmp").write_text(text, encoding="utf-8")
        (inbox / "export.md.tmp").rename(inbox / "export.md")
        nonlocal start
        start = time.time_ns()  # every export restarts the fake clock at the real one
        sleeps.clear()

    export("# Export\n\nfirst version\n")
    background = run(config, only=["inbox"])  # an explicit mode (launchd) never waits
    assert sleeps == []
    assert not next(s for s in background.sources if s.source_id == "inbox").enumeration_complete
    assert not (config.docs_repo / page_rel).exists()

    report = run(config, only=["inbox"], mode=None)
    assert report.exit_code == 0, report
    assert len(sleeps) == 1 and 0 < sleeps[0] <= 60
    assert next(s for s in report.sources if s.source_id == "inbox").enumeration_complete
    assert "first version" in page(config.docs_repo, page_rel)[1]

    export("# Export\n\nsecond version\n")  # the re-export: same name, a new inode
    report = run(config, only=["inbox"], mode=None)
    assert report.exit_code == 0, report
    assert len(sleeps) == 1
    assert "second version" in page(config.docs_repo, page_rel)[1]


@pytest.mark.parametrize("later", ["settles", "deleted", "head-moves", "by-job-deleted"])
def test_a_poll_new_start_keeps_the_page_of_an_inbox_file_still_settling(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    """B13 round 27 P117: the person's new start under ``sync --mode poll`` removed the page of an inbox file
    the walk withheld as still settling (its ctime new), counted it in the commit's ``d``, the CHANGELOG and
    the note as removed, and the next pass added it back. The page is put back from HEAD and kept for the
    next pass, which owns it once the file settles; a file deleted meanwhile is removed then, and counted.
    The repair after a moved HEAD never removes a kept page (it would count nothing), and after a background
    new start the next foreground sync counts a kept page it removed as removed."""
    ahead = [600 * 1_000_000_000]
    refuse = [False]

    class FakeClockInbox(al.InboxArm):
        def __init__(self, cfg: Any) -> None:
            super().__init__(cfg)
            self._clock = lambda: time.time_ns() + ahead[0]

        def fetch(self, item: Any, dest_dir: Path, budget: Any) -> Any:
            if refuse[0]:
                raise MaterialiseError(item.rel_path, errno.EBUSY, "the file is busy")
            return super().fetch(item, dest_dir, budget)

    monkeypatch.setattr(cycle_mod, "InboxArm", FakeClockInbox)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    update = inbox / "contoso-update.md"
    update.write_text("# Update\n\nContoso status\n", encoding="utf-8")
    config = config_with(
        tmp_path, local_source_dir, INBOX_SOURCE.format(path=inbox).replace("quiescence_s = 0", "")
    )
    repo = config.docs_repo
    page_rel = "mirror/inbox/contoso-update.md"
    assert run(config).exit_code == 0
    assert gitops.file_at(repo, "HEAD", page_rel) is not None

    db = config.state_paths.db
    for name in ("", "-wal", "-shm"):
        db.with_name(db.name + name).unlink(missing_ok=True)
    heartbeat = config.state_paths.heartbeat
    if heartbeat.exists():
        heartbeat.rename(heartbeat.with_name("heartbeat.kept.json"))
    os.utime(update)  # its ctime is now: withheld at the real clock
    ahead[0] = 0
    if later == "by-job-deleted":
        monkeypatch.setenv("XPC_SERVICE_NAME", f"{config.launchd_label_prefix}.poll")
    if later == "settles":  # another source adds a page in the new start's run (B13 round 28 I23)
        (local_source_dir / "contoso-new-start.txt").write_text(
            "Contoso after the new start\n", encoding="utf-8"
        )
    report = run(config)
    assert report.exit_code == 0, report
    assert report.new_manifest_pages and report.new_manifest_removed == 0, report
    assert report.new_manifest_kept == 1, report
    assert (repo / page_rel).is_file() and gitops.file_at(repo, "HEAD", page_rel) is not None
    assert " 0d " in gitops.run_git(repo, "log", "-1", "--format=%s ").stdout
    if later == "settles":  # the kept page's source, whose shard alone changed, is named in both
        subject = gitops.run_git(repo, "log", "-1", "--format=%s").stdout.strip()
        index = config.layout.changelog_md.read_text(encoding="utf-8")
        marker = f" · run {report.run_id} · "
        (line,) = [ln for ln in index.splitlines() if marker in ln]
        assert line.split(marker, 1)[1].split(" — [", 1)[0] == subject, (line, subject)
        assert subject.endswith(",inbox") or ",inbox," in subject or " inbox" in subject, subject
    with Manifest(db) as m:
        assert json.loads(m.get_meta("new_start_kept:inbox") or "[]") == [page_rel]
    kept_line = (
        "new start: 1 page kept for a file still settling in inbox; its next complete pass converts or "
        "removes it"
    )
    assert kept_line in cli._status_lines(config), "status counts the kept page (B13 round 28 I108)"
    assert kept_line in cli._status_lines(config), "and leaves the key for the sweep"
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        cli._print_report(report)
    (note,) = [
        ln for ln in out.getvalue().splitlines() if ln.startswith("note: a new manifest was started over ")
    ]
    assert note.endswith(
        f"; {report.new_manifest_pages - 1} written back, 1 kept for a file still settling"
    ), note

    if later == "head-moves":  # a commit agentsync did not make: the next run's recovery repairs the mirror
        (repo / "topics" / "contoso-notes.md").write_text("# Notes\n\nContoso\n", encoding="utf-8")
        gitops.run_git(repo, "add", "topics/contoso-notes.md")
        gitops.run_git(repo, "commit", "-q", "-m", "notes")
        assert run(config).exit_code == 0
        assert (repo / page_rel).is_file(), "the repair keeps a kept page"
        with Manifest(db) as m:
            assert json.loads(m.get_meta("new_start_kept:inbox") or "[]") == [page_rel]
    if later.endswith("deleted"):
        update.unlink()
    monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
    ahead[0] = 600 * 1_000_000_000
    if later == "settles":  # a complete pass that lists the file but cannot read it yet keeps the page
        refuse[0] = True
        run(config)
        refuse[0] = False
        assert (repo / page_rel).is_file(), "a file listed and not converted yet keeps its page"
        with Manifest(db) as m:
            assert json.loads(m.get_meta("new_start_kept:inbox") or "[]") == [page_rel]
    report = run(config)
    assert report.exit_code == 0, report
    subject = gitops.run_git(repo, "log", "-1", "--format=%s ").stdout
    inbox_counts = gitops.run_git(repo, "log", "-1", "--format=%b").stdout
    if later == "by-job-deleted":  # the background start's note, said now: the kept page counts as removed
        assert report.new_manifest_by_job and report.new_manifest_removed == 1, report
        assert report.new_manifest_kept == 0, report
    if not later.endswith("deleted"):
        assert (repo / page_rel).is_file() and "inbox: " not in inbox_counts, inbox_counts
        with Manifest(db) as m:
            assert page_rel in {o.output_path for o in m.iter_outputs(source_id="inbox")}
    else:
        assert not (repo / page_rel).exists() and " 1d " in subject, subject
        assert "inbox: 0a 0m 0r 1d" in inbox_counts, inbox_counts
    with Manifest(db) as m:
        assert not m.get_meta("new_start_kept:inbox")
    assert not [
        ln for ln in cli._status_lines(config) if ln.startswith("new start: ") and " still settling in " in ln
    ]


def test_the_new_start_kept_line_agrees_with_its_count() -> None:
    """B13 round 29 C116, C131: one kept page read "kept for files still settling ... removes them"."""
    assert cli._new_start_kept_lines({"inbox": ["a.md"], "contoso-share": ["a.md", "b.md"]}) == [
        "new start: 2 pages kept for files still settling in contoso-share; its next complete pass converts "
        "or removes them",
        "new start: 1 page kept for a file still settling in inbox; its next complete pass converts or "
        "removes it",
    ]


def test_one_interactive_sync_waits_at_most_60s_over_every_inbox(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Field N4 review: the settle wait is bounded once per sync, not once per inbox, whatever quiescence_s
    is, so an agent's ``agentsync sync`` stays well inside its command timeout."""
    sleeps: list[float] = []
    start = time.time_ns()
    offset = 570 * 1_000_000_000  # files written now look 570 s old: 30 s left of a 600 s window

    class FakeClockInbox(al.InboxArm):
        def __init__(self, cfg: Any) -> None:
            super().__init__(cfg)
            self._clock = lambda: start + offset + int(sum(sleeps) * 1e9)
            self._sleep = sleeps.append

    monkeypatch.setattr(cycle_mod, "InboxArm", FakeClockInbox)
    sources = ""
    for sid in ("inbox-a", "inbox-b"):
        inbox = tmp_path / sid
        inbox.mkdir()
        (inbox / "older.md").write_text(f"# Older\n\n{sid}\n", encoding="utf-8")
        (inbox / "fresh.md").write_text("# Fresh\n\nstill being written\n", encoding="utf-8")
        os.utime(inbox / "fresh.md", ns=(start + offset, start + offset))  # changed just now
        sources += INBOX_SOURCE.format(path=inbox).replace('"inbox"\n', f'"{sid}"\n', 1)
    sources = sources.replace("quiescence_s = 0", "quiescence_s = 600")
    config = config_with(tmp_path, local_source_dir, sources)
    report = run(config, only=["inbox-a", "inbox-b"], mode=None)
    assert report.exit_code == 0, report
    assert 0 < sum(sleeps) <= 60, sleeps
    for sid in ("inbox-a", "inbox-b"):
        assert sid in page(config.docs_repo, f"mirror/{sid}/older.md")[1]
        assert not (config.docs_repo / "mirror" / sid / "fresh.md").exists()


def test_inbox_drop_matching_a_graph_file_by_name_and_size_is_refused_unread(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentsync.arm_local import InboxArm  # noqa: PLC0415
    from agentsync.model import RowState  # noqa: PLC0415

    notes = b"# Notes\n\nThe purchase order is approved.\n"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "notes (1).md").write_bytes(b"#" * len(notes))  # same size, other bytes: H1 differs
    (inbox / "NOTES - Copy.md").write_bytes(b"x" * len(notes))  # case + Windows copy suffix
    (inbox / "notes.md").write_bytes(notes + b"more")  # same name, other size: not a duplicate
    (inbox / "other.md").write_bytes(b"#" * len(notes))  # same size, other name
    config = config_with(tmp_path, local_source_dir, GRAPH_SOURCE + INBOX_SOURCE.format(path=inbox))
    drive = FakeDrive({"I1": ("notes.md", notes)})
    client = GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    )
    fetched: list[str] = []
    real_fetch = InboxArm.fetch

    def spy(self: InboxArm, item: Any, dest: Path, budget: Any) -> Any:
        fetched.append(item.rel_path)
        return real_fetch(self, item, dest, budget)

    monkeypatch.setattr(InboxArm, "fetch", spy)
    try:
        report = run(config, client=client, only=["drive", "inbox"])
    finally:
        client.close()
    assert report.exit_code == 0, report
    assert sorted(fetched) == ["notes.md", "other.md"]  # the two duplicates were never read
    with Manifest(config.state_paths.db) as m:
        rows = {r.rel_path: r for r in m.iter_items("inbox")}
    want = "duplicate-of drive (mirror/drive/projects/notes.md)"
    for rel in ("notes (1).md", "NOTES - Copy.md"):
        assert (rows[rel].state, rows[rel].state_reason, rows[rel].last_verdict) == (
            RowState.QUARANTINED,
            want,
            Verdict.QUARANTINED,
        )
    assert rows["notes.md"].state is RowState.LIVE and rows["other.md"].state is RowState.LIVE
    assert "duplicate-of drive" in (config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")


def test_an_inbox_duplicate_by_its_bytes_is_quarantined_on_the_sync_line_too(
    tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 7 H49: an inbox file whose bytes match a Graph file is read, then quarantined as a duplicate
    (its row, the source line's ``quarantined=1`` and STATE.md say so), but the sync line's split counted it
    "1 refused". It stays in N (its bytes were read) and is no longer in R."""
    from agentsync import cli  # noqa: PLC0415
    from agentsync.model import RowState  # noqa: PLC0415

    notes = b"# Notes\n\nThe purchase order is approved.\n"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "Contoso copy of the order.md").write_bytes(notes)  # another name: read, then H1 matches
    config = config_with(tmp_path, local_source_dir, GRAPH_SOURCE + INBOX_SOURCE.format(path=inbox))
    drive = FakeDrive({"I1": ("notes.md", notes)})
    client = GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    )
    try:
        report = run(config, client=client, only=["drive", "inbox"])
    finally:
        client.close()
    assert report.exit_code == 0, report
    with Manifest(config.state_paths.db) as m:
        (row,) = m.iter_items("inbox")
    assert (row.state, row.last_verdict) == (RowState.QUARANTINED, Verdict.QUARANTINED)
    assert row.state_reason is not None and row.state_reason.startswith("duplicate-of drive")
    capsys.readouterr()
    cli._print_report(report)
    out = capsys.readouterr().out.splitlines()
    (box,) = [ln for ln in out if ln.startswith("  inbox: ")]
    assert "quarantined=1" in box and "refused=" not in box, box
    assert "refused" not in out[-1], out[-1]
    assert out[-1].startswith("converted 2, deferred 0 online-only"), out[-1]


# ---------------------------------------------------------------------------------------------------------
# the materialise byte budget charges downloads only (L3)
# ---------------------------------------------------------------------------------------------------------


def _mark_online_only(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> None:
    """Mock SF_DATALESS on these files (a test has no File Provider): the local arm lists them as dataless
    and materialise charges them as a download; every other file stays local."""
    from agentsync import arm_local, materialise  # noqa: PLC0415

    inos = {p.stat().st_ino for p in paths}
    real = materialise.is_dataless

    def fake(st: Any) -> bool:
        return st.st_ino in inos or real(st)

    monkeypatch.setattr(materialise, "is_dataless", fake)
    monkeypatch.setattr(arm_local, "is_dataless", fake)


def test_budget_0_converts_every_local_file_and_defers_only_online_only_ones(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``budget_bytes=0`` (install.sh's first sync): already-local files never consume the byte budget, so
    all of them are converted; only the online-only files wait for a run whose budget allows the download."""
    online = [local_source_dir / "projects" / "sample.pptx", local_source_dir / "projects" / "sample.pdf"]
    _mark_online_only(monkeypatch, *online)
    first = run(sample_config, budget_bytes=0)
    [src] = first.sources
    assert first.exit_code == 0
    assert (src.deferred, src.deferred_online_only, src.materialised_bytes) == (2, 2, 0)
    assert src.converted >= 8, "every local fixture is read and converted"
    assert not any("exceeds the per-cycle budget" in a and "sample.docx" in a for a in src.alarms)
    mirror = sample_config.docs_repo / "mirror" / SID / "projects"
    assert (mirror / "sample.docx.md").is_file() and len(list(mirror.iterdir())) >= 6
    assert not any(mirror.glob("sample.pptx*")) and not any(mirror.glob("sample.pdf*"))
    second = run(sample_config)  # the per-source budget (50MB): the two downloads fit
    [src] = second.sources
    assert (src.converted, src.deferred, src.deferred_online_only) == (2, 0, 0)
    assert src.materialised_bytes == sum(p.stat().st_size for p in online), "only downloads are charged"
    assert any(mirror.glob("sample.pptx*")) and (mirror / "sample.pdf.md").is_file()


def test_the_stub_of_an_online_only_file_nothing_converts_is_published_once(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file no converter claims is refused from its name, so an online-only one never gets a content hash
    and is pending work in every pass. The stub it has is left as it is: the next pass writes nothing and
    commits nothing. Renamed, it still gets the stub of its new path."""
    rel = "projects/Contoso Deck.pot"
    template = local_source_dir / rel
    template.write_bytes(b"not read")
    _mark_online_only(monkeypatch, template)
    assert run(sample_config).commit_sha is not None
    stub = slug.mirror_rel_path(SID, rel)
    assert page(sample_config.docs_repo, stub)[0]["reason"] == "no converter for .pot"

    def settled() -> tuple[Any, ...]:
        row = _file_rows(sample_config)[rel]
        with Manifest(sample_config.state_paths.db) as m:
            [out] = m.outputs_for(SID, row.stable_id)
        return row.state, row.state_reason, row.last_verdict, row.content_sha256, out.built_run

    first = settled()
    assert first[:4] == (RowState.REFUSED, "no converter for .pot", Verdict.REFUSED, None)
    written: list[str] = []
    real = Publisher.write_pages

    def spy(self: Publisher, item: Any, pages: Any, run_id: int) -> Any:
        written.append(item.rel_path)
        return real(self, item, pages, run_id)

    monkeypatch.setattr(Publisher, "write_pages", spy)
    second = run(sample_config)
    assert (second.exit_code, second.commit_sha, second.changes, written) == (0, None, (), [])
    assert settled() == first
    moved = "projects/Contoso Template.pot"
    template.rename(local_source_dir / moved)
    third = run(sample_config)
    assert third.commit_sha is not None and written == [moved]
    assert page(sample_config.docs_repo, slug.mirror_rel_path(SID, moved))[0]["status"] == "refused"
    assert not (sample_config.docs_repo / stub).exists()


# ---------------------------------------------------------------------------------------------------------
# a page too long for any sidecar settles as one quarantined item
# ---------------------------------------------------------------------------------------------------------

APPENDIX_ROWS = 45_000
"""Enough rows to pass ``max_page_bytes``: the page of such a file needs a ``full-text.txt`` sidecar."""
_EXPORT = "Fabrikam Totals By Quarter - FY26 Forecast - All Regions - Final Export From The Data Warehouse v2"
CRAMPED = f"Contoso Travel Forms/Charlie Photo Shoots/{_EXPORT} - Appendix With Every Row.txt"
"""A made-up path whose page is over 183 characters: no ``.files/<8 hex>.txt`` fits beside it."""
MOVES = {
    # what is renamed: (a path with room for the sidecar, one without)
    "file": ("Contoso Travel Forms/appendix.txt", CRAMPED),
    "folder": (
        f"Forms/{_EXPORT}.txt",
        f"Contoso Travel Forms And Photo Shoots - Kept For Next Year/{_EXPORT}.txt",
    ),
}


def _move(root: Path, old: str, new: str, *, folder: bool) -> None:
    """Rename the file at ``old`` to ``new``, or the folder above it. A file's own rename moves its ctime,
    so the next pass reads it again; under a renamed folder its stat holds and nothing is read."""
    src, dst = root / old, root / new
    if folder:
        src, dst = src.parent, dst.parent
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)


def _capped_at(root: Path, rel: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text("every row of the appendix\n" * APPENDIX_ROWS, encoding="utf-8")


def _appendix_rows(sidecar: Path) -> int:
    """How many of the file's rows ``sidecar`` holds (a count, so a failure prints no megabyte diff)."""
    return sidecar.read_bytes().count(b"every row of the appendix\n")


def _path_stub(config: Config, rel: str) -> bool:
    """True when ``rel`` is settled as the stub for a page with no room for its sidecar, and nothing else is
    beside that page."""
    repo, at = config.docs_repo, slug.mirror_rel_path(SID, rel)
    fm = page(repo, at)[0]
    row = _file_rows(config)[rel]
    return (
        (fm["status"], fm["source_path"]) == ("unreadable", rel)
        and "path too long" in fm["reason"]
        and not (repo / at).with_suffix(".files").exists()
        and (row.state, row.last_verdict) == (RowState.QUARANTINED, Verdict.QUARANTINED)
        and "path too long" in (row.state_reason or "")
    )


class _OldPolicy:
    """``publish.policy`` with another banner text: a stub rendering before this one."""

    UNTRUSTED_BANNER = "> [UNTRUSTED CONTENT] Third-party data mirrored by agentsync (an older wording)."

    def __getattr__(self, name: str) -> Any:
        return getattr(content_policy, name)


@pytest.mark.parametrize("rules_moved", [False, True])
def test_a_credential_or_path_stub_from_an_older_rendering_is_rendered_again_once(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, rules_moved: bool
) -> None:
    """B13 round 5 F94: the one-time stub re-render (Q75) skipped credential and path stubs, though their page
    is made from the name, the path, the reason and the hashes alone, as any other stub's; so one published
    before a rendering change kept it.  Each is rebuilt from its own page now: one rewrite each, no byte of
    the file read, no state moved, the secret never written; then nothing.  ``rules_moved``: the secret-scan
    rules moved in the same run, which re-screens the credential stub and clears its row's hashes first."""
    monkeypatch.setattr(lints, "_gitleaks", lambda: None)  # the builtin rules, whatever this Mac has
    keys = "projects/Contoso keys.txt"
    (local_source_dir / keys).write_text(f"deploy key {AWS_KEY}\n", encoding="utf-8")
    _capped_at(local_source_dir, CRAMPED)
    with monkeypatch.context() as old:
        old.setattr(publish_mod, "policy", _OldPolicy())
        assert run(sample_config).exit_code == 0
    stubs = {rel: slug.mirror_rel_path(SID, rel) for rel in (keys, CRAMPED)}
    before = {rel: (r.state, r.state_reason) for rel, r in _file_rows(sample_config).items() if rel in stubs}
    assert before[keys] == (RowState.QUARANTINED, "contains a credential") and _path_stub(
        sample_config, CRAMPED
    )
    hashes = {rel: page(sample_config.docs_repo, at)[0].get("content_sha256") for rel, at in stubs.items()}
    assert not page(sample_config.docs_repo, stubs[keys])[1].startswith(UNTRUSTED_BANNER)
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._STUB_RENDER_META, "")  # an install from before the stub rendering version
        if rules_moved:
            m.set_meta(cycle_mod._SECRET_RULES_META, "")
    fetched = _fetches(monkeypatch)
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert fetched == ([keys] if rules_moved else []), "only the re-screen reads the credential file"
    assert sorted((c.op, c.path) for c in report.changes) == sorted(
        (ChangeOp.MODIFIED, str(at)) for at in stubs.values()
    )
    for rel, at in stubs.items():
        fm, body = page(sample_config.docs_repo, at)
        assert body.startswith(UNTRUSTED_BANNER), rel
        assert fm.get("content_sha256") == hashes[rel], "the page's own hashes are kept"
    after = {rel: (r.state, r.state_reason) for rel, r in _file_rows(sample_config).items() if rel in stubs}
    assert after == before, "no state or reason moves"
    assert not committed_blobs_containing(sample_config.docs_repo, AWS_KEY.encode())
    fetched.clear()
    assert run(sample_config).commit_sha is None and fetched == []


def test_a_redacted_stub_from_an_older_rendering_is_rendered_again_once_and_stays_redacted(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 6 G76: the one-time stub re-render skipped a redacted item, on the reasoning that a re-plan
    could unredact it. The publisher redacts the plan itself, from the stored redaction, so its stub is
    rendered again as any other: one rewrite, the title, path and page name still redacted, the secret in no
    commit, CHANGELOG or QUARANTINE.tsv; then nothing."""
    secret = "Zq8Wv3Lp7Kd2"
    rel = f"projects/contoso vpn password={secret}.txt"
    (local_source_dir / rel).write_text("see the name\n", encoding="utf-8")
    with monkeypatch.context() as old:
        old.setattr(publish_mod, "policy", _OldPolicy())
        assert run(sample_config).exit_code == 0
    repo = sample_config.docs_repo
    [at] = [p for p in git(repo, "ls-files", "mirror").split() if "/redacted-" in p]
    before_fm, before_body = page(repo, at)
    assert not before_body.startswith(UNTRUSTED_BANNER)
    assert before_fm["source_path"].startswith("[redacted: credential in name] ")
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._STUB_RENDER_META, "")  # an install from before the stub rendering version
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert [(c.op, c.path) for c in report.changes] == [(ChangeOp.MODIFIED, at)]
    fm, body = page(repo, at)
    assert body.startswith(UNTRUSTED_BANNER)
    assert (fm["source_path"], fm["source_title"]) == (before_fm["source_path"], before_fm["source_title"])
    assert f"] {fm['source_title']}" in body and fm["source_title"].startswith(
        "[redacted: credential in name] "
    )
    for text in (
        git(repo, "log", "--all", "-p", "--format=%B"),
        (repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8"),
        *(month.read_text(encoding="utf-8") for month in (repo / "CHANGELOG").glob("*.md")),
    ):
        assert secret not in text and secret.lower() not in text.lower()
    assert run(sample_config).commit_sha is None


@pytest.mark.parametrize("due", [False, True], ids=["kept", "due for reaping"])
def test_a_tombstone_from_before_the_banner_came_first_is_rendered_again_once_with_its_own_title(
    sample_config: Config, local_source_dir: Path, due: bool
) -> None:
    """B13 round 6 G77: a tombstone written before the banner came first (B13 round 4 Q9) kept its heading
    above the banner until it was reaped, since the one-time stub re-render read only refused and
    quarantined rows. Intact tombstones are rendered again once now, from their own frontmatter: the banner
    moves to the top, the title (a deck's own, not its file name) stays, and the output row takes the new
    hashes, so the repair path sees no drift; then nothing. ``due``: one this run reaps is only deleted."""
    rel = "projects/Contoso Board Template.potx"
    build_potx(local_source_dir / rel)
    assert run(sample_config).exit_code == 0
    (local_source_dir / rel).unlink()
    run(sample_config)  # a local file must be absent from two complete passes
    assert run(sample_config).commit_sha is not None
    repo, at = sample_config.docs_repo, str(slug.mirror_rel_path(SID, rel))
    text = (repo / at).read_text(encoding="utf-8")
    fm, body = page(repo, at)
    heading = f"# [DELETED UPSTREAM] {fm['source_title']}"
    assert (fm["status"], fm["source_title"]) == ("deleted", "Contoso Quarterly Template")
    assert body.startswith(f"{UNTRUSTED_BANNER}\n\n{heading}\n")
    old = text.replace(f"{UNTRUSTED_BANNER}\n\n{heading}\n", f"{heading}\n\n{UNTRUSTED_BANNER}\n")
    (repo / at).write_text(old, encoding="utf-8")  # the layout before Q9, with its row's hashes
    with Manifest(sample_config.state_paths.db) as m:
        [out] = [o for o in m.iter_outputs(source_id=SID) if o.output_path == at]
        assert out.status is OutputStatus.TOMBSTONE
        m.replace_outputs(
            SID,
            out.stable_id,
            [
                dataclasses.replace(o, page_sha256=hashlib.sha256(old.encode()).hexdigest())
                if o.output_path == at
                else o
                for o in m.outputs_for(SID, out.stable_id)
            ],
        )
        m.set_meta(cycle_mod._STUB_RENDER_META, "")  # an install from before the stub rendering version
        if due:
            m._db.execute("UPDATE tombstones SET reap_after = '2000-01-01' WHERE output_path = ?", (at,))
    git(repo, "commit", "-qam", "a tombstone from before Q9")
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    if due:
        assert [(c.op, c.path) for c in report.changes] == [(ChangeOp.DELETED, at)]
        assert not (repo / at).exists()
        return
    assert [(c.op, c.path) for c in report.changes] == [(ChangeOp.MODIFIED, at)]
    assert (repo / at).read_text(encoding="utf-8") == text, "the page this version writes, title and all"
    with Manifest(sample_config.state_paths.db) as m:
        [out] = [o for o in m.iter_outputs(source_id=SID) if o.output_path == at]
    assert out.page_sha256 == hashlib.sha256(text.encode()).hexdigest()
    assert run(sample_config).commit_sha is None
    with Manifest(sample_config.state_paths.db) as m:  # a later rendering finds the page as this one left it
        m.set_meta(cycle_mod._STUB_RENDER_META, "")
    assert run(sample_config).commit_sha is None


@pytest.mark.parametrize("mark", ["", "5"])
def test_a_tombstone_of_a_source_deleted_from_sources_toml_is_rendered_again_banner_first(
    tmp_path: Path, mark: str
) -> None:
    """B13 round 8 J74: the one-time re-render walked the tombstones of the sources in sources.toml only, and
    a source whose rows are all tombstones may be deleted from it, so its tombstones from before the banner
    came first (Q9) kept the title above the banner until they were reaped. Every source that holds a
    tombstone is walked now; a tombstone needs nothing of its source.  B13 round 9 K70: J74 left
    ``STUB_RENDER`` at 5, so a Mac that had run round 7's build (mark 5) never ran the wider walk; it is 6."""
    main, other = tmp_path / "main", tmp_path / "other"
    for root, name in ((main, "note.txt"), (other, "Contoso Retired Memo.txt")):
        root.mkdir()
        (root / "README.txt").write_text("sentinel\n", encoding="utf-8")
        (root / name).write_text("A memo for the closed project.\n", encoding="utf-8")
    base = config_text(tmp_path / "docs", tmp_path / "state", tmp_path / "cache", main)
    block = f'\n[[source]]\nid = "contoso-docs"\nkind = "local"\npath = "{other}"\nsentinel = "README.txt"\n'
    path = tmp_path / "agent-context" / "sources.toml"
    path.parent.mkdir(parents=True)
    gone_db = tmp_path / "state" / "manifest.sqlite"

    def configured(text: str) -> Config:
        path.write_text(text, encoding="utf-8")
        return parse_config(text, config_path=path)

    assert run(configured(base + block)).exit_code == 0
    retired = block.replace('kind = "local"', 'kind = "local"\nstate = "retired"\nretired_reason = "closed"')
    assert run(configured(base + retired)).commit_sha is not None
    repo, at = tmp_path / "docs", "mirror/contoso-docs/contoso-retired-memo.txt.md"
    text = (repo / at).read_text(encoding="utf-8")
    fm, body = page(repo, at)
    heading = body.split("\n")[2]
    assert fm["status"] == "deleted" and heading.startswith("# [RETIRED] ")
    assert body.startswith(f"{UNTRUSTED_BANNER}\n\n{heading}\n")
    old = text.replace(f"{UNTRUSTED_BANNER}\n\n{heading}\n", f"{heading}\n\n{UNTRUSTED_BANNER}\n")
    (repo / at).write_text(old, encoding="utf-8")  # the layout before Q9, with its row's hashes
    with Manifest(gone_db) as m:
        [out] = [o for o in m.iter_outputs(source_id="contoso-docs") if o.output_path == at]
        m.replace_outputs(
            "contoso-docs",
            out.stable_id,
            [
                dataclasses.replace(o, page_sha256=hashlib.sha256(old.encode()).hexdigest())
                if o.output_path == at
                else o
                for o in m.outputs_for("contoso-docs", out.stable_id)
            ],
        )
        # "": an install from before the stub rendering version; "5": one that ran round 7's walk (H77)
        m.set_meta(cycle_mod._STUB_RENDER_META, mark)
    git(repo, "commit", "-qam", "a tombstone from before Q9")
    gone = configured(base)  # the source's block deleted from sources.toml
    report = run(gone)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert (ChangeOp.MODIFIED, at) in [(c.op, c.path) for c in report.changes]
    assert (repo / at).read_text(encoding="utf-8") == text, "banner first, its own title"
    with Manifest(gone_db) as m:
        [out] = [o for o in m.iter_outputs(source_id="contoso-docs") if o.output_path == at]
        assert m.get_meta(cycle_mod._STUB_RENDER_META) == str(publish_mod.STUB_RENDER)
    assert out.page_sha256 == hashlib.sha256(text.encode()).hexdigest()
    assert run(gone).commit_sha is None


@pytest.mark.parametrize("history", ["content kept", "squashed"])
def test_a_tombstone_with_no_last_commit_is_rendered_again_with_the_commit_that_holds_its_content(
    sample_config: Config, local_source_dir: Path, history: str
) -> None:
    """B13 round 7 H77: compaction leaves a tombstone row with no ``last_commit``, and G77's one-time rewrite
    rendered its "pick the commit before this tombstone" line, though the rewrite is itself a tombstone
    commit: that commit opened the older tombstone, not the content. The row takes the newest commit on the
    path whose page is not a tombstone now, and the page an exact ``git show`` line; with no such commit
    in history the page is still rewritten, banner first, and its line names no position."""
    rel = "projects/Contoso Board Template.potx"
    build_potx(local_source_dir / rel)
    assert run(sample_config).exit_code == 0
    repo, at = sample_config.docs_repo, str(slug.mirror_rel_path(SID, rel))
    content = git(repo, "rev-parse", "HEAD").strip()
    (local_source_dir / rel).unlink()
    run(sample_config)  # a local file must be absent from two complete passes
    assert run(sample_config).commit_sha is not None
    assert page(repo, at)[0]["status"] == "deleted"
    text = (repo / at).read_text(encoding="utf-8")
    stale = text.replace(f"git show {content}:", f"git show {'0' * 40}:")  # the squashed sha the page kept
    assert stale != text
    (repo / at).write_text(stale, encoding="utf-8")
    git(repo, "commit", "-qam", "a tombstone whose commit was squashed")
    if history == "squashed":  # one root commit holding the tombstone: no page with content in history
        git(repo, "reset", "-q", "--soft", git(repo, "commit-tree", "HEAD^{tree}", "-m", "squashed").strip())
    with Manifest(sample_config.state_paths.db) as m:
        m._db.execute("UPDATE tombstones SET last_commit = NULL WHERE output_path = ?", (at,))
        [out] = [o for o in m.iter_outputs(source_id=SID) if o.output_path == at]
        page_sha = hashlib.sha256(stale.encode()).hexdigest()
        m.replace_outputs(
            SID,
            out.stable_id,
            [
                dataclasses.replace(o, page_sha256=page_sha) if o.output_path == at else o
                for o in m.outputs_for(SID, out.stable_id)
            ],
        )
        m.set_meta(cycle_mod._STUB_RENDER_META, "")  # an install from before this rendering version
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert [(c.op, c.path) for c in report.changes] == [(ChangeOp.MODIFIED, at)]
    fm, body = page(repo, at)
    assert fm["status"] == "deleted" and body.startswith(f"{UNTRUSTED_BANNER}\n\n# [DELETED UPSTREAM] ")
    with Manifest(sample_config.state_paths.db) as m:
        tomb = m.get_tombstone(at)
    assert tomb is not None
    if history == "squashed":
        assert tomb.last_commit is None
        assert "pick the newest commit whose page is not a tombstone, status: deleted" in body
        assert "commit before this tombstone" not in body
    else:
        assert tomb.last_commit == content
        assert f"    git show {content}:{at}\n" in body
        shown = parse_frontmatter(git(repo, "show", f"{content}:{at}"))[0]
        assert shown["status"] == "current", "the line opens the content"
    assert run(sample_config).commit_sha is None


def test_a_capped_file_whose_page_leaves_no_room_for_a_sidecar_is_one_quarantined_item(
    sample_config: Config, local_source_dir: Path
) -> None:
    """The item gets a stub and is settled; every other file is converted and the commit lands."""
    rel = CRAMPED
    page = slug.mirror_rel_path(SID, rel)
    assert len(page) > 183
    _capped_at(local_source_dir, rel)
    first = run(sample_config)
    [src] = first.sources
    assert first.exit_code == 0 and first.commit_sha is not None, first
    assert src.errors == () and src.counts.get(Verdict.QUARANTINED) == 1
    assert not [f for f in first.lint_findings if f.code == "PATH"]
    repo = sample_config.docs_repo
    assert (repo / "mirror" / SID / "projects" / "sample.docx.md").is_file()
    assert "status: unreadable" in (repo / page).read_text(encoding="utf-8")
    assert not (repo / page).with_suffix(".files").exists()
    assert max(len(p.relative_to(repo).as_posix()) for p in (repo / "mirror").rglob("*")) <= 200
    with Manifest(sample_config.state_paths.db) as m:
        rows = {r.rel_path: r for r in m.iter_items(SID)}
    assert (rows[rel].state, rows[rel].last_verdict) == (RowState.QUARANTINED, Verdict.QUARANTINED)
    assert "path too long" in (rows[rel].state_reason or "")
    assert all(r.state is RowState.LIVE for name, r in rows.items() if name.startswith("projects/sample."))
    second = run(sample_config)  # settled: not read again, nothing to commit
    [src] = second.sources
    assert (second.exit_code, second.commit_sha, src.converted, src.errors) == (0, None, 0, ())


@pytest.mark.parametrize("renamed", ["file", "folder"])
def test_a_rename_that_leaves_no_room_for_the_sidecar_settles_as_the_stub_at_the_new_path(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, renamed: str
) -> None:
    """The page cannot follow the file, because its sidecar has no name that fits there. The item becomes
    the stub a first conversion at that path gets: at the new path, nothing left at the old one, settled.
    A renamed folder needs no read for that."""
    roomy, cramped = MOVES[renamed]
    old, new = slug.mirror_rel_path(SID, roomy), slug.mirror_rel_path(SID, cramped)
    assert len(old) <= 183 < len(new)
    _capped_at(local_source_dir, roomy)
    assert run(sample_config).exit_code == 0
    repo = sample_config.docs_repo
    side = repo / sidecar_rel(old, "full-text.txt")
    assert page(repo, old)[0]["status"] == "current" and _appendix_rows(side) == APPENDIX_ROWS
    _move(local_source_dir, roomy, cramped, folder=renamed == "folder")
    fetched = _fetches(monkeypatch)
    second = run(sample_config)
    [src] = second.sources
    assert second.exit_code == 0 and second.commit_sha is not None and src.errors == ()
    assert fetched == ([cramped] if renamed == "file" else [])
    assert _path_stub(sample_config, cramped)
    assert not (repo / old).exists() and not side.parent.exists()
    assert not [f for f in second.lint_findings if f.code == "PATH"]
    third = run(sample_config)  # settled: not read again, nothing to commit
    assert (third.exit_code, third.commit_sha, third.sources[0].converted) == (0, None, 0)
    assert len(fetched) == (1 if renamed == "file" else 0) and porcelain(repo) == ""


@pytest.mark.parametrize("renamed", ["file", "folder"])
def test_shortening_the_path_of_a_stubbed_capped_file_publishes_it(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, renamed: str
) -> None:
    """The stub says to shorten a folder or file name, and doing so clears it although the bytes did not
    change. A renamed file is read in the same pass; a file under a renamed folder is queued by that pass
    and read by the next one."""
    roomy, cramped = MOVES[renamed]
    _capped_at(local_source_dir, cramped)
    assert run(sample_config).exit_code == 0 and _path_stub(sample_config, cramped)
    _move(local_source_dir, cramped, roomy, folder=renamed == "folder")
    fetched = _fetches(monkeypatch)
    report = run(sample_config)
    if renamed == "folder":
        assert report.exit_code == 0 and fetched == []
        assert _file_rows(sample_config)[roomy].last_verdict is Verdict.MAYBE_CHANGED
        report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None and fetched == [roomy]
    repo, new = sample_config.docs_repo, slug.mirror_rel_path(SID, roomy)
    fm = page(repo, new)[0]
    assert (fm["status"], fm["source_path"]) == ("current", roomy)
    assert _appendix_rows(repo / sidecar_rel(new, "full-text.txt")) == APPENDIX_ROWS
    assert not (repo / slug.mirror_rel_path(SID, cramped)).exists()
    row = _file_rows(sample_config)[roomy]
    assert (row.state, row.state_reason, row.last_verdict) == (RowState.LIVE, None, Verdict.UNCHANGED)
    settled = run(sample_config)
    assert (settled.exit_code, settled.commit_sha, fetched) == (0, None, [roomy])


def test_renaming_a_stubbed_drive_file_to_a_shorter_name_downloads_and_publishes_it(
    drive_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drive rename is METADATA_ONLY (the hash holds), so nothing is downloaded for it. The stub of a page
    with no room for its sidecar is the exception: the rename queues one download, and the next pass
    publishes the content. A later change that is not a rename downloads nothing."""
    config, drive, client = drive_env
    data = b"every row of the appendix\n" * APPENDIX_ROWS
    long_name = f"{_EXPORT} - Appendix With Every Row And Every Column Of Every Sheet.txt"
    drive.files["I1"] = (long_name, data)
    stub = slug.mirror_rel_path("drive", f"Projects/{long_name}")
    assert len(stub) > 183
    assert run(config, client=client, only=["drive"]).exit_code == 0
    repo = config.docs_repo
    assert "path too long" in page(repo, stub)[0]["reason"]
    fetched = _fetches(monkeypatch, DriveArm)
    drive.version["I1"] += 1  # a metadata change that is not a rename: the stub stays, nothing is read
    assert run(config, client=client, only=["drive"]).exit_code == 0 and fetched == []
    assert page(repo, stub)[0]["status"] == "unreadable"
    drive.version["I1"] += 1
    drive.files["I1"] = ("appendix.txt", data)  # renamed: same bytes, same quickXorHash
    assert run(config, client=client, only=["drive"]).exit_code == 0 and fetched == []
    [row] = _file_rows(config, "drive").values()
    assert (row.rel_path, row.last_verdict) == ("Projects/appendix.txt", Verdict.MAYBE_CHANGED)
    report = run(config, client=client, only=["drive"])
    assert report.exit_code == 0 and fetched == ["Projects/appendix.txt"]
    new = "mirror/drive/projects/appendix.txt.md"
    assert page(repo, new)[0]["status"] == "current" and not (repo / stub).exists()
    assert _appendix_rows(repo / sidecar_rel(new, "full-text.txt")) == APPENDIX_ROWS
    [row] = _file_rows(config, "drive").values()
    assert (row.state, row.state_reason, row.last_verdict) == (RowState.LIVE, None, Verdict.UNCHANGED)


# ---------------------------------------------------------------------------------------------------------
# scope: a row the config no longer covers is never work, and is retired on an incomplete walk too
# ---------------------------------------------------------------------------------------------------------

KICKOFF = "projects/acme/Kickoff Notes.docx"


def _incomplete(config: Config, *exclude: str) -> Config:
    """``config`` with ``exclude`` added to its one source and a sentinel that is not there, so every walk
    is incomplete (as on a Mac with one folder the agent cannot list)."""
    [src] = config.sources
    narrowed = dataclasses.replace(src, exclude=(*src.exclude, *exclude), sentinel="no-such-sentinel")
    return dataclasses.replace(config, sources=(narrowed,))


def _fetches(monkeypatch: pytest.MonkeyPatch, arm: type[Any] = LocalArm) -> list[str]:
    """The rel_path of every file the cycle reads through ``arm.fetch`` from now on."""
    fetched: list[str] = []
    real = arm.fetch

    def spy(self: Any, item: Any, dest: Path, budget: Any) -> Any:
        fetched.append(item.rel_path)
        return real(self, item, dest, budget)

    monkeypatch.setattr(arm, "fetch", spy)
    return fetched


def _file_rows(config: Config, sid: str = SID) -> dict[str, Any]:
    with Manifest(config.state_paths.db) as m:
        return {r.rel_path: r for r in m.iter_items(sid) if not r.is_dir}


@pytest.mark.parametrize(
    ("queued", "exclude"),
    [
        ("projects/sample.pptx", "sample.pptx"),  # a file glob
        (KICKOFF, "acme"),  # a bare folder name: no file glob matches, only the walk's folder rule
        (KICKOFF, "projects/acme"),  # an anchored folder, no trailing slash
        (KICKOFF, "acme/"),
    ],
)
def test_a_queued_row_excluded_later_is_retired_unread_when_the_walk_is_incomplete(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, queued: str, exclude: str
) -> None:
    """An online-only file deferred by one run and excluded before the next is never fetched or converted.
    An incomplete walk prunes no row, so the queue applies the walk's own scope and the row is retired: no
    purge, and the loop stops counting it. Rows still in scope are untouched: a queued one is worked, and
    one the incomplete walk did not list stays unknown, never gone."""
    kept, absent = "projects/sample.pdf", "projects/sample.md"
    _mark_online_only(monkeypatch, local_source_dir / queued, local_source_dir / kept)
    first = run(sample_config, budget_bytes=0)
    assert first.sources[0].deferred_online_only == 2
    config = _incomplete(sample_config, exclude)
    (local_source_dir / absent).unlink()  # in scope, and not there for the next walk to list
    fetched = _fetches(monkeypatch)
    second = run(config)
    [rep] = second.sources
    assert second.exit_code == 0 and not rep.enumeration_complete and not rep.breaker_tripped
    assert fetched == [kept] and (rep.converted, rep.deferred) == (1, 0)
    assert rep.materialised_bytes == (local_source_dir / kept).stat().st_size
    assert any("1 file now outside it retired" in a for a in rep.alarms), rep.alarms
    rows = _file_rows(config)
    assert (rows[queued].state, rows[queued].state_reason) == (RowState.TOMBSTONE, "retired:scope-change")
    assert [rel for rel, r in rows.items() if r.state is RowState.TOMBSTONE] == [queued]
    repo = config.docs_repo
    assert page(repo, slug.mirror_rel_path(SID, absent))[0]["status"] == "current"
    assert not (repo / slug.mirror_rel_path(SID, queued)).exists()
    assert governance.pending_purges(config.state_paths.root) == []
    step = loop.next_step(config)
    assert step.rule != 3 and not any("online-only" in line for line in step.lines()), step.lines()
    third = run(config)  # settled: nothing is read, nothing is retired twice, the absent file is still held
    assert fetched == [kept] and not any("retired" in a for a in third.sources[0].alarms)
    assert _file_rows(config)[absent].state is RowState.LIVE


@pytest.mark.parametrize("requeued", [False, True], ids=["settled", "queued-again"])
def test_a_published_file_excluded_later_is_retired_on_an_incomplete_walk_and_comes_back(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch, requeued: bool
) -> None:
    """The page of a file the config no longer covers is retired by the next pass, complete or not: marked
    retired (never deleted upstream), no purge queued, the breaker not involved. Queued again or not, the
    file is not read and the loop does not wait for it. Taking the exclude away brings the page back."""
    assert run(sample_config).exit_code == 0
    repo, rel = sample_config.docs_repo, slug.mirror_rel_path(SID, KICKOFF)
    assert page(repo, rel)[0]["status"] == "current"
    if requeued:  # on this Mac and waiting for a re-read, as after a [policy] change
        stable_id = _file_rows(sample_config)[KICKOFF].stable_id
        with Manifest(sample_config.state_paths.db) as m:
            m.set_verdict(SID, stable_id, Verdict.MAYBE_CHANGED)
    excluded = _incomplete(sample_config, "acme")
    fetched = _fetches(monkeypatch)
    second = run(excluded)
    [rep] = second.sources
    assert second.exit_code == 0 and not rep.enumeration_complete and not rep.breaker_tripped
    assert fetched == [] and [(c.op.value, c.path) for c in second.changes] == [("D", rel)]
    assert page(repo, rel)[0]["reason"] == "retired:scope-change"
    assert "[RETIRED]" in (repo / rel).read_text(encoding="utf-8")
    assert governance.pending_purges(excluded.state_paths.root) == []
    assert loop.next_step(excluded).rule != 3
    back = run(_incomplete(sample_config))  # the exclude is gone; the walk is still incomplete
    assert back.exit_code == 0 and fetched == [KICKOFF]
    assert page(repo, rel)[0]["status"] == "current"


def _repointed(config: Config, root: Path, name: str) -> Config:
    """``config`` with its one source pointed at ``root``, one folder above the tree it mirrors (``name``),
    and include and the sentinel re-anchored to keep the same files: one edit of sources.toml."""
    [src] = config.sources
    moved = dataclasses.replace(src, path=root, include=(f"{name}/**",), sentinel=f"{name}/{src.sentinel}")
    return dataclasses.replace(config, sources=(moved,))


def test_a_source_pointed_at_a_new_root_retires_no_row_it_has_not_listed_there(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored path is relative to the root it was listed under. When ``path`` moves up a folder and
    include is re-anchored in the same edit, every stored path fails the new scope, and that says nothing
    about the files. While the new root cannot be listed (a typo, a volume not mounted yet) no row is
    retired; once it can, the pages move in place and nothing is read again."""
    assert run(sample_config).exit_code == 0
    before = {rel: r.state for rel, r in _file_rows(sample_config).items()}
    assert len(before) > 5 and set(before.values()) == {RowState.LIVE}
    parent, name = local_source_dir.parent, local_source_dir.name
    fetched = _fetches(monkeypatch)
    for _pass in range(2):  # the first pass under the new root, and one after it
        absent = run(_repointed(sample_config, parent / "not-mounted-yet", name))
        [rep] = absent.sources
        assert absent.exit_code == 0 and not rep.enumeration_complete
        assert not any("retired" in a for a in rep.alarms), rep.alarms
        assert {rel: r.state for rel, r in _file_rows(sample_config).items()} == before
    there = _repointed(sample_config, parent, name)
    back = run(there)
    assert back.exit_code == 0 and back.sources[0].enumeration_complete and fetched == []
    rows = _file_rows(there)
    assert {rel: r.state for rel, r in rows.items()} == {f"{name}/{rel}": RowState.LIVE for rel in before}
    repo = there.docs_repo
    assert page(repo, slug.mirror_rel_path(SID, f"{name}/{KICKOFF}"))[0]["status"] == "current"
    assert not (repo / slug.mirror_rel_path(SID, KICKOFF)).exists()
    # Under the root it has now, an exclude is judged again on an incomplete pass.
    narrowed = _incomplete(there, "acme")
    report = run(narrowed)
    assert report.exit_code == 0 and fetched == [] and not report.sources[0].enumeration_complete
    rows = _file_rows(narrowed)
    assert [rel for rel, r in rows.items() if r.state is RowState.TOMBSTONE] == [f"{name}/{KICKOFF}"]
    assert rows[f"{name}/{KICKOFF}"].state_reason == "retired:scope-change"


def test_a_row_listed_under_the_old_root_only_is_left_to_a_complete_pass(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``path`` moves and the same edit excludes a folder. The rows under that folder are never listed under
    the new root, so their stored paths stay relative to the old one and an incomplete pass cannot judge
    them. The first complete pass retires them, as it does after any scope change."""
    assert run(sample_config).exit_code == 0
    parent, name = local_source_dir.parent, local_source_dir.name
    [src] = _repointed(sample_config, parent, name).sources
    moved = dataclasses.replace(src, exclude=(*src.exclude, "acme"))
    stopped = dataclasses.replace(sample_config, sources=(dataclasses.replace(moved, sentinel="none"),))
    fetched = _fetches(monkeypatch)
    for _pass in range(2):
        report = run(stopped)
        assert report.exit_code == 0 and not report.sources[0].enumeration_complete
        assert not any("retired" in a for a in report.sources[0].alarms)
        assert _file_rows(stopped)[KICKOFF].state is RowState.LIVE  # still under its old-root path
    complete = run(dataclasses.replace(sample_config, sources=(moved,)))
    assert complete.exit_code == 0 and complete.sources[0].enumeration_complete and fetched == []
    row = _file_rows(sample_config)[KICKOFF]
    assert (row.state, row.state_reason) == (RowState.TOMBSTONE, "retired:scope-change")
    assert governance.pending_purges(sample_config.state_paths.root) == []


_LOW_BREAKER = "\n[breaker]\nfraction = 0.2\nfloor = 2\nhold_days = 7\n"


def _excluding(config: Config, sid: str, *exclude: str) -> Config:
    """``config`` with ``exclude`` added to the source ``sid``: its walks stay complete."""
    sources = tuple(
        dataclasses.replace(s, exclude=(*s.exclude, *exclude)) if s.id == sid else s for s in config.sources
    )
    return dataclasses.replace(config, sources=sources)


@pytest.mark.parametrize("gone", [1, 6], ids=["two-pass", "breaker"])
def test_an_exclude_added_while_files_are_absent_retires_only_what_it_excludes(
    tmp_path: Path, local_source_dir: Path, gone: int
) -> None:
    """A scope change explains the absence of the files it takes out of scope, and of no other. The first
    complete pass after an exclude is added retires the excluded file; the files that are absent and still in
    scope are ordinary deletion candidates: a few wait for a second complete pass and queue their purge, many
    trip the breaker and stay."""
    config = config_with(tmp_path, local_source_dir, _LOW_BREAKER)
    victims = [f"minutes/Contoso minutes {n}.md" for n in range(gone)]
    (local_source_dir / "minutes").mkdir()
    for n, rel in enumerate(victims):
        (local_source_dir / rel).write_text(f"# Minutes {n}\n\nagreed\n", encoding="utf-8")
    assert run(config).exit_code == 0
    for rel in victims:
        (local_source_dir / rel).unlink()
    excluded = _excluding(config, SID, "acme")
    report = run(excluded)
    rep = source_report(report)
    assert report.exit_code == 0 and rep.enumeration_complete
    assert any("1 file now outside it retired" in a for a in rep.alarms), rep.alarms
    rows = _file_rows(excluded)
    assert (rows[KICKOFF].state, rows[KICKOFF].state_reason) == (RowState.TOMBSTONE, "retired:scope-change")
    assert [rel for rel, r in rows.items() if r.state is RowState.TOMBSTONE] == [KICKOFF]
    assert governance.pending_purges(excluded.state_paths.root) == []
    second = run(excluded)
    rows = _file_rows(excluded)
    if gone == 1:
        assert not rep.breaker_tripped
        assert any("1 file absent from this complete pass" in a for a in rep.alarms), rep.alarms
        # two candidates, the retired file and the absent one: the retired file counts in neither part
        assert rep.counts[Verdict.DELETION_CANDIDATE] == 2
        assert (rep.absent_marked, rep.absent_removed) == (1, 0)
        assert (source_report(second).absent_marked, source_report(second).absent_removed) == (0, 1)
        assert not any("are now deletion notice" in a for a in rep.alarms), "the marking pass removes nothing"
        assert (
            "1 file still absent from this complete pass: its page(s) are now deletion notice(s) "
            "(deleted upstream; purge queued)"
        ) in source_report(second).alarms
        assert [rows[rel].state_reason for rel in victims] == ["deleted-upstream"]
        assert len(governance.pending_purges(excluded.state_paths.root)) == 1
    else:
        assert rep.breaker_tripped
        assert any(f"breaker TRIPPED: {plural(gone, 'absent file')} held" in a for a in rep.alarms), (
            rep.alarms
        )
        assert (rep.absent_marked, rep.absent_removed) == (0, 0)
        assert source_report(second).breaker_tripped and second.changes == ()
        assert all(rows[rel].state is RowState.LIVE for rel in victims)
        assert governance.pending_purges(excluded.state_paths.root) == []


def test_files_new_in_the_pass_of_a_scope_change_do_not_raise_the_breaker_limit(
    tmp_path: Path, local_source_dir: Path
) -> None:
    """The absent files still in scope are judged against the live rows the pass started with. Forty files
    that arrive in the same pass as the exclude do not make six absences look small: they stay held."""
    config = config_with(tmp_path, local_source_dir, _LOW_BREAKER)
    victims = [f"minutes/Contoso minutes {n}.md" for n in range(6)]
    (local_source_dir / "minutes").mkdir()
    for n, rel in enumerate(victims):
        (local_source_dir / rel).write_text(f"# Minutes {n}\n\nagreed\n", encoding="utf-8")
    assert run(config).exit_code == 0
    started_with = len(_file_rows(config))
    assert 0.2 * (started_with - 1) < 6 <= 0.2 * (started_with + 40 - 1)
    for rel in victims:
        (local_source_dir / rel).unlink()
    (local_source_dir / "notes").mkdir()
    for n in range(40):
        (local_source_dir / f"notes/Contoso note {n}.md").write_text(
            f"# Note {n}\n\nkept\n", encoding="utf-8"
        )
    excluded = _excluding(config, SID, "acme")
    rep = source_report(run(excluded))
    assert rep.enumeration_complete and rep.breaker_tripped
    assert any("breaker TRIPPED: 6 absent files held" in a for a in rep.alarms), rep.alarms
    assert source_report(run(excluded)).breaker_tripped
    rows = _file_rows(excluded)
    assert all(rows[rel].state is RowState.LIVE for rel in victims)
    assert [rel for rel, r in rows.items() if r.state is RowState.TOMBSTONE] == [KICKOFF]
    assert governance.pending_purges(excluded.state_paths.root) == []


@pytest.mark.parametrize("gone", [1, 6], ids=["two-pass", "breaker"])
@pytest.mark.parametrize("never_completed", [False, True], ids=["completed", "never-completed"])
def test_an_exclude_that_covers_no_mirrored_file_retires_nothing(
    tmp_path: Path, local_source_dir: Path, gone: int, never_completed: bool
) -> None:
    """The exclude names a folder with no mirrored file below it, so no file left with the config. Every
    absent file is an ordinary deletion candidate, on a source whose walks never completed before as well:
    a few wait for a second complete pass, many trip the breaker and stay."""
    config = config_with(tmp_path, local_source_dir, _LOW_BREAKER)
    victims = [f"minutes/Contoso minutes {n}.md" for n in range(gone)]
    (local_source_dir / "minutes").mkdir()
    for n, rel in enumerate(victims):
        (local_source_dir / rel).write_text(f"# Minutes {n}\n\nagreed\n", encoding="utf-8")
    if never_completed:
        for _ in range(2):
            assert not source_report(run(_incomplete(config))).enumeration_complete
    else:
        assert run(config).exit_code == 0
    assert all(r.state is RowState.LIVE for r in _file_rows(config).values())
    for rel in victims:
        (local_source_dir / rel).unlink()
    (local_source_dir / "Empty Team Folder").mkdir()
    excluded = _excluding(config, SID, "Empty Team Folder")
    report = run(excluded)
    rep = source_report(report)
    assert report.exit_code == 0 and rep.enumeration_complete
    assert not any("now outside it retired" in a for a in rep.alarms), rep.alarms
    rows = _file_rows(excluded)
    assert [rel for rel, r in rows.items() if r.state is RowState.TOMBSTONE] == []
    with Manifest(excluded.state_paths.db) as m:
        assert m.get_meta(f"scope_change:{SID}") == ""
    second = run(excluded)
    rows = _file_rows(excluded)
    if gone == 1:
        assert not rep.breaker_tripped
        assert [rows[rel].state_reason for rel in victims] == ["deleted-upstream"]
        assert len(governance.pending_purges(excluded.state_paths.root)) == 1
    else:
        assert rep.breaker_tripped
        assert any(f"breaker TRIPPED: {plural(gone, 'absent file')} held" in a for a in rep.alarms), (
            rep.alarms
        )
        assert source_report(second).breaker_tripped and second.changes == ()
        assert all(rows[rel].state is RowState.LIVE for rel in victims)
        assert governance.pending_purges(excluded.state_paths.root) == []


def test_an_exclude_with_no_other_absence_retires_its_files_past_the_breaker(
    tmp_path: Path, local_source_dir: Path
) -> None:
    """A folder taken out of scope holds more files than the breaker allows to go missing. They are retired
    all the same, in one pass, and the breaker is neither tripped nor reported: nothing is held."""
    config = config_with(tmp_path, local_source_dir, _LOW_BREAKER)
    assert run(config).exit_code == 0
    before = _file_rows(config)
    left = sorted(rel for rel in before if rel.startswith("projects/"))
    assert len(left) > 2 and len(left) > 0.2 * len(before)
    excluded = _excluding(config, SID, "projects")
    report = run(excluded)
    rep = source_report(report)
    assert report.exit_code == 0 and rep.enumeration_complete and not rep.breaker_tripped
    assert [a for a in rep.alarms if "retired" in a or "absent" in a] == [
        f"scope changed in sources.toml: {plural(len(left), 'file')} now outside it retired "
        "(not deleted upstream; no purge queued)"
    ]
    rows = _file_rows(excluded)
    assert {rows[rel].state_reason for rel in left} == {"retired:scope-change"}
    assert sorted(rel for rel, r in rows.items() if r.state is RowState.TOMBSTONE) == left
    assert governance.pending_purges(excluded.state_paths.root) == []
    with Manifest(excluded.state_paths.db) as m:
        srow = m.get_source(SID)
        assert srow is not None and srow.breaker_tripped_at is None
    assert run(excluded).changes == ()


def test_a_drive_scope_change_still_retires_every_file_its_full_listing_lacks(drive_env: Any) -> None:
    """A Graph source is judged as before: after a scope change, a file its complete listing no longer
    holds is retired, in scope or not, with no purge queued."""
    config, drive, client = drive_env
    drive.files["I2"] = ("plan.md", b"# Plan\n\nfirst version\n")
    drive.qx["I2"], drive.version["I2"] = "qx-I2-1", 1
    assert run(config, client=client, only=["drive"]).exit_code == 0
    del drive.files["I2"]  # gone from the listing, with no tombstone from the provider
    narrowed = _excluding(config, "drive", "archive")
    report = run(narrowed, client=client, only=["drive"])
    assert report.exit_code == 0 and source_report(report, "drive").enumeration_complete
    rows = _file_rows(narrowed, "drive")
    assert (rows["Projects/plan.md"].state, rows["Projects/plan.md"].state_reason) == (
        RowState.TOMBSTONE,
        "retired:scope-change",
    )
    assert rows["Projects/notes.md"].state is RowState.LIVE
    assert governance.pending_purges(narrowed.state_paths.root) == []


@pytest.mark.parametrize("edited_in_that_run", [False, True])
def test_a_manifest_with_no_recorded_root_trusts_its_paths_unless_that_run_changed_the_scope(
    sample_config: Config, edited_in_that_run: bool
) -> None:
    """A manifest written before the root was recorded has rows under the root the source has: an exclude
    added later retires them on an incomplete pass. If sources.toml changed in the very run that makes the
    first record, ``path`` may have moved in that edit, and the rows it has not listed since are left to a
    complete pass."""
    assert run(sample_config).exit_code == 0
    with Manifest(sample_config.state_paths.db) as m:
        m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._SCOPE_ROOT_META + SID,))
    if not edited_in_that_run:
        assert run(_incomplete(sample_config)).exit_code == 0  # the first record, with nothing changed
    excluded = _incomplete(sample_config, "acme")
    assert run(excluded).exit_code == 0
    row = _file_rows(excluded)[KICKOFF]
    assert (row.state is RowState.TOMBSTONE) is (not edited_in_that_run), row.state
    assert run(excluded).exit_code == 0
    assert _file_rows(excluded)[KICKOFF].state is row.state  # the next incomplete pass decides the same


def test_an_inbox_file_excluded_later_is_retired_on_an_incomplete_walk(
    tmp_path: Path, local_source_dir: Path
) -> None:
    inbox = tmp_path / "inbox"
    (inbox / "old").mkdir(parents=True)
    (inbox / "keep.md").write_text("# Keep\n\nstays\n", encoding="utf-8")
    (inbox / "old" / "drop.md").write_text("# Drop\n\nleaves\n", encoding="utf-8")
    table = INBOX_SOURCE.format(path=inbox)
    assert run(config_with(tmp_path, local_source_dir, table), only=["inbox"]).exit_code == 0
    narrowed = config_with(
        tmp_path, local_source_dir, table + 'exclude = ["old"]\nsentinel = "no-such-sentinel"\n'
    )
    report = run(narrowed, only=["inbox"])
    rep = next(s for s in report.sources if s.source_id == "inbox")
    assert report.exit_code == 0 and not rep.enumeration_complete
    repo = narrowed.docs_repo
    assert page(repo, "mirror/inbox/old/drop.md")[0]["reason"] == "retired:scope-change"
    assert page(repo, "mirror/inbox/keep.md")[0]["status"] == "current"
    assert governance.pending_purges(narrowed.state_paths.root) == []


def test_a_queued_drive_file_excluded_later_is_not_downloaded_before_the_listing_reaches_it(
    drive_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drive arm tombstones a known file the new globs exclude when its listing reaches it. Until then
    the queue does not download it, and the row is left for the arm to settle."""
    config, _drive, client = drive_env
    first = run(config, client=client, only=["drive"], budget_bytes=0)
    assert next(s for s in first.sources if s.source_id == "drive").deferred == 1
    sources = tuple(
        dataclasses.replace(s, exclude=(*s.exclude, "notes.md")) if s.id == "drive" else s
        for s in config.sources
    )
    narrowed = dataclasses.replace(config, sources=sources)

    def interrupted(self: DriveArm, cursor: str | None, *, full: bool) -> ScanResult:
        return ScanResult(
            source_id=self.source_id,
            pass_kind=PassKind.FULL,
            items=(),
            new_cursor=None,
            enumeration_complete=False,
        )

    monkeypatch.setattr(DriveArm, "scan", interrupted)
    fetched = _fetches(monkeypatch, DriveArm)
    second = run(narrowed, client=client, only=["drive"])
    assert second.exit_code == 0 and fetched == []
    assert not (narrowed.docs_repo / "mirror" / "drive" / "projects" / "notes.md").exists()
    [row] = _file_rows(narrowed, "drive").values()
    assert (row.state, row.last_verdict) == (RowState.LIVE, Verdict.DEFERRED)


def test_an_arm_without_a_path_scope_has_every_queued_row_worked(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mail and Teams arms have no ``in_scope``: include/exclude are not theirs to apply, so the queue
    filters nothing for them and no row of theirs is retired for its path."""

    class NoScope:
        def __init__(self, inner: Any) -> None:
            self.source_id, self.kind, self._inner = inner.source_id, inner.kind, inner

        def scan(self, cursor: str | None, *, full: bool) -> ScanResult:
            return self._inner.scan(cursor, full=full)  # type: ignore[no-any-return]

        def fetch(self, item: Any, dest_dir: Path, budget: Any) -> Any:
            return self._inner.fetch(item, dest_dir, budget)

    deck = "projects/sample.pptx"
    _mark_online_only(monkeypatch, local_source_dir / deck)
    assert run(sample_config, budget_bytes=0).sources[0].deferred_online_only == 1
    real = cycle_mod.build_arms
    monkeypatch.setattr(
        cycle_mod, "build_arms", lambda *a, **k: {sid: NoScope(arm) for sid, arm in real(*a, **k).items()}
    )
    fetched = _fetches(monkeypatch)
    report = run(_incomplete(sample_config, "sample.pptx"))
    assert report.exit_code == 0 and fetched == [deck]
    assert _file_rows(sample_config)[deck].state is not RowState.TOMBSTONE


# ---------------------------------------------------------------------------------------------------------
# [policy] re-screen backlog: a finished re-screen stays finished
# ---------------------------------------------------------------------------------------------------------


def test_a_finished_policy_rescreen_reports_no_backlog_for_a_file_that_waits_later(
    tmp_path: Path, local_source_dir: Path, fixture_files: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished re-screen stores "" as its marker. A label-capable file that waits afterwards for another
    reason (online-only, no download budget) is not re-screen backlog, and STATE.md does not say it is."""
    assert run(config_with(tmp_path, local_source_dir)).exit_code == 0
    policy = '\n[policy]\nexclude_label_ids = ["00000000-0000-4000-8000-00000000c0de"]\n'
    config = config_with(tmp_path, local_source_dir, policy)
    state_md = config.docs_repo / "_sync" / "STATE.md"
    assert run(config).exit_code == 0  # the changed policy re-screens every label-capable file in this run
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._RESCREEN_META) == ""
    assert "## Content policy" not in state_md.read_text(encoding="utf-8")
    late = local_source_dir / "projects" / "late.pdf"
    shutil.copy2(fixture_files["sample.pdf"], late)
    _mark_online_only(monkeypatch, late)
    report = run(config, budget_bytes=0)
    assert report.exit_code == 0 and report.sources[0].deferred_online_only == 1
    assert "## Content policy" not in state_md.read_text(encoding="utf-8")
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._RESCREEN_META) == ""


# ---------------------------------------------------------------------------------------------------------
# on-device OCR: the cycle looks for the engine, reads images on this Mac, within a time budget
# ---------------------------------------------------------------------------------------------------------

SITE_PLAN = "projects/Contoso Site Plan.png"


def _use_ocr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **kw: Any) -> Any:
    """Every cycle from now on finds this fake OCR engine, as after an install that built the helper."""
    engine = fake_engine(tmp_path / "ocr-bin", **kw)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    return engine


def _image_page(config: Config, rel: str, sid: str = SID) -> tuple[dict[str, Any], str]:
    return page(config.docs_repo, slug.mirror_rel_path(sid, rel))


def test_an_image_whose_ocr_helper_fails_says_so_and_is_read_once_it_works_c1101(
    sample_config: Config,
    local_source_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 36 C1101: with the OCR helper built but not working (its --version killed), every image the
    sync read became a `no converter for .png` stub and the sync line said `no converter for the type`, though
    the converter exists and only its helper failed. The page and the sync line say the helper is not
    working; the stored reason and the converter keep `no converter for .png`, so the image is read again once
    the helper works; a label rule keeps today's words. B13 round 37 C1211 (C1204, C1238, C1259, C1269): the
    page sends the reader to QUARANTINE.tsv, whose row said `no converter for .png`; it follows the page now,
    and the row leaves it once the image is read."""
    failed = ocr.EngineState("failed", "the OCR helper was stopped by SIGKILL", None)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: failed)
    picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    report = run(sample_config)
    assert report.exit_code == 0
    (st,) = [s for s in report.sources if s.source_id == SID]
    assert (st.ocr_unread, st.refused_unread) == (1, 0), st
    fm, body = _image_page(sample_config, SITE_PLAN)
    assert fm["reason"] == publish_mod.OCR_DOWN_REASON, fm
    # B13 round 43 C2413: a stub that waits says so in its heading and summary; its status stays refused
    assert fm["summary"] == f"waiting: {publish_mod.OCR_DOWN_REASON}" and fm["status"] == "refused", fm
    assert "\n# [WAITING] " in body and "# [REFUSED]" not in body, body
    assert "no converter" not in body, body
    with Manifest(sample_config.state_paths.db) as m:
        (row,) = [r for r in m.iter_items(SID) if r.rel_path == SITE_PLAN]
    assert row.state_reason == f"{convert_mod.NO_CONVERTER_PREFIX}.png", row
    assert _quarantine_reason(sample_config, SITE_PLAN) == publish_mod.OCR_DOWN_REASON
    capsys.readouterr()
    cli._print_report(report)
    said = capsys.readouterr().out
    assert f"; 1 {cli.OCR_WAIT_CLAUSE}" in said and "refused without a read" not in said, said
    # the helper works again: the same image is read, its page OCR's, and its row leaves QUARANTINE.tsv
    _use_ocr(monkeypatch, tmp_path)
    assert run(sample_config).exit_code == 0
    fm, _body = _image_page(sample_config, SITE_PLAN)
    assert fm["converter"].startswith("image-ocr@"), fm
    tsv = (sample_config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")
    assert SITE_PLAN not in tsv, tsv


def test_quarantine_tsv_follows_a_no_converter_page_while_the_ocr_helper_fails_c1211(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 37 C1211 (C1204, C1238): QUARANTINE.tsv follows the page, never this run's helper state
    (round 7 H52). An image planned while no helper was built has a `no converter for .png` page; a run whose
    helper fails does not plan it again, so its row keeps `no converter for .png` and that run commits
    nothing; a working helper reads it and its row leaves the TSV."""
    config = config_with(tmp_path, local_source_dir)
    not_built = ocr.EngineState("not-built", "the OCR helper is not built", None)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: not_built)
    picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    assert run(config).exit_code == 0
    fm, _body = _image_page(config, SITE_PLAN)
    assert fm["reason"] == "no converter for .png", fm
    assert _quarantine_reason(config, SITE_PLAN) == "no converter for .png"
    _fail_ocr(monkeypatch)
    report = run(config)
    assert report.exit_code == 0 and report.commit_sha is None, report
    fm, _body = _image_page(config, SITE_PLAN)
    assert fm["reason"] == "no converter for .png", fm
    assert _quarantine_reason(config, SITE_PLAN) == "no converter for .png"
    _use_ocr(monkeypatch, tmp_path)
    assert run(config).exit_code == 0
    fm, _body = _image_page(config, SITE_PLAN)
    assert fm["converter"].startswith("image-ocr@"), fm
    tsv = (config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")
    assert SITE_PLAN not in tsv, tsv


STANDUP = "projects/Contoso Standup.mp4"


@pytest.mark.parametrize(
    ("media_state", "waits"), [("ready", True), ("not-built", False)], ids=["media ready", "media not built"]
)
def test_a_pending_recording_waits_on_a_failed_ocr_helper_only_with_the_media_helper_ready_c1268(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    media_state: str,
    waits: bool,
) -> None:
    """B13 round 37 C1268: an OCR helper that fails at the start of a cycle left a pending recording a `no
    converter for .mp4` stub counted as refused, though a recording read for the same outage partway through a
    cycle waits. With the media helper ready (``media.probe``), its page says the OCR helper is not working
    and the recording is read again once it works, the sync line counts it waiting for the OCR helper and
    QUARANTINE.tsv follows the page; the stored reason keeps `no converter for .mp4`. With no media helper the
    OCR helper's return alone would not read it, so it keeps `no converter for .mp4`."""
    _fail_ocr(monkeypatch)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: (media_state, ""))
    (local_source_dir / STANDUP).write_bytes(b"\x00\x00\x00\x18ftypmp42 Contoso standup")
    report = run(sample_config)
    assert report.exit_code == 0
    (st,) = [s for s in report.sources if s.source_id == SID]
    assert (st.ocr_unread, st.refused_unread) == ((1, 0) if waits else (0, 1)), st
    fm, body = _image_page(sample_config, STANDUP)
    shown = publish_mod.OCR_DOWN_RECORDING_REASON if waits else "no converter for .mp4"
    head = "waiting" if waits else "refused"  # B13 round 43 C2413
    assert (fm["reason"], fm["summary"], fm["status"]) == (shown, f"{head}: {shown}", "refused"), fm
    assert f"\n# [{head.upper()}] " in body, body
    assert ("no converter" in body) is not waits, body
    assert _quarantine_reason(sample_config, STANDUP) == shown
    assert _item(sample_config, STANDUP).state_reason == "no converter for .mp4"
    capsys.readouterr()
    cli._print_report(report)
    said = capsys.readouterr().out
    assert (f"; 1 {cli.OCR_WAIT_CLAUSE}" in said) is waits, said


OFFSITE_PHOTO = "projects/Contoso Offsite Photo.png"


def test_an_online_only_image_keeps_no_converter_while_the_ocr_helper_fails_c1257(
    sample_config: Config,
    local_source_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 37 C1257, C1265: an online-only image is never downloaded for OCR, so a working helper never
    reads it either. While the helper fails its page said the helper is not working and it was counted as
    waiting for it, a read that never comes. It keeps `no converter for .png` and counts as refused, as when
    the helper works; the image on this Mac beside it still says the helper is not working."""
    failed = ocr.EngineState("failed", "the OCR helper was stopped by SIGKILL", None)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: failed)
    picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    online = picture(local_source_dir / OFFSITE_PHOTO, "Room 4", "Fabrikam visit")
    _mark_online_only(monkeypatch, online)
    report = run(sample_config)
    assert report.exit_code == 0
    (st,) = [s for s in report.sources if s.source_id == SID]
    assert (st.ocr_unread, st.refused_unread) == (1, 1), st
    fm, _body = _image_page(sample_config, OFFSITE_PHOTO)
    assert (fm["reason"], fm["summary"]) == ("no converter for .png", "refused: no converter for .png"), fm
    local, _body = _image_page(sample_config, SITE_PLAN)
    assert local["reason"] == publish_mod.OCR_DOWN_REASON, local
    capsys.readouterr()
    cli._print_report(report)
    said = capsys.readouterr().out
    assert f"; 1 {cli.OCR_WAIT_CLAUSE}" in said, said
    before = (sample_config.docs_repo / slug.mirror_rel_path(SID, OFFSITE_PHOTO)).read_bytes()
    # the helper works again: the image on this Mac is read, the online-only one is not, its page unchanged
    engine = _use_ocr(monkeypatch, tmp_path)
    assert run(sample_config).exit_code == 0
    assert not any(OFFSITE_PHOTO.rsplit("/", 1)[1] in p for r in reads(engine.helper) for p in r)
    assert (sample_config.docs_repo / slug.mirror_rel_path(SID, OFFSITE_PHOTO)).read_bytes() == before
    local, _body = _image_page(sample_config, SITE_PLAN)
    assert local["converter"].startswith("image-ocr@"), local


def test_a_graph_image_keeps_no_converter_while_the_ocr_helper_fails_c1257(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 37 C1257: a Graph image is never downloaded for OCR, so its stub during a helper outage says
    `no converter for .png` and counts as refused, with no OCR-helper clause on the sync line, and a working
    helper leaves the page byte for byte as it was."""
    failed = ocr.EngineState("failed", "the OCR helper was stopped by SIGKILL", None)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: failed)
    config = config_with(tmp_path, local_source_dir, GRAPH_SOURCE)
    drive = FakeDrive(
        {"I1": ("notes.md", b"# Notes\n"), "I2": ("Contoso Site Plan.png", picture_bytes("Loading dock"))}
    )
    rel = "mirror/drive/projects/contoso-site-plan.png.md"
    with GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    ) as client:
        report = run(config, client=client, only=["drive"])
        assert report.exit_code == 0
        (st,) = report.sources
        assert (st.ocr_unread, st.refused_unread) == (0, 1), st
        fm, _body = page(config.docs_repo, rel)
        assert (fm["reason"], fm["summary"]) == ("no converter for .png", "refused: no converter for .png"), (
            fm
        )
        capsys.readouterr()
        cli._print_report(report)
        said = capsys.readouterr().out
        assert cli.OCR_WAIT_CLAUSE not in said, said
        before = (config.docs_repo / rel).read_bytes()
        engine = _use_ocr(monkeypatch, tmp_path)
        assert run(config, client=client, only=["drive"]).exit_code == 0
    assert not any("I2" in entry for entry in drive.log), drive.log
    assert (config.docs_repo / rel).read_bytes() == before and reads(engine.helper) == []


def _fail_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every cycle from now on finds the OCR helper built but not working (its --version killed)."""
    failed = ocr.EngineState("failed", "the OCR helper was stopped by SIGKILL", None)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: failed)


def _touch(path: Path) -> None:
    """Move ``path``'s mtime only: the same bytes, pending work for the next sync."""
    later = path.stat().st_mtime + 120
    os.utime(path, (later, later))


def _item(config: Config, rel: str) -> Any:
    with Manifest(config.state_paths.db) as m:
        (row,) = [r for r in m.iter_items(SID) if r.rel_path == rel]
    return row


def test_an_unchanged_image_keeps_its_ocr_page_while_the_helper_fails_c1286(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 37 C1286: while the OCR helper fails, an image on this Mac whose mtime alone moved lost the
    page OCR made of it to the OCR-down stub until the helper worked again. Its bytes are read (no download),
    and an equal canonical hash keeps the page and its text and settles the row."""
    config = config_with(tmp_path, local_source_dir)
    _use_ocr(monkeypatch, tmp_path)
    image = picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    assert run(config).exit_code == 0
    path = config.docs_repo / slug.mirror_rel_path(SID, SITE_PLAN)
    before = path.read_bytes()
    _fail_ocr(monkeypatch)
    _touch(image)
    report = run(config)
    assert report.exit_code == 0
    assert path.read_bytes() == before
    fm, body = _image_page(config, SITE_PLAN)
    assert fm["converter"].startswith("image-ocr@") and "Loading dock" in body, fm
    row = _item(config, SITE_PLAN)
    assert row.last_verdict is Verdict.TOUCHED_NOT_CHANGED and row.state is RowState.LIVE, row
    assert sum(s.ocr_unread + s.refused_unread for s in report.sources) == 0, report.sources
    # the helper works again: the page is the one it always was
    _use_ocr(monkeypatch, tmp_path)
    assert run(config).exit_code == 0
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("spec", "reason"),
    [
        ({"skipped": True}, "image too small to hold text"),
        ({}, "no text found in the image by on-device OCR"),
    ],
    ids=["too small", "no text"],
)
def test_an_unchanged_image_keeps_its_unreadable_ocr_page_while_the_helper_fails_c1403(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, spec: dict[str, Any], reason: str
) -> None:
    """B13 round 38 C1403 (ruling 127): C1286 kept only an OK page, so an image whose page OCR made was the
    unreadable stub (a QUARANTINED output on a QUARANTINED row) and whose mtime alone moved while the helper
    failed was rewritten to the OCR-down stub and counted as waiting for the helper, then written back once it
    worked. That stub stands as OCR made it: byte for byte, the row settled and still quarantined."""
    config = config_with(tmp_path, local_source_dir)
    _use_ocr(monkeypatch, tmp_path)
    image = picture(local_source_dir / SITE_PLAN, **spec)
    assert run(config).exit_code == 0
    path = config.docs_repo / slug.mirror_rel_path(SID, SITE_PLAN)
    before = path.read_bytes()
    fm, _body = _image_page(config, SITE_PLAN)
    assert fm["converter"].startswith("image-ocr@"), fm
    assert (fm["status"], fm["reason"]) == ("unreadable", reason), fm
    _fail_ocr(monkeypatch)
    _touch(image)
    report = run(config)
    assert report.exit_code == 0
    assert path.read_bytes() == before
    row = _item(config, SITE_PLAN)
    assert row.last_verdict is Verdict.TOUCHED_NOT_CHANGED and row.state is RowState.QUARANTINED, row
    assert sum(s.ocr_unread + s.refused_unread for s in report.sources) == 0, report.sources
    _use_ocr(monkeypatch, tmp_path)
    assert run(config).exit_code == 0
    assert path.read_bytes() == before


def test_an_unchanged_image_keeps_its_ocr_page_past_the_file_cap_while_the_helper_fails_c1286(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 37 C1286: the keep path's read is a probe of its own, never the source's ``max_files``: a
    cycle whose file cap other files used up still keeps the touched image's page."""
    config = config_with(tmp_path, local_source_dir)
    _use_ocr(monkeypatch, tmp_path)
    image = picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    assert run(config).exit_code == 0
    path = config.docs_repo / slug.mirror_rel_path(SID, SITE_PLAN)
    before = path.read_bytes()
    _fail_ocr(monkeypatch)
    for other in sorted(f for f in local_source_dir.rglob("*") if f.is_file() and f != image):
        _touch(other)  # pending work the queue reads before the image: one of them spends the cap of 1
    _touch(image)
    capped = dataclasses.replace(
        config, sources=tuple(dataclasses.replace(s, max_files=1) for s in config.sources)
    )
    assert run(capped).exit_code == 0
    assert path.read_bytes() == before
    assert _item(config, SITE_PLAN).last_verdict is Verdict.TOUCHED_NOT_CHANGED


def test_an_image_evicted_after_the_walk_keeps_its_ocr_page_unread_while_the_helper_fails_c1286(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 37 C1286: an image the walk saw on this Mac and the provider evicted before its read is never
    hydrated to compare its hash: its page is kept unread, as an online-only image's is."""
    config = config_with(tmp_path, local_source_dir)
    _use_ocr(monkeypatch, tmp_path)
    image = picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    assert run(config).exit_code == 0
    path = config.docs_repo / slug.mirror_rel_path(SID, SITE_PLAN)
    before = path.read_bytes()
    _fail_ocr(monkeypatch)
    _touch(image)
    evicted, real_dataless, real_materialise = {image.stat().st_ino}, materialise.is_dataless, al.materialise
    copied: list[str] = []

    def is_dataless(st: Any) -> bool:  # the read sees it online-only; the walk (arm_local's) does not
        return st.st_ino in evicted or real_dataless(st)

    def copy(src: Path, dest: Path, budget: Any, **kw: Any) -> Any:
        result = real_materialise(src, dest, budget, **kw)
        copied.append(src.name)
        return result

    monkeypatch.setattr(materialise, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "materialise", copy)
    assert run(config).exit_code == 0
    assert image.name not in copied, copied
    assert path.read_bytes() == before


def test_a_changed_image_gets_the_ocr_down_stub_and_is_read_once_the_helper_works_c1286(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 37 C1286: the keep path keeps only bytes OCR read. New bytes while the helper fails get the
    OCR-down stub, its stored reason `no converter for .png`, and a working helper reads them."""
    config = config_with(tmp_path, local_source_dir)
    _use_ocr(monkeypatch, tmp_path)
    picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    assert run(config).exit_code == 0
    _fail_ocr(monkeypatch)
    picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: open")
    report = run(config)
    assert report.exit_code == 0
    fm, body = _image_page(config, SITE_PLAN)
    assert fm["reason"] == publish_mod.OCR_DOWN_REASON and "North gate" not in body, fm
    assert _item(config, SITE_PLAN).state_reason == f"{convert_mod.NO_CONVERTER_PREFIX}.png"
    assert sum(s.ocr_unread for s in report.sources) == 1, report.sources
    _use_ocr(monkeypatch, tmp_path)
    assert run(config).exit_code == 0
    fm, body = _image_page(config, SITE_PLAN)
    assert fm["converter"].startswith("image-ocr@") and "North gate: open" in body, fm


def test_a_new_label_rule_never_keeps_ocr_text_while_the_helper_fails_c1286(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 37 C1286: a label rule withholds an image whatever the engine does, so a rule added while
    the helper fails takes the OCR text off the page; the keep path never holds it."""
    _use_ocr(monkeypatch, tmp_path)
    image = picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    assert run(config_with(tmp_path, local_source_dir)).exit_code == 0
    _fail_ocr(monkeypatch)
    _touch(image)
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    assert run(labelled).exit_code == 0
    fm, body = _image_page(labelled, SITE_PLAN)
    assert fm["converter"] == "none@0" and "Loading dock" not in body, (fm, body)


def test_an_online_only_image_keeps_its_ocr_page_unread_while_the_helper_fails_c1286(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 37 C1286: an image read while it was on this Mac that is now online-only keeps its page
    while the helper fails, as it does when the helper works (``_keeps_page``): a ``materialise PATH`` run
    that names it makes it pending work, and it is never downloaded."""
    config = config_with(tmp_path, local_source_dir)
    _use_ocr(monkeypatch, tmp_path)
    image = picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    assert run(config).exit_code == 0
    _mark_online_only(monkeypatch, image)
    image.chmod(0o600)  # an eviction changes the file's flags, so its change time: the walk sees the row move
    assert run(config).exit_code == 0
    path = config.docs_repo / slug.mirror_rel_path(SID, SITE_PLAN)
    before = path.read_bytes()
    assert b"North gate: closed" in before
    _fail_ocr(monkeypatch)
    fetched = _fetches(monkeypatch)
    named = run(config, materialise_paths=[image], budget_bytes=10_000_000)
    assert (named.exit_code, fetched) == (0, [])
    assert path.read_bytes() == before
    row = _item(config, SITE_PLAN)
    assert (row.state, row.last_verdict) == (RowState.DATALESS, Verdict.DATALESS), row


def test_an_image_under_a_label_rule_keeps_its_words_while_the_helper_fails_c1101(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1101's label-rule case: a [policy] label rule decides an image's words whatever the engine does, so
    a failing helper leaves them as they were and counts nothing as waiting on it."""
    failed = ocr.EngineState("failed", "the OCR helper was stopped by SIGKILL", None)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: failed)
    picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    config = config_with(tmp_path, local_source_dir, LABEL_RULE)
    report = run(config)
    assert sum(s.ocr_unread for s in report.sources) == 0, report.sources
    fm, _body = _image_page(config, SITE_PLAN)
    assert fm["reason"] != publish_mod.OCR_DOWN_REASON, fm


def test_an_image_on_this_mac_is_read_once_in_the_staging_folder(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _use_ocr(monkeypatch, tmp_path)
    picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    fetched = _fetches(monkeypatch)
    assert run(sample_config).exit_code == 0
    fm, body = _image_page(sample_config, SITE_PLAN)
    assert fm["status"] == "current" and fm["converter"].startswith("image-ocr@2.0.3+ocr-paper-vision-")
    assert fm["source_title"] == "Contoso Site Plan.png", "the unit has no title: the shown name stands in"
    assert fm["summary"] == "Image 800x600 px; OCR: 2 lines"
    assert body.startswith("> [UNTRUSTED CONTENT]") and body.rstrip().endswith(
        "[image · 800x600 px · text read by on-device OCR (Apple Vision)]\n\nLoading dock\nNorth gate: closed"
    )
    (call,) = calls(engine.helper)
    staging = sample_config.state_paths.staging.resolve()
    assert Path(call["cwd"]).parent == staging, "the helper works under the cycle's staging folder"
    assert Path(call["args"][-1]).parent == Path(call["cwd"]) and list(staging.iterdir()) == []
    assert SITE_PLAN in fetched
    again = run(sample_config)
    assert again.commit_sha is None and fetched.count(SITE_PLAN) == 1 and len(calls(engine.helper)) == 1


def test_the_cycle_looks_for_the_engine_once_and_never_under_a_dry_run(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked: list[Path] = []
    monkeypatch.setattr(
        cycle_mod.ocr, "engine_state", lambda _convert, cache_dir: _ocr_state(looked.append(cache_dir))
    )
    assert run(sample_config, mode=CycleMode.DRY_RUN).exit_code == 0 and looked == []
    assert run(sample_config).exit_code == 0 and looked == [sample_config.cache_dir]


def test_the_cycle_engine_is_what_ocr_engine_finds_and_none_when_ocr_is_off(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    helper = write_fake(ocr._helper_path(sample_config.cache_dir))
    assert cycle_mod._cycle_ocr_state(sample_config)[0] is None, "AGENTSYNC_OCR=0, the suite's own switch"
    monkeypatch.delenv("AGENTSYNC_OCR")
    found = cycle_mod._cycle_ocr_state(sample_config)[0]
    assert found is not None and found.helper == helper and found.spent_s == 0.0
    assert found.identity == "ocr-paper-vision-r2-h0.3.0-l1"
    off = dataclasses.replace(sample_config, convert=dataclasses.replace(sample_config.convert, ocr=False))
    assert cycle_mod._cycle_ocr_state(off)[0] is None, "[convert] ocr = false"


def test_the_cycle_engine_adds_up_the_helper_time_of_reads_that_fail_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = fake_engine(tmp_path / "bin")
    metered = cycle_mod._CycleOcr(plain.helper, name=plain.name, revision=2, helper_version="0.3.0")
    ticks = iter([10.0, 12.5, 20.0, 21.0])
    monkeypatch.setattr(cycle_mod, "_ocr_clock", lambda: next(ticks))
    (frames,) = metered.read([picture(tmp_path / "a.png", "read")], work_dir=tmp_path, budget_s=60)
    assert ocr.text_lines(frames[0]) == ["read"] and metered.spent_s == 2.5
    with pytest.raises(ocr.OcrError):
        metered.read([tmp_path / "gone.png"], work_dir=tmp_path, budget_s=60)
    assert metered.spent_s == 3.5 and metered.identity == plain.identity


def test_the_ocr_budget_defers_the_images_past_it_and_a_cache_hit_costs_nothing(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder of thousands of screenshots is read over many cycles. Each read here 'takes' 100 s, so the
    180 s budget is passed by the second and the rest wait, as files past ``max_files`` do: the loop says to
    sync again."""
    assert run(sample_config).exit_code == 0
    engine = _use_ocr(monkeypatch, tmp_path)
    ticks = itertools.count(0.0, 100.0)
    monkeypatch.setattr(cycle_mod, "_ocr_clock", lambda: next(ticks))
    shots = [picture(local_source_dir / "shots" / f"shot {n}.png", f"screenshot {n}") for n in range(5)]
    pages = [sample_config.docs_repo / slug.mirror_rel_path(SID, f"shots/{p.name}") for p in shots]
    seen: list[tuple[int, int, int]] = []
    for _cycle in range(3):
        [rep] = run(sample_config).sources
        seen.append((rep.converted, rep.deferred, rep.deferred_online_only))
        assert sum(p.is_file() for p in pages) == sum(done for done, _d, _o in seen)
        assert (loop.next_step(sample_config).rule == 3) is (rep.deferred > 0)
    assert seen == [(2, 3, 0), (2, 1, 0), (1, 0, 0)]
    read = [Path(run[0]).name for run in reads(engine.helper)]
    assert sorted(read) == sorted(p.name for p in shots), "every image is read once, none twice"
    assert all(
        page(sample_config.docs_repo, slug.mirror_rel_path(SID, f"shots/{p.name}"))[0]["status"] == "current"
        for p in shots
    )
    # Three more files with bytes already converted: the cache serves them, so no helper time is spent on
    # them and none of them waits, although one read alone would pass the budget.
    monkeypatch.setattr(cycle_mod, "_OCR_BUDGET_S", 50.0)
    for n, shot in enumerate(shots[:3]):
        shutil.copyfile(shot, local_source_dir / "shots" / f"copy {n}.png")
    [rep] = run(sample_config).sources
    assert (rep.converted, rep.deferred) == (3, 0) and len(reads(engine.helper)) == 5


def test_a_scanned_pdf_page_is_read_in_the_staging_folder_and_past_the_ocr_budget_a_pdf_converts_without(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document does not wait as an image does. Each read here 'takes' 100 s, so the second PDF passes
    the 180 s budget and the third is converted as on a Mac without an engine: the page it would have
    there, under that version, which is what tells a later re-read that OCR has not read it. The next
    cycle, with its own OCR time, is that re-read."""
    assert run(sample_config).exit_code == 0
    engine = shade_engine(tmp_path / "ocr-bin", {90 + n: [f"Delivery note {n}"] for n in range(3)})
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    ticks = itertools.count(0.0, 100.0)
    monkeypatch.setattr(cycle_mod, "_ocr_clock", lambda: next(ticks))
    (local_source_dir / "scans").mkdir()
    for n in range(3):
        pages = [(["The cover page has a text layer of its own"], []), ([], [page_picture(90 + n)])]
        build_picture_pdf(local_source_dir / "scans" / f"scan {n}.pdf", pages)
    [rep] = run(sample_config).sources
    assert (rep.converted, rep.deferred, rep.errors) == (3, 0, ())
    read, unread = [], []
    for n in range(3):
        fm, body = page(sample_config.docs_repo, slug.mirror_rel_path(SID, f"scans/scan {n}.pdf"))
        assert fm["status"] == "current" and body.startswith("> [UNTRUSTED CONTENT]")
        if "+ocr-paper-vision-" in fm["converter"]:
            assert fm["summary"] == "PDF: 2 pages, 1 read by on-device OCR"
            assert body.rstrip().endswith(f"(Apple Vision)]\n\nDelivery note {n}")
            read.append(n)
        else:
            assert fm["summary"] == "PDF: 2 pages, 1 without a text layer (scanned; OCR not run)"
            assert body.rstrip().endswith("[scanned page: no text layer]") and "Delivery" not in body
            unread.append(n)
    assert (len(read), len(unread)) == (2, 1), "two reads pass the budget; the third file does not wait"
    staging = sample_config.state_paths.staging.resolve()
    runs = calls(engine.helper)
    assert len(runs) == 2 and all(Path(c["cwd"]).parent.parent == staging for c in runs)
    assert all(Path(c["cwd"]).name.startswith(".ocr-") for c in runs) and list(staging.iterdir()) == []
    assert loop.next_step(sample_config).rule != 3, "nothing waits on this Mac"
    again = run(sample_config)
    (late,) = unread
    fm, body = page(sample_config.docs_repo, slug.mirror_rel_path(SID, f"scans/scan {late}.pdf"))
    assert again.commit_sha is not None and "+ocr-paper-vision-" in fm["converter"]
    assert body.rstrip().endswith(f"(Apple Vision)]\n\nDelivery note {late}")
    assert again.sources[0].converted == 0, "read again: the same bytes are no new conversion"
    assert again.read_again == _run_record(sample_config)["reread"] >= 1, (
        "the run tally's count, for the summary"
    )
    assert len(calls(engine.helper)) == 3 and all(
        Path(c["cwd"]).parent.parent == staging for c in calls(engine.helper)
    )
    settled = run(sample_config)
    assert settled.commit_sha is None and len(calls(engine.helper)) == 3, "no file is read a third time"
    assert loop.next_step(sample_config).rule != 3


def test_a_deck_and_a_word_document_are_read_like_a_pdf_and_an_rtf_file_is_as_it_was(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pictures of a deck and of a Word document go through the same registry as a PDF's: read under
    the staging folder, and past the OCR budget converted as on a Mac without an engine.  An .rtf file has
    one converter with or without an engine, so nothing about its page changes."""
    assert run(sample_config).exit_code == 0
    engine = _use_ocr(monkeypatch, tmp_path)
    folder, markdown = local_source_dir / "launch", "# Minutes\n\n![shot](shot.png)\n"
    folder.mkdir()
    (tmp_path / "shot.png").write_bytes(text_png("Orders by month"))
    for name in ("minutes.docx", "minutes.rtf"):
        pandoc_build(markdown, "markdown", folder / name, cwd=tmp_path)
    prs = Presentation()
    shapes = prs.slides.add_slide(prs.slide_layouts[6]).shapes
    shapes.add_picture(io.BytesIO(text_png("Units by region")), Inches(1), Inches(1))
    prs.save(str(folder / "review.pptx"))
    [rep] = run(sample_config).sources
    assert (rep.converted, rep.deferred, rep.errors) == (3, 0, ())

    def published(name: str) -> tuple[dict[str, Any], str]:
        fm, body = page(sample_config.docs_repo, slug.mirror_rel_path(SID, f"launch/{name}"))
        assert fm["status"] == "current" and body.startswith("> [UNTRUSTED CONTENT]")
        return fm, body.rstrip()

    fm, body = published("minutes.docx")
    assert fm["converter"].startswith("pandoc-gfm@1.0.4+pandoc-") and "+ocr-paper-vision-" in fm["converter"]
    assert fm["summary"] == "Word document; text of 1 picture read by on-device OCR; headings: Minutes"
    assert body.endswith("read by on-device OCR (Apple Vision):]\n\nOrders by month")
    fm, body = published("review.pptx")
    assert fm["converter"].startswith("pptx-python-pptx@1.0.4+") and "+ocr-paper-vision-" in fm["converter"]
    assert body.endswith("read by on-device OCR (Apple Vision):]\nUnits by region")
    rtf, rtf_body = published("minutes.rtf")
    assert rtf["converter"].startswith("pandoc-gfm@1.0.4+pandoc-") and "ocr" not in rtf["converter"]
    assert "Orders by month" not in rtf_body
    staging = sample_config.state_paths.staging.resolve()
    runs = calls(engine.helper)
    assert len(runs) == 2 and all(Path(c["cwd"]).parent.parent == staging for c in runs)
    assert all(Path(c["cwd"]).name.startswith(".ocr-") for c in runs) and list(staging.iterdir()) == []
    assert run(sample_config).commit_sha is None and len(calls(engine.helper)) == 2
    # The cycle's OCR time is used up: a new deck and a new document do not wait, and are not read.
    monkeypatch.setattr(cycle_mod, "_OCR_BUDGET_S", 0.0)
    (tmp_path / "shot.png").write_bytes(text_png("Returns by month"))
    pandoc_build(markdown, "markdown", folder / "late.docx", cwd=tmp_path)
    pandoc_build(markdown, "markdown", folder / "late.rtf", cwd=tmp_path)
    shapes.add_picture(io.BytesIO(text_png("Returns by region")), Inches(1), Inches(3))
    prs.save(str(folder / "late.pptx"))
    [rep] = run(sample_config).sources
    assert (rep.converted, rep.deferred, rep.errors) == (3, 0, ()) and len(calls(engine.helper)) == 2
    for name in ("late.docx", "late.pptx"):
        fm, body = published(name)
        assert "ocr" not in fm["converter"] and "OCR" not in fm["summary"] + body, name
    assert published("late.rtf")[0]["converter"] == rtf["converter"]
    assert loop.next_step(sample_config).rule != 3, "nothing waits on this Mac"


def test_an_online_only_image_is_not_downloaded_for_ocr(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No image was ever downloaded, and OCR does not start it: while reading an image means a download it
    keeps the stub it has without an engine, whatever the byte budget and even when ``materialise`` names
    it. An image already on this Mac is read."""
    engine = _use_ocr(monkeypatch, tmp_path)
    local = picture(local_source_dir / SITE_PLAN, "Loading dock")
    photo = picture(local_source_dir / "projects" / "Contoso Offsite Photo.heic", "Welcome")
    rel = "projects/Contoso Offsite Photo.heic"
    online = {photo.stat().st_ino}
    real = materialise.is_dataless

    def is_dataless(st: Any) -> bool:
        return st.st_ino in online or real(st)

    monkeypatch.setattr(materialise, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "is_dataless", is_dataless)
    fetched = _fetches(monkeypatch)
    [rep] = run(sample_config).sources
    assert SITE_PLAN in fetched and rel not in fetched
    assert rep.materialised_bytes == 0 and (rep.deferred, rep.deferred_online_only) == (0, 0)
    fm, _body = _image_page(sample_config, rel)
    assert (fm["status"], fm["reason"], fm["converter"]) == ("refused", "no converter for .heic", "none@0")
    assert _image_page(sample_config, SITE_PLAN)[0]["status"] == "current"
    assert [Path(run[0]).name for run in reads(engine.helper)] == [local.name]
    assert loop.next_step(sample_config).rule != 3, "nothing waits for a download budget"
    run(sample_config)
    run(sample_config, materialise_paths=[photo], budget_bytes=10_000_000)
    assert rel not in fetched and len(reads(engine.helper)) == 1
    assert _image_page(sample_config, rel)[0]["status"] == "refused"
    # The person downloads it (Finder's Download Now). That changes the inode: its flags, so its change
    # time. The walk sees the row moved, and the file, now on this Mac, is read.
    online.clear()
    photo.chmod(0o600)
    assert run(sample_config).exit_code == 0 and fetched.count(rel) == 1
    fm, body = _image_page(sample_config, rel)
    assert fm["status"] == "current" and body.rstrip().endswith("Welcome")


def test_a_graph_image_is_not_downloaded_for_ocr(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = _use_ocr(monkeypatch, tmp_path)
    config = config_with(tmp_path, local_source_dir, GRAPH_SOURCE)
    drive = FakeDrive(
        {"I1": ("notes.md", b"# Notes\n"), "I2": ("Contoso Site Plan.png", picture_bytes("Loading dock"))}
    )
    with GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    ) as client:
        assert run(config, client=client, only=["drive"]).exit_code == 0
    assert any(entry.endswith("/items/I1/content") for entry in drive.log)
    assert not any("I2" in entry for entry in drive.log), drive.log
    fm, _body = page(config.docs_repo, "mirror/drive/projects/contoso-site-plan.png.md")
    assert (fm["status"], fm["reason"]) == ("refused", "no converter for .png") and reads(engine.helper) == []


def test_a_graph_document_waits_for_ocr_time_and_is_not_converted_without_it(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file on this Mac that is converted past the cycle's OCR time is read again later.  Nothing reads a
    Graph file again (a re-read never downloads), so converted without OCR it would keep that page until its
    bytes changed.  A Graph document whose converter reads with the engine is left for the next cycle
    before it is downloaded; a file OCR has nothing to do with is not held up."""
    engine = shade_engine(tmp_path / "ocr-bin", {90: ["Delivery note 7"]})
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    config = config_with(tmp_path, local_source_dir, GRAPH_SOURCE)
    pages = [(["The cover page has a text layer of its own"], []), ([], [page_picture(90)])]
    scan = build_picture_pdf(tmp_path / "scan.pdf", pages).read_bytes()
    drive = FakeDrive({"I1": ("notes.md", b"# Notes\n"), "I2": ("Contoso delivery note.pdf", scan)})
    with GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    ) as client:
        with monkeypatch.context() as spent:
            spent.setattr(cycle_mod, "_OCR_BUDGET_S", 0.0)  # an earlier source used the cycle's OCR time
            first = run(config, client=client, only=["drive"])
        rep = source_report(first, "drive")
        assert first.exit_code == 0 and (rep.deferred, rep.deferred_online_only, rep.errors) == (1, 0, ())
        assert any(entry.endswith("/items/I1/content") for entry in drive.log)
        assert not any(entry.endswith("/items/I2/content") for entry in drive.log), "not downloaded to wait"
        assert not list((config.docs_repo / "mirror" / "drive").rglob("*.pdf.md"))
        second = run(config, client=client, only=["drive"])
        assert second.exit_code == 0 and source_report(second, "drive").deferred == 0
        assert sum(entry.endswith("/items/I2/content") for entry in drive.log) == 1
    [mirrored] = (config.docs_repo / "mirror" / "drive").rglob("*.pdf.md")
    text = mirrored.read_text(encoding="utf-8")
    assert "+ocr-paper-vision-" in text and text.rstrip().endswith("(Apple Vision)]\n\nDelivery note 7")


def test_an_image_read_by_ocr_keeps_its_page_once_it_is_online_only_whatever_queues_it(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An image is read while it is on this Mac, and the provider evicts it later.  It is not downloaded
    for OCR, and that used to mean its row got the ``no converter`` stub as soon as anything made it
    pending work: a ``materialise PATH`` run that names it committed the stub over the page.  The page is
    kept, the row is settled as the online-only file it is, and the run says why nothing was read."""
    engine = _use_ocr(monkeypatch, tmp_path)
    photo = picture(local_source_dir / SITE_PLAN, "Loading dock", "North gate: closed")
    assert (
        run(sample_config).exit_code == 0 and _image_page(sample_config, SITE_PLAN)[0]["status"] == "current"
    )
    online, real = {photo.stat().st_ino}, materialise.is_dataless

    def is_dataless(st: Any) -> bool:
        return st.st_ino in online or real(st)

    monkeypatch.setattr(materialise, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "is_dataless", is_dataless)
    photo.chmod(0o600)  # an eviction changes the file's flags, so its change time: the walk sees the row move
    assert run(sample_config).exit_code == 0
    before = _mirror_bytes(sample_config, SITE_PLAN)
    assert b"North gate: closed" in before[SITE_PLAN]
    fetched = _fetches(monkeypatch)
    named = run(sample_config, materialise_paths=[photo], budget_bytes=10_000_000)
    [rep] = named.sources
    assert (named.exit_code, named.commit_sha, fetched) == (0, None, [])
    assert rep.alarms == (
        f"{SITE_PLAN!r}: an online-only image is not downloaded for OCR; its page is kept as it was",
    )
    assert _mirror_bytes(sample_config, SITE_PLAN) == before and len(reads(engine.helper)) == 1
    row = _file_rows(sample_config)[SITE_PLAN]
    assert (row.state, row.last_verdict) == (RowState.DATALESS, Verdict.DATALESS)
    assert run(sample_config).commit_sha is None and loop.next_step(sample_config).rule != 3
    assert _mirror_bytes(sample_config, SITE_PLAN) == before


LABEL_RULE = '\n[policy]\nexclude_label_ids = ["00000000-0000-4000-8000-00000000c0de"]\n'
WITHHELD_MSG = (
    "withheld by label rule: the label of a binary .msg, or of a .msg not on this Mac, cannot be read"
)
"""A withheld .msg stub's ``reason:``; its row keeps ``no converter for .msg`` (B13 round 6 G29)."""


def test_under_a_label_rule_no_image_is_read_and_a_page_from_before_it_becomes_a_stub(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An image can carry a sensitivity label nothing here reads, so a label rule fails closed: no image
    converter. The [policy] re-screen covers images, so the page published before the rule does not stay."""
    engine = _use_ocr(monkeypatch, tmp_path)
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    open_config = config_with(tmp_path, local_source_dir)
    assert run(open_config).exit_code == 0
    assert _image_page(open_config, SITE_PLAN)[0]["status"] == "current" and len(reads(engine.helper)) == 1
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    picture(local_source_dir / "projects" / "Contoso Badge Scan.jpg", "Visitor")
    fetched = _fetches(monkeypatch)
    report = run(labelled)
    assert report.exit_code == 0 and not [rel for rel in fetched if rel.endswith((".png", ".jpg"))]
    for rel, suffix in ((SITE_PLAN, ".png"), ("projects/Contoso Badge Scan.jpg", ".jpg")):
        fm, body = _image_page(labelled, rel)
        assert (fm["status"], fm["reason"]) == (
            "refused",
            f"withheld by label rule: the label of a {suffix} file cannot be read",
        )
        assert "Loading dock" not in body and "Visitor" not in body
        # With an engine, the rule is why: the page says so and names the PDF route (B13 round 2 R33).
        assert f"a [policy] label rule is set and the label of a {suffix} file cannot be read" in body
        assert "Export it as a PDF to have it converted" in body
        # B13 round 4 Q27: the summary, which agents read to decide whether to open a page, says it too.
        assert fm["summary"] == (
            f"refused: withheld by label rule: the label of a {suffix} file cannot be read; "
            "export it as a PDF to have it converted"
        )
    assert len(reads(engine.helper)) == 1, "the helper is not run under a label rule"
    assert governance.pending_purges(labelled.state_paths.root) == [], "no label was read: nothing to purge"
    with Manifest(labelled.state_paths.db) as m:
        assert m.get_meta(cycle_mod._RESCREEN_META) == ""


def test_a_withheld_image_is_counted_apart_from_a_type_with_no_converter(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 8 J29: the sync line's one "refused without a read (no converter for the type, ...)" count
    took in an image a label rule withheld, whose page says "withheld by label rule". A refusal with no byte
    read is counted in ``withheld_unread`` when its page says so (``Publisher.withheld``, the page's own
    test), else in ``refused_unread``: here the image and the .zip. Without an engine the image's page says
    "no converter for .png", and so does the count (the next test)."""
    _use_ocr(monkeypatch, tmp_path)
    picture(local_source_dir / "Contoso floor.png", "Loading dock")
    (local_source_dir / "Contoso archive.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    [rep] = run(labelled).sources
    assert _image_page(labelled, "Contoso floor.png")[0]["reason"] == (
        "withheld by label rule: the label of a .png file cannot be read"
    )
    assert (rep.withheld_unread, rep.refused_unread, rep.counts.get(Verdict.REFUSED)) == (1, 1, 2), rep


def test_the_sync_line_does_not_say_a_local_image_needs_the_file_for_its_label(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 9 K33: the W clause said "(its label cannot be read without the file)" for a .png on this
    Mac, whose stub says the label of a .png cannot be read: having the file does not help. It names the
    cause an image and a .msg not on this Mac share (B13 round 10 L50: a binary .msg on this Mac is read)."""
    _use_ocr(monkeypatch, tmp_path)
    picture(local_source_dir / "Contoso floor.png", "Loading dock")
    report = run(config_with(tmp_path, local_source_dir, LABEL_RULE))
    assert report.sources[0].withheld_unread == 1
    capsys.readouterr()
    cli._print_report(report)
    line = capsys.readouterr().out.splitlines()[-1]
    assert "; 1 withheld unread by the label rule (" in line, line
    assert "without the file" not in line and "an image" in line, line


def test_the_sync_line_counts_every_stub_the_label_rule_withheld(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 10 L33, L50: under a label rule a binary .msg on this Mac is read, then refused, so its stub
    says "withheld by label rule" while the line counted it only in R, and the W parenthesis named "a binary
    .msg", which W never holds. The split now names the K of R the label rule withheld, and K + W are the
    pages that say so."""
    _use_ocr(monkeypatch, tmp_path)
    picture(local_source_dir / "Contoso floor.png", "Loading dock")
    (local_source_dir / KICKOFF_MSG).parent.mkdir(parents=True, exist_ok=True)
    (local_source_dir / KICKOFF_MSG).write_bytes(msg_bytes(subject="Contoso kickoff", plain="Agenda.\n"))
    config = config_with(tmp_path, local_source_dir, LABEL_RULE)
    report = run(config)
    [rep] = report.sources
    assert (rep.withheld_unread, rep.withheld_read, rep.refused) == (1, 1, 1), rep
    reasons = [_mirror_page(config, rel)[0]["reason"] for rel in ("Contoso floor.png", KICKOFF_MSG)]
    assert all(r.startswith("withheld by label rule") for r in reasons), reasons
    assert rep.withheld_unread + rep.withheld_read == len(reasons), reasons
    capsys.readouterr()
    cli._print_report(report)
    line = capsys.readouterr().out.splitlines()[-1]
    assert "1 refused, 1 of them withheld: its label cannot be read" in line, line
    assert "; 1 withheld unread by the label rule (" in line and "a binary .msg" not in line, line


def test_the_sync_line_counts_the_files_refused_for_a_label_it_cannot_read_apart_from_k(
    tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 30 C326: under a label rule a mail whose label header does not parse is refused (round 29
    C144), but the split's "K of them withheld: their labels cannot be read" counted only the stubs that say
    withheld, so those refusals read as excluded labels. They get their own clause after K, whose count and
    words stay as they were (J29: K is the stubs that say "withheld by label rule")."""
    for name in ("Contoso plan.eml", "Contoso notes.eml"):
        (local_source_dir / "projects" / name).write_bytes(
            b"Subject: Contoso plan\r\nmsip_labels: MSIP_Label_notaguid_Enabled=True;\r\n"
            b"Content-Type: text/plain\r\n\r\nAgenda.\r\n"
        )
    (local_source_dir / KICKOFF_MSG).parent.mkdir(parents=True, exist_ok=True)
    (local_source_dir / KICKOFF_MSG).write_bytes(msg_bytes(subject="Contoso kickoff", plain="Agenda.\n"))
    report = run(config_with(tmp_path, local_source_dir, LABEL_RULE))
    [rep] = report.sources
    assert (rep.refused, rep.withheld_read, rep.label_unreadable) == (3, 1, 2), rep
    capsys.readouterr()
    cli._print_report(report)
    line = capsys.readouterr().out.splitlines()[-1]
    want = (
        "3 refused, 1 of them withheld: its label cannot be read, 2 of them because a label rule could not "
        "parse or open their label data"
    )
    assert want in line, line
    split = setup_report._SPLIT_RE.search(line)
    assert split is not None and (split.group(3), split.group(4)) == ("3", "1"), line


def test_under_a_name_rule_the_label_clauses_name_their_causes_and_say_refused_once_c525(
    tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 31 C525/C522: under a label rule the split read "2 of them withheld: their labels cannot be
    read, 2 of them refused: their labels could not be read", two clauses apart only in tense, and a second
    "refused" inside a group already all refused. K keeps its words (``_SPLIT_RE`` and install.sh read them);
    L names its own cause, so "refused" is said once, in R."""
    for name in ("Contoso plan.eml", "Contoso notes.eml"):
        (local_source_dir / "projects" / name).write_bytes(
            b"Subject: Contoso plan\r\nmsip_labels: MSIP_Label_notaguid_Enabled=True;\r\n"
            b"Content-Type: text/plain\r\n\r\nAgenda.\r\n"
        )
    (local_source_dir / KICKOFF_MSG).parent.mkdir(parents=True, exist_ok=True)
    (local_source_dir / KICKOFF_MSG).write_bytes(msg_bytes(subject="Contoso kickoff", plain="Agenda.\n"))
    rule = '\n[policy]\nexclude_label_names = ["Contoso Confidential"]\n'
    report = run(config_with(tmp_path, local_source_dir, rule))
    [rep] = report.sources
    assert (rep.refused, rep.withheld_read, rep.label_unreadable) == (3, 1, 2), rep
    capsys.readouterr()
    cli._print_report(report)
    line = capsys.readouterr().out.splitlines()[-1]
    assert "3 refused, 1 of them withheld: its label cannot be read, " in line, line
    assert ", 2 of them because a label rule could not parse or open their label data" in line, line
    assert line.count("refused") == 1 and ", 3 refused" in line, line
    split = setup_report._SPLIT_RE.search(line)
    assert split is not None and (split.group(3), split.group(4)) == ("3", "1"), line


def test_a_label_rules_refusal_by_name_and_one_it_cannot_read_share_the_rule_c609(
    tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 32 C609: with one mail refused for its excluded label and one whose msip_labels header does
    not parse, ruling 59's ", 1 of them under a label rule because its label data did not parse" set the
    second apart by "under a label rule", though the first was refused under it too. The clause names what
    the rule could not do; R and K read as before."""
    guid = "00000000-0000-4000-8000-00000000c0de"
    (local_source_dir / "projects" / "Contoso excluded.eml").write_bytes(
        f"Subject: Contoso excluded\r\nmsip_labels: MSIP_Label_{guid}_Enabled=true; "
        f"MSIP_Label_{guid}_Name=Contoso Secret;\r\nContent-Type: text/plain\r\n\r\nAgenda.\r\n".encode()
    )
    (local_source_dir / "projects" / "Contoso plan.eml").write_bytes(
        b"Subject: Contoso plan\r\nmsip_labels: MSIP_Label_notaguid_Enabled=True;\r\n"
        b"Content-Type: text/plain\r\n\r\nAgenda.\r\n"
    )
    report = run(config_with(tmp_path, local_source_dir, LABEL_RULE))
    [rep] = report.sources
    assert (rep.refused, rep.withheld_read, rep.label_unreadable) == (2, 0, 1), rep
    capsys.readouterr()
    cli._print_report(report)
    line = capsys.readouterr().out.splitlines()[-1]
    assert "2 refused, 1 of them because a label rule could not parse or open its label data" in line, line
    assert "under a label rule" not in line and line.count("refused") == 1, line
    split = setup_report._SPLIT_RE.search(line)
    assert split is not None and (split.group(3), split.group(4)) == ("2", None), line


def test_the_two_label_clauses_differ_in_more_than_a_verbs_form_c728(
    tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 33 C728 (ruling 90): C609's `could not read their label data` beside K's `cannot be read`
    left two clauses apart only in a verb's form, the defect C525 removed, though the causes differ: K's a
    binary .msg, whose label is never read, L's a header that does not parse. One name-excluded mail, one
    header that does not parse and one binary .msg under a rule: both clauses print, `refused` once, R and K
    still read."""
    guid = "00000000-0000-4000-8000-00000000c0de"
    (local_source_dir / "projects" / "Contoso excluded.eml").write_bytes(
        f"Subject: Contoso excluded\r\nmsip_labels: MSIP_Label_{guid}_Enabled=true; "
        f"MSIP_Label_{guid}_Name=Contoso Secret;\r\nContent-Type: text/plain\r\n\r\nAgenda.\r\n".encode()
    )
    (local_source_dir / "projects" / "Contoso plan.eml").write_bytes(
        b"Subject: Contoso plan\r\nmsip_labels: MSIP_Label_notaguid_Enabled=True;\r\n"
        b"Content-Type: text/plain\r\n\r\nAgenda.\r\n"
    )
    (local_source_dir / KICKOFF_MSG).parent.mkdir(parents=True, exist_ok=True)
    (local_source_dir / KICKOFF_MSG).write_bytes(msg_bytes(subject="Contoso kickoff", plain="Agenda.\n"))
    report = run(config_with(tmp_path, local_source_dir, LABEL_RULE))
    [rep] = report.sources
    assert (rep.refused, rep.withheld_read, rep.label_unreadable) == (3, 1, 1), rep
    capsys.readouterr()
    cli._print_report(report)
    line = capsys.readouterr().out.splitlines()[-1]
    assert "withheld: its label cannot be read" in line, line
    assert "because a label rule could not parse or open its label data" in line, line
    assert "could not read" not in line and line.count("refused") == 1, line
    split = setup_report._SPLIT_RE.search(line)
    assert split is not None and (split.group(3), split.group(4)) == ("3", "1"), line


def test_without_an_engine_an_image_under_a_label_rule_is_counted_with_no_converter(
    tmp_path: Path, local_source_dir: Path
) -> None:
    """B13 round 8 J29: on a Mac with no OCR engine nothing converts an image, and its page says "no
    converter for .png" with or without a label rule, so the line counts it there, never as withheld."""
    picture(local_source_dir / "Contoso floor.png", "Loading dock")
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    [rep] = run(labelled).sources
    assert _image_page(labelled, "Contoso floor.png")[0]["reason"] == "no converter for .png"
    assert (rep.withheld_unread, rep.refused_unread) == (0, 1), rep


KICKOFF_MSG = "projects/Contoso kickoff.msg"


def test_a_msg_is_read_and_under_a_label_rule_its_page_becomes_a_stub(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A binary ``.msg`` can carry a sensitivity label nothing here reads, so a label rule fails closed: it
    gets the no-converter stub. The [policy] re-screen covers ``.msg``, so the page published before the rule
    does not stay.  A ``.msg`` that arrives under the rule is fetched, since one that holds MIME text is read
    (msg-mime, B13 round 4 Q78), and a binary one is not converted."""
    recap = msg_bytes(subject="Contoso kickoff recap", plain="Renewal is in March.\n")
    (local_source_dir / KICKOFF_MSG).write_bytes(recap)
    open_config = config_with(tmp_path, local_source_dir)
    assert run(open_config).exit_code == 0
    fm, body = _mirror_page(open_config, KICKOFF_MSG)
    assert fm["status"] == "current" and fm["converter"].startswith("msg-olefile@1.0.4+olefile-")
    assert fm["source_title"] == "Contoso kickoff recap" and "Renewal is in March." in body
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    late = "projects/Contoso renewal.msg"
    (local_source_dir / late).write_bytes(msg_bytes(plain="The price is agreed.\n"))
    fetched = _fetches(monkeypatch)
    assert run(labelled).exit_code == 0 and late in fetched, "fetched: one that holds MIME text is read"
    for rel in (KICKOFF_MSG, late):
        fm, body = _mirror_page(labelled, rel)
        assert (fm["status"], fm["reason"]) == ("refused", WITHHELD_MSG)
        assert "Renewal is in March." not in body and "The price is agreed." not in body
        # The page says why: the rule, not a missing converter; the stored reason is unchanged (R33). It is
        # a binary .msg whose label cannot be read, or one not on this Mac: msg-mime reads a MIME one's
        # (B13 round 5 F33, F73).
        assert (
            "a [policy] label rule is set and the label of a binary (Outlook-format) .msg file, or of a .msg "
            "not on this Mac, cannot be read" in body
        )
        assert "Save the message as .eml to have it converted" in body and "it is unreadable" not in body
        assert fm["summary"] == (
            "refused: withheld by label rule: the label of a binary (Outlook-format) .msg file, or of a .msg "
            "not on this Mac, cannot be read; save it as .eml to have it converted"
        ), "B13 round 4 Q27: not 'no converter for .msg', which hid the route from an agent reading summary:"
        assert fm["converter"] == "none@0", "B13 round 5 F36: nothing converted it"
    assert governance.pending_purges(labelled.state_paths.root) == [], "no label was read: nothing to purge"
    with Manifest(labelled.state_paths.db) as m:
        assert m.get_meta(cycle_mod._RESCREEN_META) == ""
    # Lifting the rule reads it again (B13 round 2 R33: re-reads key on the unchanged reason).
    assert run(config_with(tmp_path, local_source_dir)).exit_code == 0
    fm, body = _mirror_page(open_config, KICKOFF_MSG)
    assert fm["status"] == "current" and "Renewal is in March." in body


def test_binary_msg_stubs_under_a_label_rule_settle_and_never_stop_another_files_reread(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 4 Q78: under a label rule msg-mime now claims .msg, so every ``no converter for .msg`` stub
    made with no converter is read again once.  A binary one gets the same refusal from msg-mime, which
    settles it: it is not counted as a failed read (three in a row would stop every other re-read of the
    cycle) and is not read again.  A .vtt stub listed after them is still read into its page."""
    stubs = [f"projects/zz/Contoso note {n}.msg" for n in (1, 2, 3)]
    (local_source_dir / "projects" / "zz").mkdir()
    for rel in stubs:
        (local_source_dir / rel).write_bytes(msg_bytes(plain="Not for the page.\n"))
    standup = "projects/zz/Contoso standup.vtt"
    (local_source_dir / standup).write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n<v Ann Contoso>The rollout starts Monday.\n",
        encoding="utf-8",
    )
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    with monkeypatch.context() as old:  # stubs made before msg-mime and the .vtt converter existed
        old.setattr(msg_mod.MsgMimeConverter, "extensions", ())
        old.setattr(vtt_mod.VttConverter, "extensions", ())
        assert run(labelled).exit_code == 0
    with Manifest(labelled.state_paths.db) as m:
        ids = {r.rel_path: r.stable_id for r in m.iter_items(SID)}
    assert max(ids[rel] for rel in stubs) < ids[standup], "the .vtt is read after the three .msg stubs"
    fetched = _fetches(monkeypatch)
    assert run(labelled).exit_code == 0
    assert {*stubs, standup} <= set(fetched)
    fm, body = _mirror_page(labelled, standup)
    assert fm["status"] == "current" and "The rollout starts Monday." in body
    for rel in stubs:
        fm, body = _mirror_page(labelled, rel)
        assert (fm["status"], fm["reason"]) == ("refused", WITHHELD_MSG)
        assert "Save the message as .eml to have it converted" in body and "Not for the page." not in body
        # B13 round 5 F36: msg-mime's refusal settles the rows, and the page names no converter.
        assert fm["converter"] == "none@0" and "options_hash" not in fm
    fetched.clear()
    assert run(labelled).exit_code == 0 and fetched == [], "a settled stub is not read again"


@pytest.mark.parametrize("made_by", ["none", "msg-mime"])
def test_a_binary_msg_stub_from_an_older_rendering_is_rendered_again_once_under_a_label_rule(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, made_by: str
) -> None:
    """B13 round 5 F63, F74: the one-time stub re-render (Q75) skipped every ``no converter for .msg`` stub
    once msg-mime claims .msg under a label rule (``_no_converter`` is None then), and the re-read that
    follows only moves its key, so a stub from an older rendering kept it for good, unlike a fresh install's.
    It is rebuilt from its stored reason and output row now: one rewrite, banner first, the withheld summary,
    whether the stub was made before msg-mime (its row says "none", and the re-read still settles it) or by
    msg-mime itself (no byte is read); then nothing."""
    rel = "projects/Contoso note.msg"
    (local_source_dir / rel).write_bytes(msg_bytes(plain="Not for the page.\n"))
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    with monkeypatch.context() as old:  # the rendering before the withheld wording (R33, Q27)
        old.setattr(publish_mod, "label_withheld_suffixes", frozenset)
        if made_by == "none":
            old.setattr(msg_mod.MsgMimeConverter, "extensions", ())
        assert run(labelled).exit_code == 0
    fm, body = _mirror_page(labelled, rel)
    assert fm["reason"] == "no converter for .msg" and "withheld" not in fm["summary"]
    with Manifest(labelled.state_paths.db) as m:
        m.set_meta(cycle_mod._STUB_RENDER_META, "2")  # an install that re-rendered for rendering 2
    fetched = _fetches(monkeypatch)
    report = run(labelled)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert [(c.op, c.path) for c in report.changes] == [
        (ChangeOp.MODIFIED, str(slug.mirror_rel_path(SID, rel)))
    ]
    assert fetched == ([rel] if made_by == "none" else []), (
        "only Q78's re-read of a stub from before msg-mime"
    )
    fm, body = _mirror_page(labelled, rel)
    assert body.startswith(UNTRUSTED_BANNER) and "Not for the page." not in body
    assert fm["summary"].startswith("refused: withheld by label rule: the label of a binary (Outlook-format)")
    assert (fm["status"], fm["reason"], fm["converter"]) == ("refused", WITHHELD_MSG, "none@0")
    with Manifest(labelled.state_paths.db) as m:
        assert m.get_meta(cycle_mod._STUB_RENDER_META) == str(publish_mod.STUB_RENDER)
        row = next(r for r in m.iter_items(SID) if r.rel_path == rel)
        [out] = m.outputs_for(SID, row.stable_id)
    assert (row.state, out.converter_id) == (RowState.REFUSED, "msg-mime"), "settled: not read again"
    fetched.clear()
    assert run(labelled).commit_sha is None and fetched == []
    with Manifest(labelled.state_paths.db) as m:  # a later rendering finds the page as this one left it
        m.set_meta(cycle_mod._STUB_RENDER_META, "2")
    assert run(labelled).commit_sha is None and fetched == []


def _quarantine_reason(config: Config, rel: str) -> str:
    """The reason ``_sync/QUARANTINE.tsv`` gives for ``rel``."""
    text = (config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")
    [reason] = [line.split("\t")[2] for line in text.splitlines() if line.split("\t")[1:2] == [rel]]
    return reason


@pytest.mark.parametrize(
    ("rel", "rule", "expected"),
    [
        (KICKOFF_MSG, LABEL_RULE, WITHHELD_MSG),
        (KICKOFF_MSG, "", "no converter for .msg"),
        (SITE_PLAN, LABEL_RULE, "no converter for .png"),
    ],
    ids=["a binary msg under a rule", "a msg nothing reads", "an image on a Mac without OCR"],
)
def test_a_withheld_stub_says_so_in_its_reason_and_in_quarantine_tsv(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel: str,
    rule: str,
    expected: str,
) -> None:
    """B13 round 6 G29: a .msg or an image withheld by a label rule said "no converter for .msg" in its
    page's ``reason:`` and in ``_sync/QUARANTINE.tsv``, which the page points to, though its summary and body
    said the rule withheld it. Both say so now; the stored reason is unchanged. A file nothing converts, and
    an image where no OCR could read it, still say "no converter"."""
    if rel.endswith(".msg"):
        (local_source_dir / rel).write_bytes(msg_bytes(plain="Not for the page.\n"))
    else:
        picture(local_source_dir / rel, "Loading dock")
    if not rule:  # no converter claims .msg: the stub is a missing converter's, not the rule's
        monkeypatch.setattr(msg_mod.MsgConverter, "extensions", ())
        monkeypatch.setattr(msg_mod.MsgMimeConverter, "extensions", ())
    config = config_with(tmp_path, local_source_dir, rule)
    assert run(config).exit_code == 0
    fm, _body = _mirror_page(config, rel)
    assert (fm["status"], fm["reason"], _quarantine_reason(config, rel)) == ("refused", expected, expected)
    row = _file_rows(config)[rel]
    assert (row.state, row.state_reason) == (RowState.REFUSED, f"no converter for {Path(rel).suffix}")
    assert run(config).commit_sha is None, "settled: nothing is written again"


@pytest.mark.parametrize(
    ("engines", "expected"),
    [
        ([True, True, False, False, True], publish_mod._withheld_reason(".png")),
        ([False, True, True], "no converter for .png"),
    ],
    ids=["the engine drops out and comes back", "the engine arrives after the stub"],
)
def test_quarantine_tsv_keeps_the_wording_of_the_published_stub_whatever_this_runs_ocr(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    engines: list[bool],
    expected: str,
) -> None:
    """B13 round 7 H52: whether an image's stub says ``withheld by label rule`` is decided by the run that
    planned it (an OCR engine ready or not), but ``_sync/QUARANTINE.tsv``, rewritten every run, took each
    run's OCR state. A run whose engine missed its ``--version`` made a TSV-only commit that contradicted the
    page, and the reverse order left the two disagreeing for good. The TSV copies the page's reason now."""
    engine = fake_engine(tmp_path / "ocr-bin")
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    config = config_with(tmp_path, local_source_dir, LABEL_RULE)
    for n, ready in enumerate(engines):
        monkeypatch.setattr(
            cycle_mod.ocr, "engine_state", lambda _c, _d, e=engine if ready else None: _ocr_state(e)
        )
        report = run(config)
        assert report.exit_code == 0
        assert (report.commit_sha is not None) == (n == 0), f"run {n + 1}: only the first run commits"
        fm, _body = _image_page(config, SITE_PLAN)
        assert (fm["status"], fm["reason"], _quarantine_reason(config, SITE_PLAN)) == (
            "refused",
            expected,
            expected,
        ), f"run {n + 1}"


@pytest.mark.parametrize(
    ("engines", "expected", "rel"),
    [
        ([True, True, False, True], publish_mod._withheld_reason(".png"), SITE_PLAN),
        ([False, False, True, False], "no converter for .png", SITE_PLAN),
        (
            [False, False, False],
            "no converter for .png",
            "projects/its content is withheld (content policy).png",
        ),
    ],
    ids=[
        "withheld, re-rendered with no engine",
        "no converter, re-rendered with an engine",
        "no converter, named with the withheld words",
    ],
)
def test_the_stub_re_render_keeps_the_wording_the_page_has_whatever_this_runs_ocr(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    engines: list[bool],
    expected: str,
    rel: str,
) -> None:
    """B13 round 8 J47, J53: the one-time stub re-render (a STUB_RENDER bump) planned an image stub with this
    run's OCR state, so a run whose engine missed its ``--version`` turned a withheld stub into "no converter"
    (page and TSV), and the meta, written after it, kept it so for good. The page's own wording decides now
    (H52: the run that planned the stub), in both directions, and the re-render moves nothing; the file's
    name, in the page's heading, is not the page's wording."""
    engine = fake_engine(tmp_path / "ocr-bin")
    picture(local_source_dir / rel, "Loading dock")
    config = config_with(tmp_path, local_source_dir, LABEL_RULE)
    for n, ready in enumerate(engines):
        if n == 2:
            with Manifest(config.state_paths.db) as m:
                m.set_meta(cycle_mod._STUB_RENDER_META, "4")  # an install before this rendering version
        monkeypatch.setattr(
            cycle_mod.ocr, "engine_state", lambda _c, _d, e=engine if ready else None: _ocr_state(e)
        )
        report = run(config)
        assert report.exit_code == 0 and (report.commit_sha is not None) == (n == 0), f"run {n + 1}"
        fm, _body = _image_page(config, rel)
        assert (fm["reason"], _quarantine_reason(config, rel)) == (expected, expected), f"run {n + 1}"
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._STUB_RENDER_META) == str(publish_mod.STUB_RENDER)


@pytest.mark.parametrize("ready", [True, False], ids=["with an engine", "with no engine"])
def test_the_stub_re_render_keeps_a_withheld_image_page_from_before_its_reason_said_so(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    """B13 round 8 J47: before G29 a withheld image's page kept ``reason: no converter for .png`` under a
    withheld summary and body. Its re-render reads the body, so it comes out withheld, whatever this run's
    OCR, rather than as a plain "no converter" stub."""
    engine = fake_engine(tmp_path / "ocr-bin")
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    config = config_with(tmp_path, local_source_dir, LABEL_RULE)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: _ocr_state(engine))
    with monkeypatch.context() as old:  # the rendering before G29: the page's reason: was the stored one
        old.setattr(publish_mod, "_withheld_reason", lambda suffix: f"no converter for {suffix}")
        assert run(config).exit_code == 0
    fm, body = _image_page(config, SITE_PLAN)
    assert fm["reason"] == "no converter for .png" and "its content is withheld (content policy)" in body
    with Manifest(config.state_paths.db) as m:
        m.set_meta(cycle_mod._STUB_RENDER_META, "3")
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: _ocr_state(engine if ready else None))
    report = run(config)
    assert report.exit_code == 0 and report.commit_sha is not None
    fm, body = _image_page(config, SITE_PLAN)
    withheld = publish_mod._withheld_reason(".png")
    assert (fm["reason"], _quarantine_reason(config, SITE_PLAN)) == (withheld, withheld)
    assert fm["summary"].startswith("refused: withheld by label rule") and body.startswith(UNTRUSTED_BANNER)
    assert run(config).commit_sha is None


@pytest.mark.parametrize(
    ("first", "expected"),
    [(True, publish_mod._withheld_reason(".png")), (False, "no converter for .png")],
    ids=["planned withheld", "planned with no engine"],
)
def test_an_online_only_image_a_label_rule_refuses_keeps_its_stub_whatever_this_runs_ocr(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, first: bool, expected: str
) -> None:
    """B13 round 9 K50: an online-only image a label rule refuses is pending work every pass, and the check
    that its stub already stands planned it with this run's OCR state, so a run whose engine missed turned
    "withheld by label rule" into "no converter for .png" (page and QUARANTINE.tsv, a commit) and the next
    run with an engine turned it back (another commit). On a run that cannot read images the page's own
    wording decides, as for the re-render (J47); a run with an engine still upgrades a "no converter" page
    once, and a later run with none does not revert it."""
    engine = fake_engine(tmp_path / "ocr-bin")
    photo = picture(local_source_dir / SITE_PLAN, "Loading dock")
    config = config_with(tmp_path, local_source_dir, LABEL_RULE)

    def use(ready: bool) -> None:
        monkeypatch.setattr(
            cycle_mod.ocr, "engine_state", lambda _c, _d: _ocr_state(engine if ready else None)
        )

    use(first)
    assert run(config).commit_sha is not None
    online, real = {photo.stat().st_ino}, materialise.is_dataless

    def is_dataless(st: Any) -> bool:
        return st.st_ino in online or real(st)

    monkeypatch.setattr(materialise, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "is_dataless", is_dataless)
    photo.chmod(0o600)  # an eviction changes the file's flags, so its change time
    withheld = publish_mod._withheld_reason(".png")
    runs = [(first, expected), (first, expected), (False, expected), (True, withheld), (False, withheld)]
    for n, (ready, reason) in enumerate(runs, start=2):
        use(ready)
        report = run(config)
        [rep] = report.sources
        moved = n == 5 and not first  # the one upgrade, by the first run with an engine
        assert report.exit_code == 0 and (report.commit_sha is not None) == moved, f"run {n}"
        fm, _body = _image_page(config, SITE_PLAN)
        assert (fm["reason"], _quarantine_reason(config, SITE_PLAN)) == (reason, reason), f"run {n}"
        assert rep.refused_unread == 0, f"run {n}"  # a stub that stands is not published again


def test_the_stub_render_meta_keeps_its_own_docstring() -> None:
    """B13 round 9 K52: J47's two constants landed between ``_STUB_RENDER_META`` and its attribute docstring,
    so the docstring, which says what the meta key holds, documented ``_WITHHELD_WORDS`` instead."""
    tree = ast.parse(Path(cycle_mod.__file__).read_text(encoding="utf-8"))
    after = {
        node.targets[0].id: nxt
        for node, nxt in itertools.pairwise(tree.body)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    }
    doc = after["_STUB_RENDER_META"]
    assert isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant)
    assert str(doc.value.value).startswith("The ``publish.STUB_RENDER`` the stub pages were last re-rendered")


def test_every_module_docstring_in_cycle_follows_its_own_constant() -> None:
    """B13 round 27 P48: round 26's ``NEW_START_UNSAID_META`` landed between ``_SECRET_RESCAN_META`` and its
    attribute docstring, which then followed the new constant's docstring and documented nothing. Each
    module-level string after the module's docstring follows an assignment, so the K52 defect cannot come
    back at another constant."""
    tree = ast.parse(Path(cycle_mod.__file__).read_text(encoding="utf-8"))
    stray = [
        node.lineno
        for prev, node in itertools.pairwise(tree.body)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        and not isinstance(prev, ast.Assign | ast.AnnAssign)
    ]
    assert stray == [], stray
    after = {
        node.targets[0].id: nxt
        for node, nxt in itertools.pairwise(tree.body)
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    }
    for name, head in (
        ("_SECRET_RESCAN_META", 'Manifest meta: "1" from the run that found the secret-scan rules moved'),
        ("NEW_START_UNSAID_META", "Manifest meta key: the person's new start"),
    ):
        doc = after[name]
        assert isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant), name
        assert str(doc.value.value).startswith(head), (name, doc.value.value)


def test_quarantine_tsv_reads_a_withheld_stubs_reason_without_a_yaml_parse(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 8 J55: H52 had every run YAML-parse the page of each stub a label rule may withhold, about
    1.2 s per 2000 image stubs on every poll. The page's ``reason:`` line is decoded as the emitter wrote it
    now, which gives what the YAML parse gives for any wording.  Round 11 M62: the reader is
    ``_withheld_on_page``, the one ``Publisher._stub_says`` uses; ``_reason_line`` had no caller left.
    Round 12 N60: it returns the verdict alone, so the decode is read through ``_frontmatter_lines``."""
    engine = fake_engine(tmp_path / "ocr-bin")
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    config = config_with(tmp_path, local_source_dir, LABEL_RULE)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: _ocr_state(engine))
    assert run(config).exit_code == 0
    real, parsed = publish_mod.parse_frontmatter, []

    def counted(text: str) -> tuple[dict[str, Any], str]:
        parsed.append("withheld by label rule" in text)
        return real(text)

    monkeypatch.setattr(publish_mod, "parse_frontmatter", counted)
    assert run(config).commit_sha is None
    withheld = publish_mod._withheld_reason(".png")
    assert _quarantine_reason(config, SITE_PLAN) == withheld and not any(parsed)
    page = (config.docs_repo / slug.mirror_rel_path(SID, SITE_PLAN)).read_text(encoding="utf-8")
    for reason in (withheld, "no converter for .png", 'a "quoted" naïve — reason: x', "true", "12"):
        text = render_frontmatter({"status": "refused", "reason": reason}) + "body\n"
        assert publish_mod._withheld_on_page(text) is not None
        read = publish_mod._frontmatter_lines(text, ("reason",))
        assert read is not None and read[0]["reason"] == real(text)[0]["reason"] == reason
    assert publish_mod._withheld_on_page(page) is True and real(page)[0]["reason"] == withheld
    assert publish_mod._withheld_on_page("---\nstatus: refused\n---\nbody\n") is None


def test_a_run_with_no_engine_reads_an_online_only_images_stub_without_a_yaml_parse(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 10 L47: K50 has a run that cannot read images read each online-only image stub a label rule
    may withhold, every pass, and it YAML-parsed the page to do so: about 1 s per 2000 stubs a poll, the cost
    J55 had taken out of QUARANTINE.tsv. The page's own lines are decoded now, as J55 does."""
    photo = picture(local_source_dir / SITE_PLAN, "Loading dock")
    config = config_with(tmp_path, local_source_dir, LABEL_RULE)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: _ocr_state(None))
    assert run(config).commit_sha is not None
    online, dataless = {photo.stat().st_ino}, materialise.is_dataless

    def is_dataless(st: Any) -> bool:
        return st.st_ino in online or dataless(st)

    monkeypatch.setattr(materialise, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "is_dataless", is_dataless)
    photo.chmod(0o600)  # an eviction changes the file's flags, so its change time
    real, parsed, asked = cycle_mod.parse_mirror_page, [], []
    read = cycle_mod._Cycle._page_withheld

    def counted(text: str) -> Any:
        parsed.append("no converter for .png" in text)
        return real(text)

    def page_withheld(self: Any, row: Any) -> bool | None:
        asked.append(said := read(self, row))
        return said

    monkeypatch.setattr(cycle_mod, "parse_mirror_page", counted)
    monkeypatch.setattr(cycle_mod._Cycle, "_page_withheld", page_withheld)
    report = run(config)
    assert report.exit_code == 0 and report.commit_sha is None
    assert asked == [False] and not any(parsed), (asked, parsed)
    assert _quarantine_reason(config, SITE_PLAN) == "no converter for .png"


def _stub_page(reason: str, summary: str | None, body: str) -> str:
    fields = {"status": "refused", "reason": reason, "summary": summary}
    return render_frontmatter(fields) + f"{UNTRUSTED_BANNER}\n\n# {SITE_PLAN}\n\n{body}\n"


@pytest.mark.parametrize(
    ("text", "withheld"),
    [
        (_stub_page(publish_mod._withheld_reason(".png"), "refused: withheld by label rule", "x"), True),
        (_stub_page("no converter for .png", None, f"This file {content_policy._WITHHELD_BODY}."), True),
        (_stub_page("no converter for .png", "no converter for .png", "No converter reads it."), False),
        (
            _stub_page("no converter for .png", None, "No converter reads it.").replace(
                f"# {SITE_PLAN}", f"# {content_policy._WITHHELD_BODY}.png"
            ),
            False,
        ),
    ],
    ids=["withheld since G29", "withheld before G29", "no converter", "the marker in the file name"],
)
def test_a_stub_pages_lines_say_withheld_as_its_yaml_parse_does(text: str, withheld: bool) -> None:
    """B13 round 10 L47, L54: the line read gives what ``policy.page_says_withheld`` gives over the parsed
    page, the heading (which holds the file name) left out; a summary line JSON cannot read goes to the
    parse."""
    fm, body = parse_frontmatter(text)
    assert content_policy.page_says_withheld(fm["reason"], fm.get("summary"), body) is withheld
    assert publish_mod._withheld_on_page(text) is withheld
    if "\nsummary: " in text:
        assert publish_mod._withheld_on_page(text.replace("\nsummary: ", "\nsummary: x", 1)) is None


def test_quarantine_tsv_classes_a_page_from_before_its_reason_said_withheld_as_the_report_does(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 10 L54: the TSV read a stub's ``reason:`` alone, while the cycle and the setup report read
    ``policy.page_says_withheld`` (reason, summary or body). A page from before G29 says withheld only in its
    summary and body, so the TSV said "no converter for .png" where the report classed the file withheld,
    for good on a paused source, which the stub re-render never reaches."""
    engine = fake_engine(tmp_path / "ocr-bin")
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    config = config_with(tmp_path, local_source_dir, LABEL_RULE)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _c, _d: _ocr_state(engine))
    with monkeypatch.context() as old:  # the rendering before G29: the page's reason: was the stored one
        old.setattr(publish_mod, "_withheld_reason", lambda suffix: f"no converter for {suffix}")
        assert run(config).exit_code == 0
    fm, body = _image_page(config, SITE_PLAN)
    assert fm["reason"] == "no converter for .png" and content_policy._WITHHELD_BODY in body
    paused = parse_config(
        config.config_path.read_text(encoding="utf-8").replace(
            'kind = "local"', 'kind = "local"\nstate = "paused"'
        ),
        config_path=config.config_path,
    )
    assert run(paused).exit_code == 0
    assert _image_page(config, SITE_PLAN)[0]["reason"] == "no converter for .png"  # the page is as it was
    assert _quarantine_reason(config, SITE_PLAN) == publish_mod._withheld_reason(".png")
    mirror = setup_report._Mirror(config.state_paths.db, 3600.0, labels_active=True)
    mirror.read_image_pages(config.docs_repo)
    assert list(mirror.image_pages.values()) == [True] and mirror.pages_unread == 0


def _msg_page_then_a_rule(tmp_path: Path, local_source_dir: Path) -> tuple[Config, str]:
    """A .msg published as a page with no label rule, and the config that adds one."""
    (local_source_dir / KICKOFF_MSG).write_bytes(msg_bytes(plain="Renewal is in March.\n"))
    open_config = config_with(tmp_path, local_source_dir)
    assert run(open_config).exit_code == 0
    assert _mirror_page(open_config, KICKOFF_MSG)[0]["status"] == "current"
    return config_with(tmp_path, local_source_dir, LABEL_RULE), KICKOFF_MSG


def test_under_a_new_label_rule_a_msg_the_os_will_not_hydrate_is_withheld_at_once(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 5 F73: once msg-mime claims .msg under a label rule, a .msg was withheld only after its bytes
    were fetched and screened, so one the OS would not hydrate (an evicted file in a launchd run) kept the
    page from before the rule on every run.  It is withheld by its name on the first sync now, as before
    Q78."""
    labelled, rel = _msg_page_then_a_rule(tmp_path, local_source_dir)
    copy = al.materialise

    def refused(src: Path, dest: Path, budget: Any, **kwargs: Any) -> Any:
        if src.suffix == ".msg":
            raise DatalessRefusedError(str(src), errno.EDEADLK, "materialisation refused (EDEADLK)")
        return copy(src, dest, budget, **kwargs)

    monkeypatch.setattr(al, "materialise", refused)
    assert run(labelled).exit_code == 0
    fm, body = _mirror_page(labelled, rel)
    assert (fm["status"], fm["reason"]) == ("refused", WITHHELD_MSG)
    assert "Renewal is in March." not in body and "Save the message as .eml" in body
    assert run(labelled).commit_sha is None, "settled: the same stub is not published again"


def test_under_a_new_label_rule_an_online_only_msg_is_withheld_with_no_download(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 5 F73: an online-only .msg is withheld by its name under a label rule, with nothing
    downloaded, as an image is; the pre-rule page does not wait for a download."""
    labelled, rel = _msg_page_then_a_rule(tmp_path, local_source_dir)
    _online_only(monkeypatch, local_source_dir / rel)
    fetched = _fetches(monkeypatch)
    assert run(labelled).exit_code == 0 and rel not in fetched
    fm, body = _mirror_page(labelled, rel)
    assert (fm["status"], fm["reason"]) == ("refused", WITHHELD_MSG)
    assert "Renewal is in March." not in body
    # ``materialise PATH`` asks for the download: the file is fetched (a binary one stays withheld)
    assert run(labelled, materialise_paths=[local_source_dir / rel]).exit_code == 0 and rel in fetched
    assert _mirror_page(labelled, rel)[0]["status"] == "refused"


@pytest.mark.parametrize("where", ["a graph source", "online-only"])
def test_a_msg_withheld_by_its_name_is_read_once_the_label_rule_is_lifted(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """B13 round 6 G52: a .msg not on this Mac is withheld by its name under a label rule (B13 round 5 F73),
    with the stored reason ``no converter for .msg``. The [policy] re-screen marked only refusals that start
    "refused: ", and an unchanged Graph or online-only row is never pending work, so after the rule was
    lifted the stub stayed, through reconcile too. The re-screen decides it again now: fetched once, read
    into its page."""
    recap = eml_bytes(subject="Contoso renewal", plain="Renewal is in March.\n")
    if where == "online-only":
        (local_source_dir / KICKOFF_MSG).write_bytes(msg_bytes(plain="Renewal is in March.\n"))
        _online_only(monkeypatch, local_source_dir / KICKOFF_MSG)
        fetched = _fetches(monkeypatch)
        extra, rel, only, client = "", KICKOFF_MSG, None, None
    else:
        drive = FakeDrive({"M1": ("Contoso renewal.msg", recap)})
        client = GraphClient(
            FakeTokens(),
            user_agent="NONISV|test|agentsync/0",
            transport=httpx.MockTransport(drive.handler),
            sleep=lambda _s: None,
        )
        extra, rel, only = GRAPH_SOURCE, "projects/contoso-renewal.msg", ["drive"]

    def go(rule: str, **kw: Any) -> list[str]:
        """Run with or without the rule; the reads of the .msg it made."""
        before = len(fetched) if where == "online-only" else len(drive.log)
        assert (
            run(
                config_with(tmp_path, local_source_dir, extra + rule), client=client, only=only, **kw
            ).exit_code
            == 0
        )
        if where == "online-only":
            return [f for f in fetched[before:] if f == rel]
        return [e for e in drive.log[before:] if e.endswith("/items/M1/content")]

    def status() -> str:
        if where == "online-only":
            fm, body = _mirror_page(config_with(tmp_path, local_source_dir), rel)
        else:
            fm, body = page(config_with(tmp_path, local_source_dir).docs_repo, f"mirror/drive/{rel}.md")
        assert ("Renewal is in March." in body) == (fm["status"] == "current")
        return str(fm["status"])

    assert go(LABEL_RULE) == [] and status() == "refused", "withheld by its name: nothing downloaded"
    assert len(go("")) == 1 and status() == "current", "the rule is lifted: read once"
    assert go("") == [] and go("", mode=CycleMode.RECONCILE) == [] and status() == "current"
    if client is not None:
        client.close()


def test_a_policy_tweak_that_keeps_the_label_rule_reads_no_binary_msg_again(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 7 H47: G52 marked every refused ``no converter for .msg`` row on a [policy] change, a binary
    .msg read on this Mac under the rule included. A tweak that keeps the rule on (a second label id) read
    each one again, and the sync line called them newly converted and refused, out of the re-screened
    count. Only a row withheld with no byte read is decided again while a rule stays on."""
    from agentsync import cli  # noqa: PLC0415

    for n in range(3):
        (local_source_dir / "projects" / f"Contoso note {n}.msg").write_bytes(msg_bytes(plain=f"Body {n}.\n"))
    assert run(config_with(tmp_path, local_source_dir, LABEL_RULE)).exit_code == 0
    fetched = _fetches(monkeypatch)
    two = LABEL_RULE.replace('"]', '", "00000000-0000-4000-8000-00000000beef"]')
    report = run(config_with(tmp_path, local_source_dir, two))
    assert report.exit_code == 0
    assert [f for f in fetched if f.endswith(".msg")] == [], (
        "the rule stays on: no withheld .msg is read again"
    )
    rep = source_report(report)
    capsys.readouterr()
    cli._print_report(report)
    last = capsys.readouterr().out.splitlines()[-1]
    assert last == (
        f"converted {rep.converted}, deferred 0 online-only; re-screened {rep.converted} for a rule change "
        f"(also counted above, {rep.converted} of them unchanged)"
    ), last
    assert rep.refused == 0


@pytest.mark.parametrize("files", ["png and msg", "png"])
def test_the_sync_line_after_a_label_rule_is_lifted_names_every_conversion_it_counts(
    files: str,
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 20 X34 (probe run 13): once a label rule was removed, the sync line read "converted 9 ...;
    re-screened 7 for a rule change", 2 conversions in no clause. A no-converter stub was left out of the
    re-screen count as made with no byte read, but a binary .msg read and then withheld by the rule has pages
    from its bytes, so it is a re-screen; and an image withheld by its name, never read, is converted now
    because the rule change queued it (``mark_for_rescreen``'s withheld arm), so it is counted with the
    re-screens too, never as a re-read: the run record has no ``reread``."""
    from agentsync import cli  # noqa: PLC0415

    _use_ocr(monkeypatch, tmp_path)
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    if "msg" in files:
        (local_source_dir / KICKOFF_MSG).write_bytes(msg_bytes(plain="Renewal is in March.\n"))
    assert run(config_with(tmp_path, local_source_dir)).exit_code == 0
    assert run(config_with(tmp_path, local_source_dir, LABEL_RULE)).exit_code == 0
    assert _image_page(config_with(tmp_path, local_source_dir), SITE_PLAN)[0]["status"] == "refused"
    lifted = config_with(tmp_path, local_source_dir)
    report = run(lifted)
    assert report.exit_code == 0
    rep = source_report(report)
    capsys.readouterr()
    cli._print_report(report)
    last = capsys.readouterr().out.splitlines()[-1]
    assert last.startswith(
        f"converted {rep.converted}, deferred 0 online-only; re-screened {rep.converted} "
    ), last
    assert _image_page(lifted, SITE_PLAN)[0]["status"] == "current"
    assert "reread" not in _run_record(lifted) and report.read_again == 0


def test_a_withheld_stub_a_rule_change_queued_is_re_screened_in_the_sync_that_converts_it(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 21 Y73: X34 counted a stub a label rule withheld by its name in S only in the sync whose
    [policy] change queued it. One that sync left for later (the cycle's OCR time used up) was counted in N
    and in no clause by the sync that converted it. The queue is kept until the stub is converted, so that
    sync names it, never as a first read; and it leaves the record once converted."""
    from agentsync import cli  # noqa: PLC0415

    _use_ocr(monkeypatch, tmp_path)
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    assert run(labelled).exit_code == 0
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    assert run(labelled).exit_code == 0
    assert _image_page(labelled, SITE_PLAN)[0]["status"] == "refused", "withheld by its name, never read"
    lifted = config_with(tmp_path, local_source_dir)
    monkeypatch.setattr(cycle_mod, "_OCR_BUDGET_S", 0.0)  # this sync's OCR time is used up: the image waits
    queued = run(lifted)
    assert queued.exit_code == 0 and _image_page(lifted, SITE_PLAN)[0]["status"] == "refused"
    assert source_report(queued).deferred == 1, "left for the next sync's OCR"
    monkeypatch.setattr(cycle_mod, "_OCR_BUDGET_S", 180.0)
    report = run(lifted)
    assert report.exit_code == 0 and _image_page(lifted, SITE_PLAN)[0]["status"] == "current"
    rep = source_report(report)
    capsys.readouterr()
    cli._print_report(report)
    last = capsys.readouterr().out.splitlines()[-1]
    assert rep.converted == 1 and report.rescreened == 1, last
    # the documents converted without OCR in the sync before are read again: the image is none of them
    assert last.startswith("converted 1, deferred 0 online-only, read again ") and report.read_first == 0, (
        last
    )
    assert last.endswith("; re-screened 1 for a rule change (also counted above, 0 of them unchanged)"), last
    with Manifest(lifted.state_paths.db) as m:
        assert json.loads(m.get_meta(cycle_mod._RESCREEN_STUBS_META) or "{}") == {}, "converted: it left"


def test_an_image_stub_converted_after_a_rule_changes_sync_is_no_re_screen(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 20 X34, its review: ``policy_rescreen_pending`` stays set while any label-capable file is
    still pending, for many syncs, so the withheld-stub arm reads the sync whose [policy] change queued it,
    not that flag. An image stubbed while OCR was missing and edited once OCR is back is a first read of new
    bytes in any sync after it, never "re-screened for a rule change"."""
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    cfg = config_with(tmp_path, local_source_dir)
    assert run(cfg).exit_code == 0
    assert _image_page(cfg, SITE_PLAN)[0]["reason"] == "no converter for .png"
    _use_ocr(monkeypatch, tmp_path)
    picture(local_source_dir / SITE_PLAN, "North gate")
    with Manifest(cfg.state_paths.db) as m:
        m.set_meta(cycle_mod._RESCREEN_META, "a re-screen still under way")
    report = run(cfg)
    assert report.exit_code == 0 and _image_page(cfg, SITE_PLAN)[0]["status"] == "current"
    assert report.rescreened == 0, report


def test_a_binary_msg_read_under_the_rule_then_online_only_is_read_once_the_rule_is_lifted(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 7 H47: the narrowing above holds only while a label rule stays on. A binary .msg read on
    this Mac under the rule (its content hash set) that has since gone online-only is still decided again
    when the rule is lifted: fetched once, its page made from it."""
    (local_source_dir / KICKOFF_MSG).write_bytes(msg_bytes(plain="Renewal is in March.\n"))
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    assert run(labelled).exit_code == 0
    _online_only(monkeypatch, local_source_dir / KICKOFF_MSG)
    assert run(labelled).exit_code == 0
    assert _mirror_page(labelled, KICKOFF_MSG)[0]["status"] == "refused"
    fetched = _fetches(monkeypatch)
    open_cfg = config_with(tmp_path, local_source_dir)
    assert run(open_cfg).exit_code == 0
    fm, body = _mirror_page(open_cfg, KICKOFF_MSG)
    assert [f for f in fetched if f.endswith(".msg")] == [KICKOFF_MSG], "read once"
    assert fm["status"] == "current" and "Renewal is in March." in body


def test_a_msg_stub_from_before_its_converter_is_read_once_as_a_page(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``.msg`` refused before ``msg-olefile`` existed is read again, once, with no step of the person's."""
    (local_source_dir / KICKOFF_MSG).write_bytes(msg_bytes(plain="Renewal is in March.\n"))
    with monkeypatch.context() as old:
        old.setattr(msg_mod.MsgConverter, "extensions", ())
        assert run(sample_config).exit_code == 0
        assert _mirror_page(sample_config, KICKOFF_MSG)[0]["reason"] == "no converter for .msg"
    fetched = _fetches(monkeypatch)
    again = run(sample_config)
    assert again.commit_sha is not None and fetched == [KICKOFF_MSG]
    fm, body = _mirror_page(sample_config, KICKOFF_MSG)
    assert fm["converter"].startswith("msg-olefile@") and fm["status"] == "current"
    assert "| From | Jane Doe <jane.doe@example.com> |" in body and "Renewal is in March." in body
    assert run(sample_config).commit_sha is None and fetched == [KICKOFF_MSG], "no file is read a second time"


def test_a_mime_msg_settled_as_not_msg_by_emitter_1_0_0_is_read_once_as_a_page(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R87: emitter 1.0.0 settled a ``.msg`` that holds MIME text as ``not-msg``.  The file is unchanged, so
    only ``MsgConverter.outdated`` reads it again: once, into the page the ``.eml`` converter makes; a
    binary ``.msg`` beside it is read again once too and stays ``not-msg``."""
    plan, junk = "projects/Contoso plan.msg", "projects/Contoso junk.msg"
    (local_source_dir / plan).write_bytes(
        b"From: Ann Contoso <ann@contoso.example>\r\nSubject: Q3 plan\r\n\r\nHello Bob.\r\n"
    )
    (local_source_dir / junk).write_bytes(b"PK\x03\x04" + bytes(range(256)))
    with monkeypatch.context() as old:
        old.setattr(msg_mod, "_EMITTER_VERSION", "1.0.0")
        old.setattr(msg_mod, "_rfc822_head", lambda _head: False)
        assert run(sample_config).exit_code == 0
        for rel in (plan, junk):
            fm, _body = _mirror_page(sample_config, rel)
            assert fm["reason"] == msg_mod.NOT_MSG_REASON and fm["converter"].startswith("msg-olefile@1.0.0+")
    fetched = _fetches(monkeypatch)
    assert run(sample_config).commit_sha is not None and sorted(fetched) == sorted([plan, junk])
    fm, body = _mirror_page(sample_config, plan)
    assert fm["status"] == "current" and fm["converter"].startswith("msg-olefile@1.0.4+")
    assert "| From | Ann Contoso <ann@contoso.example> |" in body and "Hello Bob." in body
    assert _mirror_page(sample_config, junk)[0]["reason"] == msg_mod.NOT_MSG_REASON
    assert run(sample_config).commit_sha is None and len(fetched) == 2, "no file is read a second time"


def test_a_helper_that_fails_on_everything_costs_no_image_its_reading(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The helper answers ``--version`` and then fails every read: its folder was made writable by another
    tool, it was removed in mid-cycle, it crashes on Vision.  That is no image's failure.  After the first
    failed read the helper is handed a blank image, fails on it too, and is not run again in that cycle.
    Every image gets the ``no converter`` stub it has without an engine (never a failed conversion, which
    the next cycle would settle for good), the report says OCR stopped working, and no file's re-read is
    used up.  Once the helper works, each image is read."""
    failing = fake_engine(tmp_path / "failing", fail=True)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(failing))
    plans = [f"projects/Contoso Site Plan {n}.png" for n in range(3)]
    for n, rel in enumerate(plans):
        picture(local_source_dir / rel, f"Loading dock {n}")
    [rep] = run(sample_config).sources
    for rel in plans:
        fm, body = _image_page(sample_config, rel)
        assert (fm["status"], fm["reason"], fm["converter"]) == ("refused", "no converter for .png", "none@0")
        assert "the fake helper was told to fail" not in body + str(fm), (
            "what the helper said stays in the log"
        )
    assert (rep.errors, rep.alarms) == ((), (cycle_mod._OCR_DOWN,))
    assert len(calls(failing.helper)) == 2, "one image, then the blank image: no run for the other two"
    assert list(sample_config.state_paths.staging.iterdir()) == [], "the blank image is removed"
    assert _reread_record(sample_config) == (False, []) and loop.next_step(sample_config).rule != 3
    again = run(sample_config)
    assert again.commit_sha is None and again.sources[0].errors == ()
    assert again.sources[0].alarms == (cycle_mod._OCR_DOWN,) and len(calls(failing.helper)) == 4
    assert _reread_record(sample_config) == (False, []), "the failed read was not the file's to lose"
    assert all(_file_rows(sample_config)[rel].state is RowState.REFUSED for rel in plans)
    healthy = _use_ocr(monkeypatch, tmp_path)
    fixed = run(sample_config)
    assert fixed.commit_sha is not None and fixed.sources[0].alarms == () and len(reads(healthy.helper)) == 3
    for n, rel in enumerate(plans):
        fm, body = _image_page(sample_config, rel)
        assert fm["status"] == "current" and body.rstrip().endswith(f"Loading dock {n}")
    assert _reread_record(sample_config) == (True, [])
    assert run(sample_config).commit_sha is None and len(reads(healthy.helper)) == 3


def _run_record(config: Config) -> dict[str, int]:
    """The newest run's ``runs.counts_json``: its change counts and what ``_Cycle._run_tally`` adds."""
    with Manifest(config.state_paths.db) as m:
        (raw,) = m._db.execute("SELECT counts_json FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
    record: dict[str, int] = json.loads(raw)
    return record


LOOKED = {"reread_for": ANY}
"""In the record of a run that brought a source's re-read record up to date: what it looked for, a number
of its own (``test_a_run_record_says_what_its_re_read_looked_for``)."""


def test_a_run_record_says_what_its_re_read_looked_for(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source's re-read record says what it was written for, and a cycle goes by it only when that is
    what it looks for.  The setup report cannot work that out (it builds no registry), so each run that
    brings a record up to date says it in its run record: the front of the same digest, as an integer.
    A new number once there is an engine, and none from a ``materialise PATH`` run, which reads no file
    again and leaves the records as they are."""

    def stored() -> int:
        with Manifest(sample_config.state_paths.db) as m:
            raw = m.get_meta(cycle_mod._REREAD_META + SID)
        assert raw is not None
        return int(json.loads(raw)[0]["for"][: cycle_mod._REREAD_FOR_DIGITS], 16)

    assert run(sample_config).exit_code == 0
    plain = _run_record(sample_config)["reread_for"]
    assert plain == stored() and isinstance(plain, int)
    assert run(sample_config).commit_sha is None and _run_record(sample_config)["reread_for"] == plain
    _use_ocr(monkeypatch, tmp_path)
    assert run(sample_config).exit_code == 0
    with_engine = _run_record(sample_config)["reread_for"]
    assert with_engine == stored() and with_engine != plain, "an engine is something else to look for"
    named = run(
        sample_config,
        materialise_paths=[local_source_dir / "projects" / "sample.md"],
        budget_bytes=10_000_000,
    )
    assert named.exit_code == 0 and "reread_for" not in _run_record(sample_config)
    assert stored() == with_engine


def test_each_run_records_its_ocr_time_and_the_images_that_waited_for_it(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setup report reads OCR's time from the run record (CONTRACTS.md 16.28): milliseconds used, the
    budget, whether it was used up and how many images it left for a later cycle.  Integers only: a
    record never holds a name."""
    assert run(sample_config).exit_code == 0
    before = _run_record(sample_config)
    assert before["converted"] > 0 and not [key for key in before if key.startswith("ocr_")], (
        "a cycle without an engine records no OCR time"
    )
    _use_ocr(monkeypatch, tmp_path)
    ticks = itertools.count(0.0, 100.0)
    monkeypatch.setattr(cycle_mod, "_ocr_clock", lambda: next(ticks))
    for n in range(5):
        picture(local_source_dir / "shots" / f"Contoso shot {n}.png", f"screenshot {n}")
    assert run(sample_config).exit_code == 0
    record = _run_record(sample_config)
    assert {key: record[key] for key in record if key.startswith(("ocr_", "converted"))} == {
        "converted": 2,
        "ocr_budget_s": 180,
        "ocr_deferred": 3,
        "ocr_ms": 200_000,
        "ocr_over": 1,
    }
    assert all(isinstance(value, int) for value in record.values()) and "shot" not in json.dumps(record)
    # Images left for a later cycle's OCR are files on this Mac not converted yet: the NEXT line itself
    # says to sync again (rule 3), so a loop on NEXT reads them all before it goes on.
    step = loop.next_step(sample_config)
    assert (step.rule, step.step) == (
        3,
        f"1 source not fully listed or converted yet ({SID}): run `{loop.BIN} sync` again",
    )
    assert run(sample_config).exit_code == 0 and run(sample_config).exit_code == 0
    last = _run_record(sample_config)
    assert (last["converted"], last["ocr_ms"], last.get("ocr_deferred"), last.get("ocr_over")) == (
        1,
        100_000,
        None,
        None,
    )
    assert loop.next_step(sample_config).rule != 3, "none waits any more"
    assert run(sample_config).commit_sha is None
    assert _run_record(sample_config) == {"converted": 0, "ocr_budget_s": 180, "ocr_ms": 0, **LOOKED}, (
        "an idle cycle with an engine"
    )


def test_the_run_record_counts_what_was_converted_without_ocr_and_why(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document converted past the cycle's OCR time, the re-read that gives it its text, a scan longer
    than the page limit, and a helper that stops working: each is a count in the run record."""
    assert run(sample_config).exit_code == 0
    engine = shade_engine(tmp_path / "ocr-bin", {90 + n: [f"Delivery note {n}"] for n in range(4)})
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    monkeypatch.setattr(pdf_mod, "MAX_PAGES", 1)
    (local_source_dir / "scans").mkdir()
    cover = (["The cover page has a text layer of its own"], [])
    build_picture_pdf(
        local_source_dir / "scans" / "Contoso long scan.pdf",
        [cover, ([], [page_picture(90)]), ([], [page_picture(91)])],
    )
    assert run(sample_config).exit_code == 0
    record = _run_record(sample_config)
    assert (record["converted"], record["ocr_page_cap"]) == (1, 1), "the second scanned page: past the limit"
    assert "ocr_failed" not in record and "ocr_without_budget" not in record
    monkeypatch.setattr(cycle_mod, "_OCR_BUDGET_S", 0.0)
    build_picture_pdf(local_source_dir / "scans" / "Contoso late scan.pdf", [cover, ([], [page_picture(92)])])
    assert run(sample_config).exit_code == 0
    record = _run_record(sample_config)
    assert (record["converted"], record["ocr_without_budget"], record["ocr_over"]) == (1, 1, 1)
    assert "ocr_page_cap" not in record, "converted without OCR: no limit of OCR was reached"
    assert record["reread_left"] == 1 and "reread" not in record, "it waits for a sync with OCR time"
    assert loop.next_step(sample_config).notes[-1].startswith("sync again: 1 file in ")
    monkeypatch.setattr(cycle_mod, "_OCR_BUDGET_S", 180.0)
    assert run(sample_config).exit_code == 0
    record = _run_record(sample_config)
    assert (record["reread"], record["converted"]) == (1, 0) and "reread_kept" not in record
    failing = fake_engine(tmp_path / "failing", fail=True)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(failing))
    for n in range(3):
        picture(local_source_dir / "projects" / f"Contoso Site Plan {n}.png", f"Loading dock {n}")
    assert run(sample_config).exit_code == 0
    record = _run_record(sample_config)
    assert (record["ocr_failed"], record["ocr_without_down"], record["ocr_down"]) == (1, 2, 1)
    assert "Contoso" not in json.dumps(record) and "scan" not in json.dumps(record)


def test_the_run_record_counts_a_file_converted_again_from_the_same_bytes(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the same files are converted run after run is a question the setup report answers from the
    run record: ``converted_again`` is a file converted from the bytes its own pages were made from, when
    the run just before had converted them too.  The loop here is a file the walk calls maybe-changed
    whose pages are never found intact."""
    assert run(sample_config).exit_code == 0
    first = _run_record(sample_config)
    assert first["converted"] > 1 and "converted_again" not in first
    assert "converted_seen" not in first, "a first run has seen no bytes before"
    assert run(sample_config).commit_sha is None
    assert _run_record(sample_config) == {"converted": 0, **LOOKED}
    monkeypatch.setattr(cycle_mod, "_pages_intact", lambda _repo, _outs: False)
    source = local_source_dir / "projects" / "sample.md"

    def touch() -> None:
        stamp = source.stat().st_mtime_ns + 5_000_000_000
        os.utime(source, ns=(stamp, stamp))

    touch()
    assert run(sample_config).exit_code == 0
    record = _run_record(sample_config)
    assert (record["converted"], record["converted_seen"]) == (1, 1)
    assert "converted_again" not in record, "the run just before converted nothing"
    touch()
    assert run(sample_config).exit_code == 0
    record = _run_record(sample_config)
    assert (record["converted"], record["converted_seen"], record["converted_again"]) == (1, 1, 1)


def test_a_copy_of_a_file_the_run_before_converted_is_no_file_converted_again(
    sample_config: Config, local_source_dir: Path
) -> None:
    """The cache row the run record went by is of the bytes and the converter, not of the file.  A second
    file with the bytes of one the run before had converted (a copy, a re-export, one attachment saved
    twice) was counted as converted again, which the setup report calls the sign of a loop.  A repeat is
    a file whose own pages were made from those bytes."""
    assert run(sample_config).exit_code == 0
    source = local_source_dir / "projects" / "sample.md"
    shutil.copyfile(source, source.with_name("Contoso sample copy.md"))
    assert run(sample_config).commit_sha is not None
    record = _run_record(sample_config)
    assert record["converted"] == 1 and not [key for key in record if key.startswith("converted_")]
    with Manifest(sample_config.state_paths.db) as m:
        twins = m._db.execute(
            "SELECT COUNT(*), COUNT(DISTINCT o.action_key) FROM outputs o JOIN items i "
            "ON i.source_id = o.source_id AND i.stable_id = o.stable_id WHERE i.name LIKE '%sample%.md'"
        ).fetchone()
    assert tuple(twins) == (2, 1), "the two files do share one action key"
    # A third file with those bytes in the run after: the key was used by the run just before, and it is
    # still no repeat.
    shutil.copyfile(source, source.with_name("Contoso sample copy 2.md"))
    assert run(sample_config).commit_sha is not None
    record = _run_record(sample_config)
    assert record["converted"] == 1 and not [key for key in record if key.startswith("converted_")]


def test_a_conversion_that_failed_is_tried_again_a_bounded_number_of_times(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``converted_failed`` counts a conversion in each run it failed in.  B13 round 17 U3: the row was
    marked "retried next cycle", but the next pass found the same canonical hash and an intact stub and
    settled it, so a pandoc that timed out under load left a permanent stub. The same bytes are now
    converted again in up to ``_CONVERT_RETRIES`` later runs, so a converter that always fails on one file
    stops being run on it; new bytes count from zero."""
    from agentsync.convert.markdown import MarkdownConverter  # noqa: PLC0415

    real = MarkdownConverter.convert
    tries: list[str] = []

    def failing(self: Any, src: Path, *, name: str) -> Any:
        if name.startswith("Contoso broken"):
            tries.append(name)
            raise RuntimeError("no such heading")
        return real(self, src, name=name)

    monkeypatch.setattr(MarkdownConverter, "convert", failing)
    broken = local_source_dir / "projects" / "Contoso broken.md"
    broken.write_text("# Notes\n\nA page the converter fails on.\n", encoding="utf-8")
    assert run(sample_config).exit_code == 0
    first = _run_record(sample_config)
    assert first["converted_failed"] == 1 and first["converted"] > 1 and len(tries) == 1
    for n in range(cycle_mod._CONVERT_RETRIES):
        assert run(sample_config).commit_sha is None
        assert _run_record(sample_config) == {"converted": 1, "converted_failed": 1, **LOOKED}
        assert len(tries) == 2 + n
    for _ in range(2):
        assert run(sample_config).commit_sha is None
        assert _run_record(sample_config) == {"converted": 0, **LOOKED}
    assert len(tries) == 1 + cycle_mod._CONVERT_RETRIES, "then the same bytes are not converted again"
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, "projects/Contoso broken.md")
    assert row is not None
    assert row.state is RowState.QUARANTINED and (row.state_reason or "").startswith("conversion failed")
    broken.write_text("# Notes\n\nNew bytes, and the converter still fails.\n", encoding="utf-8")
    assert run(sample_config).exit_code == 0
    record = _run_record(sample_config)
    assert (record["converted"], record["converted_failed"], len(tries)) == (
        1,
        1,
        2 + cycle_mod._CONVERT_RETRIES,
    )
    assert "converted_seen" not in record
    assert run(sample_config).commit_sha is None
    assert len(tries) == 3 + cycle_mod._CONVERT_RETRIES, "new bytes are tried again from zero"
    monkeypatch.setattr(MarkdownConverter, "convert", real)
    assert run(sample_config).commit_sha is not None, "a retry that works publishes the page"
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, "projects/Contoso broken.md")
        left = m.get_meta(cycle_mod._RETRY_META + SID)
    assert row is not None and row.state is RowState.LIVE and row.state_reason is None
    assert left == "{}", "a file that converts leaves the retry record"


def _pandoc_gone(config: Config, tmp_path: Path) -> Config:
    """``config`` with ``[convert] pandoc_path`` set to a file that is not there: pandoc cannot start."""
    gone = tmp_path / "gone" / "pandoc"
    return dataclasses.replace(config, convert=dataclasses.replace(config.convert, pandoc_path=gone))


def test_a_file_whose_converter_could_not_start_is_converted_once_it_starts(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 17 U3 (probe PD): a .docx added while pandoc could not start got a "conversion failed:
    converter unavailable" stub and a QUARANTINE row, and once install.sh had put pandoc back every later
    sync settled the stub as unchanged: the file stayed "unreadable" until its bytes changed. While pandoc
    still cannot start the row stays an error (its stub and error line as they are) and is not read, and
    the first sync in which it starts converts the file."""
    assert run(sample_config).exit_code == 0
    fetched: list[str] = []
    real_fetch = LocalArm.fetch

    def fetch(self: LocalArm, item: Any, *args: Any, **kwargs: Any) -> Any:
        fetched.append(item.rel_path)
        return real_fetch(self, item, *args, **kwargs)

    monkeypatch.setattr(LocalArm, "fetch", fetch)
    kickoff = local_source_dir / "projects" / "Contoso kickoff.docx"
    shutil.copy2(local_source_dir / "projects" / "sample.docx", kickoff)
    rel = "projects/Contoso kickoff.docx"
    broken = _pandoc_gone(sample_config, tmp_path)
    for n in range(2):
        fetched.clear()
        report = run(broken)
        assert (rel in fetched) is (n == 0), "nothing reads its bytes while pandoc cannot start"
        [error] = [e for s in report.sources for e in s.errors]
        assert error.startswith(f"{rel!r}: conversion failed: converter unavailable: "), error
        with Manifest(sample_config.state_paths.db) as m:
            row = m.item_by_path(SID, rel)
        assert row is not None and row.last_verdict is Verdict.ERROR, row
        assert row.state is RowState.QUARANTINED
        assert _quarantine_reason(sample_config, rel).startswith("conversion failed: converter unavailable")
    report = run(sample_config)
    assert [e for s in report.sources for e in s.errors] == []
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
        assert row is not None
        [out] = [o for o in m.outputs_for(SID, row.stable_id) if o.output_path.endswith(".md")]
    assert row.state is RowState.LIVE and row.last_verdict is not Verdict.ERROR, row
    assert out.converter_id == "pandoc-gfm" and out.converter_version != "unavailable", out
    page = (sample_config.docs_repo / out.output_path).read_text(encoding="utf-8")
    assert "unavailable" not in page and "conversion failed" not in page
    assert rel not in (sample_config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")


def test_a_stub_settled_before_the_retry_is_read_again_once_its_converter_starts(
    sample_config: Config, local_source_dir: Path, tmp_path: Path
) -> None:
    """B13 round 17 U3, the verifier's second part: a "converter unavailable" stub a build before the retry
    settled (verdict touched_not_changed, nothing pending) is a page the re-read pass reads again once its
    converter starts, as it reads a page an older converter version made; a cycle in which it still cannot
    start leaves the source's re-read record open, so a later one with the same build reads it."""
    assert run(sample_config).exit_code == 0
    kickoff = local_source_dir / "projects" / "Contoso kickoff.docx"
    shutil.copy2(local_source_dir / "projects" / "sample.docx", kickoff)
    rel = "projects/Contoso kickoff.docx"
    run(_pandoc_gone(sample_config, tmp_path))
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
        assert row is not None
        m.set_verdict(SID, row.stable_id, Verdict.TOUCHED_NOT_CHANGED)  # as the build before U3 left it
        m.set_meta(cycle_mod._REREAD_META + SID, "")  # and a re-read record from that build
    run(_pandoc_gone(sample_config, tmp_path))  # pandoc still cannot start: nothing to read yet, not done
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
        assert row is not None and row.last_verdict is not Verdict.ERROR and row.state is RowState.QUARANTINED
    assert run(sample_config).exit_code == 0
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
        assert row is not None
        [out] = [o for o in m.outputs_for(SID, row.stable_id) if o.output_path.endswith(".md")]
    assert row.state is RowState.LIVE and out.converter_version != "unavailable", (row, out)
    assert rel not in (sample_config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")


def test_a_foreground_sync_whose_converter_could_not_start_names_the_pandoc_check(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 17 U3 (probe PD): the sync's NEXT went on to the baseline step while a file's converter
    could not start, and its stderr carried the convert logger's WARNING beside the report's own error
    line. NEXT now names the pandoc check by status (a sync prints no check line); the WARNING is held back
    from a foreground run's stderr since its error line says it, and a LaunchAgent's err.log keeps it."""
    assert run(sample_config).exit_code == 0
    shutil.copy2(
        local_source_dir / "projects" / "sample.docx", local_source_dir / "projects" / "Contoso k.docx"
    )
    cfg = sample_config.config_path
    gone = tmp_path / "gone" / "pandoc"
    cfg.write_text(
        cfg.read_text(encoding="utf-8") + f'\n[convert]\npandoc_path = "{gone}"\n', encoding="utf-8"
    )
    capsys.readouterr()
    cli.main(["sync", "--config", str(cfg)])
    out, err = capsys.readouterr()
    assert "conversion failed: converter unavailable" in out, out
    [next_line] = [ln for ln in out.splitlines() if ln.startswith("NEXT: ")]
    assert next_line == (
        "NEXT: the pandoc check failed (a file's converter could not start in this sync, so it is not "
        "converted yet): run `~/.local/bin/agentsync status`, whose [FAIL] pandoc line names the fix"
    ), out
    assert "agentsync.convert" not in err and "cannot run (" not in err, err
    assert convert_mod._ECHOED_WHEN == cycle_mod.ECHOED_WHEN, "the key the convert logger marks it with"
    # B13 round 18 V13: the count line said "converted 1 ... 1 failed" beside "it is not converted yet". A
    # file whose converter could not start was not read: it is named apart, and in neither N nor F.
    [count] = [ln for ln in out.splitlines() if ln.startswith("converted ")]
    assert count == (
        "converted 0, deferred 0 online-only; 1 waiting for its converter (it could not start; read once it "
        "does)"
    ), out
    record = _run_record(sample_config)
    assert (record["converted"], record["converter_waiting"]) == (0, 1) and "converted_failed" not in record
    # B13 round 19 W2, W32, W42: a second sync with pandoc still gone kept the error line and the NEXT but
    # dropped the waiting clause, as only the first sync's conversion counted the file.
    cli.main(["sync", "--config", str(cfg)])
    again = capsys.readouterr().out
    assert again.count("conversion failed: converter unavailable") == 1, again
    assert [ln for ln in again.splitlines() if ln.startswith("converted ")] == [count], again
    record = _run_record(sample_config)
    assert (record["converted"], record["converter_waiting"]) == (0, 1) and "converted_failed" not in record
    cfg.write_text(cfg.read_text(encoding="utf-8").replace(f'pandoc_path = "{gone}"', ""), encoding="utf-8")
    cli.main(["sync", "--config", str(cfg)])
    out = capsys.readouterr().out
    [count] = [ln for ln in out.splitlines() if ln.startswith("converted ")]
    assert count == "converted 1, deferred 0 online-only", "converted once, in the sync that read it"
    assert "converter_waiting" not in _run_record(sample_config)


def test_a_waiting_stubs_error_line_names_why_its_converter_cannot_start_now(
    sample_config: Config, local_source_dir: Path, tmp_path: Path
) -> None:
    """B13 round 19 W51: while a stub's converter could not start, every sync printed the reason stored by
    the cycle that first failed, so a cause that changed (another missing pandoc_path, or an older build's
    words) stayed hidden until the converter started. The error line reads this cycle's reason; the stub and
    QUARANTINE row keep theirs, as nothing about the file changed."""
    assert run(sample_config).exit_code == 0
    shutil.copy2(
        local_source_dir / "projects" / "sample.docx", local_source_dir / "projects" / "Contoso k.docx"
    )
    rel = "projects/Contoso k.docx"

    def missing(name: str) -> Config:
        gone = Path("/") / name / "pandoc"  # short, so the reason's 300 characters hold the folder's name
        return dataclasses.replace(
            sample_config, convert=dataclasses.replace(sample_config.convert, pandoc_path=gone)
        )

    [first] = [e for s in run(missing("contoso-first")).sources for e in s.errors]
    assert (
        first.startswith(f"{rel!r}: conversion failed: converter unavailable: ") and "contoso-first" in first
    )
    [second] = [e for s in run(missing("contoso-second")).sources for e in s.errors]
    assert second.startswith(f"{rel!r}: conversion failed: converter unavailable: "), second
    assert "contoso-second" in second and "contoso-first" not in second, second
    assert "contoso-first" in _quarantine_reason(sample_config, rel), "the stub's row keeps its reason"


def test_a_converter_error_line_is_the_same_in_the_first_sync_and_the_next(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 20 X5 (probe PD): with pandoc gone the first sync cut the error line's reason at the stored
    reason's 200 characters, so it ended "looked at ~/.local/share/uv/tools/…", while the next sync's line
    (W51's, rebuilt from that sync's exception) kept 300 and the whole path. Both print the uncut reason now,
    to the line's 300; the stored reason keeps its 200, so the second sync leaves the stub page as it was."""
    assert run(sample_config).exit_code == 0
    shutil.copy2(
        local_source_dir / "projects" / "sample.docx", local_source_dir / "projects" / "Contoso k.docx"
    )
    rel = "projects/Contoso k.docx"
    deep = Path("/") / "Users" / ("contoso-" * 15) / ".local/share/uv/tools/agentsync/pypandoc/files/pandoc"
    gone = dataclasses.replace(
        sample_config, convert=dataclasses.replace(sample_config.convert, pandoc_path=deep)
    )
    [first] = [e for s in run(gone).sources for e in s.errors]
    reason = first.removeprefix(f"{rel}: ")
    assert len(reason) > 200 and len(first) < 300, (len(reason), len(first))
    assert first.endswith("pypandoc/files/pandoc"), first
    [page] = (sample_config.docs_repo / f"mirror/{SID}/projects").glob("*k.docx.md")
    before = (page.read_bytes(), page.stat().st_mtime_ns)
    assert _quarantine_reason(sample_config, rel).endswith("…"), "the stored reason keeps its 200"
    [second] = [e for s in run(gone).sources for e in s.errors]
    assert second == first
    assert (page.read_bytes(), page.stat().st_mtime_ns) == before, "the stub stands"


def _settle_as_an_older_build(config: Config, rel: str) -> None:
    """Leave ``rel``'s row as a build before the retry did (B13 round 17 U3): its verdict touched_not_changed,
    nothing pending, and the source's re-read record one from that build."""
    with Manifest(config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
        assert row is not None
        m.set_verdict(SID, row.stable_id, Verdict.TOUCHED_NOT_CHANGED)
        m.set_meta(cycle_mod._REREAD_META + SID, "")


def test_a_re_read_that_waits_for_its_converter_is_no_sync_again(
    sample_config: Config, local_source_dir: Path, tmp_path: Path
) -> None:
    """B13 round 18 V57: while a stub's converter could not start, its source's re-read record stayed open
    with nothing left to read, and loop.next_step said "sync again" after every sync, which no sync cleared.
    The run record counts such files apart (``reread_waits``), the note says another sync does not clear
    it, and the sync's NEXT names the pandoc check, though no error line says why. One sync in which the
    converter starts reads the file, and the note is gone."""
    assert run(sample_config).exit_code == 0
    kickoff = local_source_dir / "projects" / "Contoso kickoff.docx"
    shutil.copy2(local_source_dir / "projects" / "sample.docx", kickoff)
    rel = "projects/Contoso kickoff.docx"
    broken = _pandoc_gone(sample_config, tmp_path)
    run(broken)
    _settle_as_an_older_build(sample_config, rel)
    for _ in range(2):
        report = run(broken)
        record = _run_record(sample_config)
        # the stub, and since B13 round 42 C2292 pandoc's own pages too: pandoc_path is a [convert] edit, and
        # a converter that cannot start keeps its drift targets waiting rather than dropping them
        assert record.get("reread_waits", 0) >= 1 and "reread_left" not in record, record
        notes = loop.next_step(sample_config).notes
        assert not [n for n in notes if n.startswith(loop.SYNC_AGAIN)], notes
        assert [n for n in notes if loop._REREAD_STUCK_ONE in n or loop._REREAD_STUCK in n], notes
        assert report.converter_down and not [e for s in report.sources for e in s.errors]
        assert cli._unavailable_steps(broken, report), "NEXT names the pandoc check"
    report = run(sample_config)
    assert not report.converter_down and "reread_waits" not in _run_record(sample_config)
    assert not [n for n in loop.next_step(sample_config).notes if "read again" in n]
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
    assert row is not None and row.state is RowState.LIVE, row


def test_a_stub_whose_converter_could_not_start_is_a_first_read_on_the_re_read_path(
    sample_config: Config, local_source_dir: Path, tmp_path: Path
) -> None:
    """B13 round 18 V61: an older build's "converter unavailable" stub, read by the re-read pass once pandoc
    starts, was counted as read again and not as converted (``again``), though no converter had read its
    bytes; the work queue counts the same event as converted. It is a first read now, in N and in R."""
    assert run(sample_config).exit_code == 0
    shutil.copy2(
        local_source_dir / "projects" / "sample.docx", local_source_dir / "projects" / "Contoso k.docx"
    )
    rel = "projects/Contoso k.docx"
    run(_pandoc_gone(sample_config, tmp_path))
    _settle_as_an_older_build(sample_config, rel)
    run(_pandoc_gone(sample_config, tmp_path))
    report = run(sample_config)
    assert (source_report(report).converted, report.read_again, report.read_first) == (1, 1, 1)
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
    assert row is not None and row.state is RowState.LIVE, row


def test_a_converter_that_answers_after_failing_to_start_counts_no_ocr_failure(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 18 V64: pandoc's ``--version`` failed inside ``convert_file`` (a time-out on a busy Mac) and
    answered on the cycle's next call, so ``_lacks`` called the "converter unavailable" result one OCR left
    unread and the run record counted an OCR failure for an engine that never ran."""
    assert run(sample_config).exit_code == 0
    engine = fake_engine(tmp_path / "ocr-bin")
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    assert run(sample_config).exit_code == 0
    real = pandoc_mod._PandocRunner.version
    failed: list[bool] = []

    def version(self: Any) -> str:
        frame = sys._getframe(1)
        while frame is not None and frame.f_code.co_name != "_identity":
            frame = frame.f_back  # type: ignore[assignment]
        if frame is not None and not failed:
            failed.append(True)
            raise pandoc_mod.ConversionError("pandoc timed out after 300s")
        return real(self)

    monkeypatch.setattr(pandoc_mod._PandocRunner, "version", version)
    rel = "projects/Contoso kickoff.docx"
    shutil.copy2(local_source_dir / "projects" / "sample.docx", local_source_dir / rel)
    report = run(sample_config)
    assert failed, "convert_file's version() failed once"
    [error] = [e for s in report.sources for e in s.errors]
    assert error.startswith(f"{rel!r}: conversion failed: converter unavailable: pandoc timed out"), error
    record = _run_record(sample_config)
    assert not {"ocr_failed", "ocr_without_budget", "ocr_without_down"} & set(record), record
    run(sample_config)
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
    assert row is not None and row.state is RowState.LIVE, row


def test_the_retry_record_drops_a_file_that_is_gone_and_keeps_a_stub(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 18 V63: ``convert-retry:<source>`` kept the entry of a file that failed, was given up and
    was then deleted upstream and removed, for good. An entry goes once its file is no failed conversion's
    stub; one whose file still is one keeps its count, so its retries stay bounded (a prune by LIVE rows
    would drop that count at once and convert the file in every cycle)."""
    from agentsync.convert.markdown import MarkdownConverter  # noqa: PLC0415

    real = MarkdownConverter.convert

    def failing(self: Any, src: Path, *, name: str) -> Any:
        if name.startswith("Contoso broken"):
            raise RuntimeError("no such heading")
        return real(self, src, name=name)

    monkeypatch.setattr(MarkdownConverter, "convert", failing)
    gone = local_source_dir / "projects" / "Contoso broken gone.md"
    kept = local_source_dir / "projects" / "Contoso broken kept.md"
    for path in (gone, kept):
        path.write_text(f"# {path.stem}\n\nA page the converter fails on.\n", encoding="utf-8")
    for _ in range(cycle_mod._CONVERT_RETRIES + 2):
        run(sample_config)

    with Manifest(sample_config.state_paths.db) as m:
        ids = {p.name: m.item_by_path(SID, f"projects/{p.name}") for p in (gone, kept)}
    stable = {name: row.stable_id for name, row in ids.items() if row is not None}

    def held() -> dict[str, int]:
        with Manifest(sample_config.state_paths.db) as m:
            record = json.loads(m.get_meta(cycle_mod._RETRY_META + SID) or "{}")
        return {name: record[sid][1] for name, sid in stable.items() if sid in record}

    assert held() == {gone.name: cycle_mod._CONVERT_RETRIES, kept.name: cycle_mod._CONVERT_RETRIES}
    gone.unlink()
    for _ in range(4):
        run(sample_config)
    with Manifest(sample_config.state_paths.db) as m:
        row = m.get_item(SID, stable[gone.name])
    assert row is None or row.state is not RowState.QUARANTINED, row
    assert held() == {kept.name: cycle_mod._CONVERT_RETRIES}


@pytest.mark.parametrize("fixed", [True, False], ids=["converter-fixed", "still-failing"])
def test_a_failed_conversion_an_older_build_settled_gets_the_bounded_retries_once(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, fixed: bool
) -> None:
    """B13 round 18 V65: a build before the retry (B13 round 17 U3) settled an ordinary failed conversion's
    stub as unchanged after one cycle (a pandoc time-out under load), and it stayed a stub until its bytes
    changed while the contract, the report and the guide said it is tried again. Once per manifest every
    such stub is given the ERROR verdict again, so the cycle tries it ``_CONVERT_RETRIES`` times as it tries
    a failure of this build."""
    from agentsync.convert.markdown import MarkdownConverter  # noqa: PLC0415

    real = MarkdownConverter.convert
    tries: list[str] = []
    failing = [True]

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if name.startswith("Contoso flaky"):
            tries.append(name)
            if failing[0]:
                raise RuntimeError("pandoc timed out after 60 s")
        return real(self, src, name=name)

    monkeypatch.setattr(MarkdownConverter, "convert", convert)
    rel = "projects/Contoso flaky.md"
    (local_source_dir / rel).write_text("# Notes\n\nA page converted under load.\n", encoding="utf-8")
    run(sample_config)
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._RETRY_META + SID, "{}")  # a build before the retry kept no record
        m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._RETRY_LEGACY_META,))  # nor the flag
    _settle_as_an_older_build(sample_config, rel)
    failing[0] = not fixed
    tries.clear()
    for _ in range(cycle_mod._CONVERT_RETRIES + 2):
        run(sample_config)
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
        flag = m.get_meta(cycle_mod._RETRY_LEGACY_META)
    assert row is not None and flag is not None
    quarantine = (sample_config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")
    if fixed:
        assert row.state is RowState.LIVE and len(tries) == 1, (row, tries)
        assert rel not in quarantine
    else:
        assert len(tries) == cycle_mod._CONVERT_RETRIES, "tried the bounded number of times, then settled"
        assert row.state is RowState.QUARANTINED and row.last_verdict is not Verdict.ERROR, row
        assert rel in quarantine


def test_the_upgrades_retry_of_an_older_builds_failure_says_so_once(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 19 W18: the one-time retry of failures an older build settled (V65) logged its count at
    INFO only, which a foreground sync does not print, so an error settled long ago came back in two syncs
    with nothing saying why. The sync that moves them says so in one note, and the run record keeps the
    count for the report; no other sync says it, nor one with no such failure."""
    from agentsync.convert.markdown import MarkdownConverter  # noqa: PLC0415

    real = MarkdownConverter.convert
    tries: list[str] = []

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if name.startswith("Contoso flaky"):
            tries.append(name)
            raise RuntimeError("pandoc timed out after 60 s")
        return real(self, src, name=name)

    monkeypatch.setattr(MarkdownConverter, "convert", convert)
    cfg = str(sample_config.config_path)
    note = (
        "  note: 1 conversion an older build gave up on is tried again, up to 2 times in the syncs of its "
        "source from this one on; its error may show again until those tries are used"
    )
    rel = "projects/Contoso flaky.md"
    (local_source_dir / rel).write_text("# Notes\n\nA page converted under load.\n", encoding="utf-8")
    cli.main(["sync", "--config", cfg])
    assert "an older build gave up on" not in capsys.readouterr().out, "a fresh manifest moves nothing"
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._RETRY_META + SID, "{}")
        m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._RETRY_LEGACY_META,))
    _settle_as_an_older_build(sample_config, rel)
    tries.clear()
    outs = []
    for _ in range(cycle_mod._CONVERT_RETRIES + 1):
        cli.main(["sync", "--config", cfg])
        outs.append(capsys.readouterr().out)
        if len(outs) == 1:
            assert _run_record(sample_config)["legacy_retried"] == 1
            assert len(tries) == 1, "the sync that says so is the first of the tries"
    assert outs[0].splitlines().count(note) == 1, outs[0]
    assert all("an older build gave up on" not in out for out in outs[1:]), outs[1:]
    assert "legacy_retried" not in _run_record(sample_config)
    assert len(tries) == cycle_mod._CONVERT_RETRIES, "up to 2 times, as the note says"


def test_the_upgrades_retry_note_says_a_conversion_it_made_current_is_current(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 21 Y28: the upgrade's sync said "1 conversion an older build gave up on is tried again ...
    its error may show again until then" in the sync that converted it: the note counted the rows the move
    took, not their outcome. A row the same sync made current says so; the retry words, ending "until those
    tries are used", are left for a row that failed again. The run record's count is unchanged."""
    from agentsync.convert.markdown import MarkdownConverter  # noqa: PLC0415

    real = MarkdownConverter.convert
    failing = [True]

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if name.startswith("Contoso flaky") and failing[0]:
            raise RuntimeError("pandoc timed out after 60 s")
        return real(self, src, name=name)

    monkeypatch.setattr(MarkdownConverter, "convert", convert)
    cfg = str(sample_config.config_path)
    rel = "projects/Contoso flaky.md"
    (local_source_dir / rel).write_text("# Notes\n\nA page converted under load.\n", encoding="utf-8")
    cli.main(["sync", "--config", cfg])
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._RETRY_META + SID, "{}")
        m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._RETRY_LEGACY_META,))
    _settle_as_an_older_build(sample_config, rel)
    failing[0] = False  # the converter works now
    capsys.readouterr()
    cli.main(["sync", "--config", cfg])
    out = capsys.readouterr().out
    notes = [ln for ln in out.splitlines() if "an older build gave up on " in ln]
    assert notes == [
        "  note: 1 conversion an older build gave up on was tried again in this sync and is now current"
    ], out
    assert "may show again" not in out and "until then" not in out
    assert _run_record(sample_config)["legacy_retried"] == 1
    assert _run_record(sample_config)["legacy_cleared"] == 1  # B13 round 22 Z35: the record keeps it
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
    assert row is not None and row.state is RowState.LIVE, row


@pytest.mark.parametrize("works", [True, False])
def test_the_upgrades_retry_note_follows_a_row_a_safe_save_re_keyed_in_the_same_sync(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    works: bool,
) -> None:
    """B13 round 23 A62: the move records each row under its stable id before any source is read, and a
    safe-save (a temp file renamed over the file, so a new inode) re-keys the row in the same sync. Its old id
    then read as gone, which counted it settled: "is settled ... not tried again" over a file that sync made
    current, or one that failed again and is tried again under its new id. The count follows the rekey's
    alias: current when the converter works, the retry words when it still fails."""
    from agentsync.convert.markdown import MarkdownConverter  # noqa: PLC0415

    real = MarkdownConverter.convert
    failing = [True]

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if name.startswith("Contoso flaky") and failing[0]:
            raise RuntimeError("pandoc timed out after 60 s")
        return real(self, src, name=name)

    monkeypatch.setattr(MarkdownConverter, "convert", convert)
    cfg = str(sample_config.config_path)
    rel = "projects/Contoso flaky.md"
    path = local_source_dir / rel
    path.write_text("# Notes\n\nA page converted under load.\n", encoding="utf-8")
    cli.main(["sync", "--config", cfg])
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._RETRY_META + SID, "{}")
        m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._RETRY_LEGACY_META,))
        before = m.item_by_path(SID, rel)
    _settle_as_an_older_build(sample_config, rel)
    saved = path.with_name(".Contoso flaky.md.sb-save")
    saved.write_text("# Notes\n\nA page converted under load.\n", encoding="utf-8")
    saved.replace(path)  # a safe-save: same name, a new inode
    failing[0] = not works
    capsys.readouterr()
    cli.main(["sync", "--config", cfg])
    out = capsys.readouterr().out
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
    assert before is not None and row is not None and row.stable_id != before.stable_id, "re-keyed"
    notes = [ln for ln in out.splitlines() if "an older build gave up on " in ln]
    assert len(notes) == 1, out
    assert "settled" not in notes[0], notes
    if works:
        assert notes[0].endswith("was tried again in this sync and is now current"), notes
        assert row.state is RowState.LIVE, row
        assert _run_record(sample_config)["legacy_cleared"] == 1
    else:
        assert notes[0].endswith("may show again until those tries are used"), notes
        assert (row.state_reason or "").startswith(convert_mod.CONVERSION_FAILED), row
    assert "legacy_settled" not in _run_record(sample_config)


@pytest.mark.parametrize("outcome", ["unreadable", "refused"])
def test_the_upgrades_retry_note_says_a_conversion_it_settled_is_not_tried_again(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    """B13 round 22 Z55: the upgrade's sync tried a failure an older build gave up on, the converter now made
    an unreadable stub of it (or a label rule refused it), and the note still said it "is tried again, up to 2
    times ... its error may show again". Its reason is no failed conversion, so no try is left and no error
    comes back. The note says it is settled; the next syncs say nothing and never call the converter."""
    from agentsync.convert.markdown import MarkdownConverter  # noqa: PLC0415
    from agentsync.errors import UnreadableSourceError  # noqa: PLC0415

    real_convert = MarkdownConverter.convert
    real_screen = content_policy.screen_file
    mode = ["failing"]
    tries: list[str] = []

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if name.startswith("Contoso flaky") and mode[0] != "fine":
            tries.append(mode[0])
            if mode[0] == "unreadable":
                raise UnreadableSourceError(content_policy.EMPTY_OUTPUT_REASON)
            raise RuntimeError("pandoc timed out after 60 s")
        return real_convert(self, src, name=name)

    def screen(path: Path, *, name: str, policy: Any) -> Any:
        if name.startswith("Contoso flaky") and mode[0] == "refused":
            tries.append("refused")
            return content_policy.Screening(
                content_policy.ScreenStatus.REFUSED,
                "label-excluded",
                f"{content_policy.REFUSED_PREFIX}sensitivity label Contoso Secret is excluded by [policy]",
            )
        return real_screen(path, name=name, policy=policy)

    monkeypatch.setattr(MarkdownConverter, "convert", convert)
    monkeypatch.setattr(content_policy, "screen_file", screen)
    cfg = str(sample_config.config_path)
    rel = "projects/Contoso flaky.md"
    (local_source_dir / rel).write_text("# Notes\n\nA page converted under load.\n", encoding="utf-8")
    cli.main(["sync", "--config", cfg])
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._RETRY_META + SID, "{}")
        m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._RETRY_LEGACY_META,))
    _settle_as_an_older_build(sample_config, rel)
    mode[0] = outcome
    tries.clear()
    capsys.readouterr()
    cli.main(["sync", "--config", cfg])
    out = capsys.readouterr().out
    notes = [ln for ln in out.splitlines() if "an older build gave up on " in ln]
    assert notes == [
        "  note: 1 conversion an older build gave up on was tried again in this sync and is settled; this "
        "sync's counts say how (unreadable, refused or removed), and it is not tried again"
    ], out
    assert "now current" not in out and "may show again" not in out
    assert tries == [outcome], tries
    assert _run_record(sample_config)["legacy_retried"] == 1
    assert _run_record(sample_config)["legacy_settled"] == 1  # B13 round 22 Z35: the report reads it
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
    want = RowState.QUARANTINED if outcome == "unreadable" else RowState.REFUSED
    assert row is not None and row.state is want, row
    assert not (row.state_reason or "").startswith(convert_mod.CONVERSION_FAILED), row
    for _ in range(2):
        cli.main(["sync", "--config", cfg])
        assert "an older build gave up on" not in capsys.readouterr().out
    assert tries == [outcome], "no try is left, as the note says"


UPGRADE_WAITS = (
    "  note: 1 conversion an older build gave up on was tried again in this sync and is refused until a "
    "converter for its type is ready (the OCR engine for an image); the next sync that has one reads it "
    "again, and its error may show again"
)
"""The upgrade's note over a ``no converter`` stub a later sync reads again (B13 round 23 A63)."""


@pytest.mark.parametrize("case", ["no engine", "helper stops", "label rule"])
def test_the_upgrades_retry_note_says_an_image_stubbed_for_want_of_its_engine_waits_for_it(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    """B13 round 23 A63: the upgrade's sync tried an image an older build gave up on with no OCR engine
    (or with a helper that stopped answering in that sync), gave it the ``no converter`` stub, and the note
    called it settled, "not tried again"; the next sync with the engine read it again. Such a stub waits for
    its converter: its own note, the run record's ``legacy_waiting``, and the next sync with a working engine
    reads it. Under a label rule no image is read, so there the stub is settled, as the note says."""
    engine = _use_ocr(monkeypatch, tmp_path)
    real = image_mod.ImageConverter.convert
    broken = [True]

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if broken[0]:
            raise RuntimeError("Contoso decoder crashed")  # a converter's bug, not the helper's
        return real(self, src, name=name)

    monkeypatch.setattr(image_mod.ImageConverter, "convert", convert)
    rel = "projects/Contoso chart.png"
    picture(local_source_dir / rel, "Loading dock")
    config = config_with(tmp_path, local_source_dir)
    cfg = str(config.config_path)
    cli.main(["sync", "--config", cfg])
    with Manifest(config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
        assert row is not None and (row.state_reason or "").startswith(convert_mod.CONVERSION_FAILED), row
        m.set_meta(cycle_mod._RETRY_META + SID, "{}")
        m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._RETRY_LEGACY_META,))
    _settle_as_an_older_build(config, rel)
    broken[0] = False
    if case == "no engine":
        monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(None))
    elif case == "helper stops":
        failing = fake_engine(tmp_path / "failing", fail=True)
        monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(failing))
    else:
        config = config_with(tmp_path, local_source_dir, LABEL_RULE)
    capsys.readouterr()
    cli.main(["sync", "--config", cfg])
    out = capsys.readouterr().out
    notes = [ln for ln in out.splitlines() if "an older build gave up on " in ln]
    with Manifest(config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
    assert row is not None and cycle_mod._no_converter_stub(row), row
    record = _run_record(config)
    if case == "label rule":
        assert notes == [
            "  note: 1 conversion an older build gave up on was tried again in this sync and is settled; "
            "this sync's counts say how (unreadable, refused or removed), and it is not tried again"
        ], out
        assert (record.get("legacy_settled"), record.get("legacy_waiting")) == (1, None), record
        seen = len(reads(engine.helper))
        for _ in range(2):
            cli.main(["sync", "--config", cfg])
            assert "an older build gave up on" not in capsys.readouterr().out
        assert len(reads(engine.helper)) == seen, "a label rule reads no image, as the note says"
        return
    assert notes == [UPGRADE_WAITS], out
    assert "settled" not in out and "up to 2 times" not in out, out
    assert (record.get("legacy_settled"), record.get("legacy_waiting")) == (None, 1), record
    healthy = _use_ocr(monkeypatch, tmp_path)
    cli.main(["sync", "--config", cfg])
    assert "an older build gave up on" not in capsys.readouterr().out
    assert len(reads(healthy.helper)) == 1, "the next sync with the engine reads it, as the note says"
    fm, body = _image_page(config, rel)
    assert fm["status"] == "current" and body.rstrip().endswith("Loading dock"), (fm, body)


@pytest.mark.parametrize("name", ["Contoso chart.png", "Contoso all hands.mp4"], ids=["image", "recording"])
def test_the_upgrades_retry_settles_a_graph_file_no_sync_reads_again(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """B13 round 24 B73: ``_stub_settled``'s download clause had no test (made ``return False``, every
    legacy test stayed green), and it took only images. A Graph file an older build gave up on, stubbed ``no
    converter`` by the upgrade's sync (an image is never downloaded for OCR; a recording has no converter
    with no media helper), is read again by no sync: ``_reread`` refuses a Graph source and
    ``_recording_candidates`` reads stubs through a LocalArm only. The run counts it settled, never waiting,
    so the note never says a later sync reads it."""
    config = config_with(tmp_path, local_source_dir, GRAPH_SOURCE)
    drive = FakeDrive({"I1": (name, b"Contoso bytes no converter reads")})
    client = GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    )
    try:
        run(config, client=client, only=["drive"])
        with Manifest(config.state_paths.db) as m:  # as a build before the stub left it
            failed = f"{convert_mod.CONVERSION_FAILED}: Contoso crashed"
            m.set_state("drive", "I1", RowState.QUARANTINED, failed)
            m.set_verdict("drive", "I1", Verdict.TOUCHED_NOT_CHANGED)
            m.set_meta(cycle_mod._RETRY_META + "drive", "{}")
            m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._RETRY_LEGACY_META,))
        report = run(config, client=client, only=["drive"])
    finally:
        client.close()
    [row] = _file_rows(config, "drive").values()
    assert row.name == name and cycle_mod._no_converter_stub(row), row
    assert (report.legacy_retried, report.legacy_settled, report.legacy_waiting) == (1, 1, 0), report


@pytest.mark.parametrize(
    ("kind", "name", "dataless", "settled"),
    [
        ("graph_drive", "Contoso all hands.mp4", False, True),
        ("graph_drive", "Contoso chart.png", False, True),
        ("local", "Contoso review.mov", True, True),
        ("local", "Contoso review.m4v", False, False),
        ("local", "Contoso chart.png", False, False),
    ],
    ids=["graph recording", "graph image", "online-only recording", "local recording", "local image"],
)
def test_a_recording_only_a_download_would_read_is_settled_with_no_media_helper(
    kind: str, name: str, dataless: bool, settled: bool
) -> None:
    """B13 round 24 B73: with no media helper no converter claims a recording, so the upgrade's sync stubs one
    ``no converter``; a Graph or online-only one is read again by no sync (``_reread`` refuses a Graph source,
    ``_recording_candidates`` reads stubs through a LocalArm only), yet it was counted waiting, and the note
    said the next sync with a helper reads it. The engine-only suffixes are the converters' own, not this
    run's registry, which claims no recording here. One on this Mac waits, as an image there does."""
    me: Any = SimpleNamespace(
        registry=SimpleNamespace(policy=SimpleNamespace(labels_active=False)),
        config=SimpleNamespace(sources=[SimpleNamespace(id=SID, kind=SourceKind(kind))]),
    )
    row: Any = SimpleNamespace(source_id=SID, name=name, dataless=dataless)
    assert cycle_mod._Cycle._stub_settled(me, row) is settled


def test_the_upgrades_retry_note_counts_a_source_this_sync_does_not_read_in_its_own_syncs(
    tmp_path: Path,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 20 X53: the upgrade's move takes the settled failures of every source, once per manifest, so
    a failure of a source the sync does not read (paused here; ``reconcile --source``, no Graph client or the
    time limit do the same) is counted in its note but not tried in it, and "up to 2 times from this sync on"
    was false for it. The note counts the tries in the syncs of each file's own source; a later sync of that
    source makes the first try, and no sync says it again."""
    from agentsync.convert.markdown import MarkdownConverter  # noqa: PLC0415

    real = MarkdownConverter.convert
    tries: list[str] = []

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if name.startswith("Contoso flaky"):
            tries.append(name)
            raise RuntimeError("pandoc timed out after 60 s")
        return real(self, src, name=name)

    monkeypatch.setattr(MarkdownConverter, "convert", convert)
    other = tmp_path / "other"
    other.mkdir()
    (other / "Contoso flaky.md").write_text("# Notes\n\nA page converted under load.\n", encoding="utf-8")
    config = two_source_config(tmp_path, local_source_dir, other)
    cfg = str(config.config_path)
    cli.main(["sync", "--config", cfg])
    capsys.readouterr()
    with Manifest(config.state_paths.db) as m:
        row = m.item_by_path("second", "Contoso flaky.md")
        assert row is not None
        m.set_verdict("second", row.stable_id, Verdict.TOUCHED_NOT_CHANGED)
        m.set_meta(cycle_mod._RETRY_META + "second", "{}")
        m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._RETRY_LEGACY_META,))
    tries.clear()
    live = config.config_path.read_text(encoding="utf-8")
    config.config_path.write_text(live + 'state = "paused"\n', encoding="utf-8")  # the second source's block
    cli.main(["sync", "--config", cfg])
    config.config_path.write_text(live, encoding="utf-8")
    out = capsys.readouterr().out
    assert (
        "  note: 1 conversion an older build gave up on is tried again, up to 2 times in the syncs of its "
        "source from this one on; its error may show again until those tries are used"
    ) in out.splitlines(), out
    assert "from this sync on" not in out
    assert tries == [], "the sync that says so does not read that file's source"
    outs = []
    for _ in range(cycle_mod._CONVERT_RETRIES + 1):
        cli.main(["sync", "--config", cfg])
        outs.append(capsys.readouterr().out)
    assert len(tries) == cycle_mod._CONVERT_RETRIES, "up to 2 times, in the syncs of its own source"
    assert all("an older build gave up on" not in o for o in outs), outs


def test_an_unreadable_conversion_is_counted_apart_from_a_failed_one(
    sample_config: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """§16.45 R2: a file named ``.msg`` that is no Outlook message gets an UNREADABLE stub, which is not a
    failed conversion: the run record counts it as ``converted_unreadable``, the source's report as
    ``unreadable``, and the sync's last line says so after its usual words."""
    from agentsync import cli  # noqa: PLC0415

    (local_source_dir / "projects" / "Contoso budget.msg").write_text("not an Outlook message\n")
    report = run(sample_config)
    assert report.exit_code == 0
    record = _run_record(sample_config)
    assert record["converted_unreadable"] == 1 and "converted_failed" not in record, record
    rep = source_report(report)
    assert (rep.unreadable, rep.conversion_failed) == (1, 0)
    capsys.readouterr()
    cli._print_report(report)
    last = capsys.readouterr().out.splitlines()[-1]
    assert last == (
        f"converted {rep.converted}, deferred 0 online-only (of the converted: 1 unreadable, 0 failed, "
        "0 refused)"
    ), last


def test_a_file_refused_after_its_read_is_named_in_the_sync_lines_split(
    tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 6 G35: a file whose bytes were read and then refused (here a binary ``.msg`` under a label
    rule, whose label cannot be read) is in ``converted``, as before, and the sync's last line now says how
    many of the converted were refused, so N no longer reads as N pages with new content."""
    renewal = msg_bytes(plain="The price is agreed.\n")
    (local_source_dir / "projects" / "Contoso renewal.msg").write_bytes(renewal)
    report = run(config_with(tmp_path, local_source_dir, LABEL_RULE))
    assert report.exit_code == 0
    rep = source_report(report)
    assert (rep.unreadable, rep.conversion_failed, rep.refused) == (0, 0, 1), rep
    capsys.readouterr()
    from agentsync import cli  # noqa: PLC0415

    cli._print_report(report)
    last = capsys.readouterr().out.splitlines()[-1]
    assert last.startswith(f"converted {rep.converted}, deferred 0 online-only")
    # B13 round 10 L33: its stub says a label rule withheld it, and the split says so of the one refused
    assert (
        "(of the converted: 0 unreadable, 0 failed, 1 refused, 1 of them withheld: its label cannot be read)"
        in last
    )


def test_the_limit_marks_are_the_converters_own_wording() -> None:
    assert cycle_mod._PAGE_CAP_MARK in pdf_mod._SCANNED_OUTCOMES[pdf_mod._OCR_OVER_LIMIT]
    assert cycle_mod._PAGE_CAP_MARK in pdf_mod._NO_TEXT_PAST_LIMIT
    assert cycle_mod._PICTURE_CAP_MARK in image_mod._PICTURES_CUT


def test_an_image_without_text_is_a_settled_stub_outside_the_curation_queue(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page per logo would be curation work for ever. The stub is cached and settled: nothing reads the
    file again, and the curation queue, which lists every current page no topic cites, does not hold it."""
    engine = _use_ocr(monkeypatch, tmp_path)
    logo = "projects/Contoso logo.png"
    picture(local_source_dir / logo)
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    assert run(sample_config).exit_code == 0
    fm, body = _image_page(sample_config, logo)
    assert (fm["status"], fm["reason"]) == ("unreadable", "no text found in the image by on-device OCR")
    assert "[image" not in body
    uncovered = curate.uncovered_mirror_pages(DocsLayout(root=sample_config.docs_repo), [])
    assert slug.mirror_rel_path(SID, SITE_PLAN) in uncovered
    assert slug.mirror_rel_path(SID, logo) not in uncovered
    assert _file_rows(sample_config)[logo].last_verdict is Verdict.QUARANTINED
    fetched = _fetches(monkeypatch)
    assert run(sample_config).commit_sha is None and fetched == [] and len(reads(engine.helper)) == 2
    assert loop.next_step(sample_config).rule != 3


def test_a_credential_read_from_an_image_is_quarantined_like_any_other_text(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The secret scan reads every page a cycle writes, and what OCR read is in the page (the summary, which
    is front matter, holds none of it): a screenshot of a key is a ``contains a credential`` stub."""
    _use_ocr(monkeypatch, tmp_path)
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    console = "projects/Contoso console.png"
    picture(local_source_dir / console, "Access keys", f"aws key {key}")
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    fm, body = _image_page(sample_config, console)
    assert fm["reason"] == "contains a credential" and key not in body + str(fm)
    assert not committed_blobs_containing(sample_config.docs_repo, key.encode())


# ---------------------------------------------------------------------------------------------------------
# re-read once: a file converted before something its converter has is read again, once (CONTRACTS 16.27)
# ---------------------------------------------------------------------------------------------------------

COMMENTS = "[comments on this page (PDF annotations):]"
REVIEW = "projects/Contoso widget review.pdf"
PLAIN_PDF = "projects/sample.pdf"


def _commented(path: Path, title: str) -> Path:
    """A one-page PDF with one reviewer's note on it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    note = f"/Subtype /Text /Rect [400 700 420 720] /T (Roe, John) /Contents (Check {title})"
    return build_annotated_pdf(path, [([title, "Totals by region"], [note])])


@contextlib.contextmanager
def _before_comments(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The PDF emitter from before comments were kept: it says 2.0.0 and writes no comment."""
    with monkeypatch.context() as old:
        old.setattr(pdf_mod, "_EMITTER_VERSION", "2.0.0")
        old.setattr(pdf_mod, "_render_comments", lambda _found: [])
        yield


def _shade_png(path: Path, shade: int) -> Path:
    """A real gray PNG, every pixel ``shade``: an image file the ``shade_engine`` helper tells by it."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    path.parent.mkdir(parents=True, exist_ok=True)
    head = chunk(b"IHDR", struct.pack(">IIBBBBB", 96, 64, 8, 0, 0, 0, 0))
    pixels = chunk(b"IDAT", zlib.compress((b"\x00" + bytes([shade]) * 96) * 64))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + head + pixels + chunk(b"IEND", b""))
    return path


def _reread_record(config: Config, sid: str = SID) -> tuple[bool, list[str]]:
    """(done, tried) of the re-read record the last cycle wrote for ``sid``."""
    with Manifest(config.state_paths.db) as m:
        raw = m.get_meta(cycle_mod._REREAD_META + sid)
    assert raw is not None
    newest = json.loads(raw)[0]
    return newest["done"], newest["tried"]


def _reread_notes(config: Config) -> list[str]:
    """The loop's note lines about files still to read again (``loop._reread_note``)."""
    return [note for note in loop.next_step(config).notes if "read again" in note]


def _sync_again(left: int, sid: str = SID) -> str:
    """By the count (B13 round 15 S65: "1 file(s) ... are")."""
    files = f"1 file in {sid} is" if left == 1 else f"{left} files in {sid} are"
    return (
        f"sync again: {files} still to be read again, once, for what this build's "
        "converters have gained (each sync reads about 2 minutes' worth); it does not block the next step"
    )


def _reread_failed(config: Config, sid: str = SID) -> dict[str, int]:
    """Stable id -> the cycles its re-read failed in, for the files not yet given up."""
    with Manifest(config.state_paths.db) as m:
        raw = m.get_meta(cycle_mod._REREAD_META + sid)
    assert raw is not None
    return dict(json.loads(raw)[0].get("failed", {}))


def _mirror_page(config: Config, rel: str) -> tuple[dict[str, Any], str]:
    return page(config.docs_repo, slug.mirror_rel_path(SID, rel))


def _mirror_bytes(config: Config, *rels: str) -> dict[str, bytes]:
    return {rel: (config.docs_repo / slug.mirror_rel_path(SID, rel)).read_bytes() for rel in rels}


LONG_CSV = "Contoso long table.csv"


def test_a_lower_max_page_bytes_reaches_existing_pages_through_the_re_read_c2021(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 41 C2021 (ruling 143): an edit of [convert] max_page_bytes changed every converter's options
    hash and re-read no file, so an existing page kept the old cap (505,253 bytes measured under a cap of
    8,192) until its bytes changed. An options-drift target of the re-read reads a local file whose page was
    built under other options again: under a re-read budget used up at once status counts them (and moves no
    page); then the CSV's page is row-capped within the new cap with its sidecar, the pages that come out the
    same only move their key (nothing else committed), and a second sync commits nothing and counts none."""
    rows = "\n".join(f"Contoso-{n:04d},Northwind order {n},{n * 7 % 1000}" for n in range(1200))
    (meetings / LONG_CSV).write_text("id,name,amount\n" + rows + "\n", encoding="utf-8")
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    big = (config.docs_repo / slug.mirror_rel_path(SID, LONG_CSV)).read_bytes()
    assert len(big) > 8192 and b"[row cap:" not in big
    others = _mirror_bytes(config, "notes.md", "README.txt")
    capped = config_with(tmp_path, meetings, "\n[convert]\nmax_page_bytes = 8192\n")
    monkeypatch.setattr(cycle_mod, "_REREAD_BUDGET_S", 0.0)
    report = run(capped)
    assert report.exit_code == 0 and report.commit_sha is None
    record = _run_record(capped)
    assert record["reread_options"] == 3 and record["reread_left"] == 3, record
    said = _reread_notes(capped)
    assert f"3 files in {SID} have pages made under other converter options" in "\n".join(said), said
    monkeypatch.setattr(cycle_mod, "_REREAD_BUDGET_S", 120.0)
    head = git(capped.docs_repo, "rev-parse", "HEAD").strip()
    report = run(capped)
    assert report.exit_code == 0 and report.commit_sha is not None
    page_bytes = (capped.docs_repo / slug.mirror_rel_path(SID, LONG_CSV)).read_bytes()
    # row-capped at the new cap: the CSV table budget (max_page_bytes - 1024, C1886) holds the guarded body,
    # banner and sidecar footer included, within it; the front matter is outside the cap (B13 round 42 C2250)
    body = page_bytes[page_bytes.index(b"\n---\n", 4) + 5 :]
    assert b"[row cap:" in body and len(body) <= 8192 < len(big), (len(page_bytes), len(body))
    changed = git(capped.docs_repo, "diff", "--name-only", head, "HEAD").split()
    pages = [p for p in changed if p.startswith("mirror/")]
    assert pages and all("contoso-long-table.csv" in p for p in pages), changed
    assert _mirror_bytes(capped, "notes.md", "README.txt") == others, "a page that comes out the same stays"
    assert "reread_options" not in _run_record(capped) and _reread_notes(capped) == []
    assert run(capped).commit_sha is None, "a second sync commits nothing"
    assert "reread_options" not in _run_record(capped) and _reread_notes(capped) == []


RENAMED_CSV = "Contoso long table renamed.csv"


def _long_csv_synced(tmp_path: Path, meetings: Path) -> tuple[Config, Config, int]:
    """C2021's setup: a long CSV page built under the default cap, then the config with the cap at 8,192,
    and the uncapped page's size."""
    rows = "\n".join(f"Contoso-{n:04d},Northwind order {n},{n * 7 % 1000}" for n in range(1200))
    (meetings / LONG_CSV).write_text("id,name,amount\n" + rows + "\n", encoding="utf-8")
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    big = len((config.docs_repo / slug.mirror_rel_path(SID, LONG_CSV)).read_bytes())
    assert big > 8192
    return config, config_with(tmp_path, meetings, "\n[convert]\nmax_page_bytes = 8192\n"), big


def _read_again_and_capped(capped: Config, rel: str, big: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """A sync with the re-read's full budget row-caps ``rel``'s page, and the next counts nothing."""
    monkeypatch.setattr(cycle_mod, "_REREAD_BUDGET_S", 120.0)
    assert run(capped).exit_code == 0
    page_bytes = (capped.docs_repo / slug.mirror_rel_path(SID, rel)).read_bytes()
    assert b"[row cap:" in page_bytes and len(page_bytes) < 8192 + 1024 < big, len(page_bytes)
    assert run(capped).commit_sha is None
    assert "reread_options" not in _run_record(capped) and _reread_notes(capped) == []


def test_a_page_renamed_in_the_edits_own_sync_is_still_read_again_for_its_options_c2243(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 42 C2243 with C2291 (ruling 154): a rename restamps the page's ``built_run``
    (``rewrite_frontmatter``) and keeps its options, and the drift query dated a page by that column, so a CSV
    renamed in the sync that first saw the cap edit kept its 54,907-byte page for good. The query dates a page
    by the run that converted it (its cache row's ``created_run``): the renamed page is still counted, then
    row-capped."""
    _config, capped, big = _long_csv_synced(tmp_path, meetings)
    monkeypatch.setattr(cycle_mod, "_REREAD_BUDGET_S", 0.0)
    (meetings / LONG_CSV).rename(meetings / RENAMED_CSV)
    assert run(capped).exit_code == 0
    assert (capped.docs_repo / slug.mirror_rel_path(SID, RENAMED_CSV)).is_file()
    assert _run_record(capped)["reread_options"] == 3, _run_record(capped)
    _read_again_and_capped(capped, RENAMED_CSV, big, monkeypatch)


def test_a_page_renamed_in_a_later_sync_than_the_edit_is_still_read_again_for_its_options_c2291(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2291: the cap edit in one sync, the rename in the next, both under a re-read budget used up at once;
    the renamed page was exempt from then on. It is counted in both syncs, then row-capped."""
    _config, capped, big = _long_csv_synced(tmp_path, meetings)
    monkeypatch.setattr(cycle_mod, "_REREAD_BUDGET_S", 0.0)
    assert run(capped).exit_code == 0 and _run_record(capped)["reread_options"] == 3
    (meetings / LONG_CSV).rename(meetings / RENAMED_CSV)
    assert run(capped).exit_code == 0
    assert _run_record(capped)["reread_options"] == 3, _run_record(capped)
    _read_again_and_capped(capped, RENAMED_CSV, big, monkeypatch)


def test_a_page_repaired_after_the_edit_is_still_read_again_for_its_options_c2291(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2291's repair variant: recover's repair (``rewrite_frontmatter`` on a provenance mismatch, or
    ``_republish_from_cache`` for a damaged page) stamps the page's ``outputs`` row with the repairing run
    and keeps its options hash, as a rename does. A page so stamped after the edit is still a drift target
    (its cache row still dates its conversion) and is row-capped."""
    _config, capped, big = _long_csv_synced(tmp_path, meetings)
    monkeypatch.setattr(cycle_mod, "_REREAD_BUDGET_S", 0.0)
    assert run(capped).exit_code == 0 and _run_record(capped)["reread_options"] == 3
    with Manifest(capped.state_paths.db) as m:
        row = m.item_by_path(SID, LONG_CSV)
        assert row is not None
        (last,) = m._db.execute("SELECT MAX(run_id) FROM runs").fetchone()
        with m._db:  # what the repairing run writes: built_run, nothing else that dates the conversion
            m._db.execute(
                "UPDATE outputs SET built_run = ? WHERE source_id = ? AND stable_id = ?",
                (last, SID, row.stable_id),
            )
    assert run(capped).exit_code == 0
    assert _run_record(capped)["reread_options"] == 3, _run_record(capped)
    _read_again_and_capped(capped, LONG_CSV, big, monkeypatch)


def test_an_options_edit_with_a_converter_that_cannot_start_keeps_its_pages_waiting_c2292(
    sample_config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 42 C2292 (ruling 154): the drift targets of a converter that could not start were dropped,
    the source's record was closed, and once pandoc was back no sync read its pages again under the new
    options. They wait as its stubs wait (V57): the record stays open, they are counted in ``reread_waits``
    and never as a "sync again", and the first sync in which pandoc starts reads them, once."""
    assert run(sample_config).exit_code == 0
    edited = dataclasses.replace(
        sample_config, convert=dataclasses.replace(sample_config.convert, max_page_bytes=200_000)
    )
    broken = _pandoc_gone(edited, tmp_path)
    for n in range(2):
        run(broken)
        record = _run_record(sample_config)
        assert record.get("reread_waits", 0) >= 1, record
        assert _reread_record(sample_config)[0] is False, "the source's record stays open"
        notes = loop.next_step(sample_config).notes
        # the first sync reads the other converters' pages again (so another sync may read more); the second
        # reads none, and its files wait on pandoc: no sync clears them while it cannot start
        if n:
            assert not [n for n in notes if n.startswith(loop.SYNC_AGAIN)], notes
            assert [n for n in notes if loop._REREAD_STUCK in n or loop._REREAD_STUCK_ONE in n], notes
    # B13 round 43 C2448 (ruling 169): pandoc comes back at the path ``broken`` names, so [convert] and its
    # options meta stay as the edit left them; running ``edited`` instead was a second edit, which re-read
    # the pages whether or not their waiting targets were kept
    real_bin, _ = pandoc_mod.resolved_pandoc(None)
    gone = broken.convert.pandoc_path
    assert gone is not None
    gone.parent.mkdir(parents=True, exist_ok=True)
    gone.symlink_to(real_bin)
    with Manifest(sample_config.state_paths.db) as m:
        meta = m.get_meta(cycle_mod._CONVERT_OPTIONS_META)
    fetched = _fetches(monkeypatch)
    assert run(broken).exit_code == 0
    with Manifest(sample_config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._CONVERT_OPTIONS_META) == meta, "no second edit"
    assert any(rel.endswith(".docx") for rel in fetched), fetched
    assert "reread_waits" not in _run_record(sample_config)
    assert _reread_record(sample_config)[0] is True
    del fetched[:]
    assert run(broken).commit_sha is None and fetched == [], "read once"


def test_an_options_edit_asks_only_the_converters_that_made_a_page_whether_they_start_c2246(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 42 C2246 (ruling 154): the drift check asked every converter of the registry whether it
    starts, so after a [convert] edit a source with no pandoc page printed pandoc's "cannot run" WARNING and
    its NEXT. Only a converter that made a page for the source is asked."""
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    edited = config_with(tmp_path, meetings, "\n[convert]\nmax_page_bytes = 200000\n")
    broken = _pandoc_gone(edited, tmp_path)
    asked: list[str] = []
    real = cycle_mod._Cycle._runs

    def runs(self: Any, conv: Any) -> bool:
        asked.append(conv.converter_id)
        return bool(real(self, conv))

    monkeypatch.setattr(cycle_mod._Cycle, "_runs", runs)
    report = run(broken)
    assert report.exit_code == 0 and not report.converter_down, report
    with Manifest(config.state_paths.db) as m:
        made = {cid for cid, _version, _reason in m.produced_by(SID)}
    assert asked and set(asked) <= made, (asked, made)
    assert not any(cid.startswith("pandoc") for cid in asked), asked


@pytest.mark.parametrize("ocr", ["up", "down-in-the-edits-run"])
def test_a_banner_bump_after_an_options_edit_reads_no_page_again_c2270(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch, ocr: str
) -> None:
    """B13 round 42 C2270 (ruling 154): after an edit that moved one converter's options (max_rows_per_sheet:
    text-plain's), the pages of the others kept their hashes and their old runs; a later BANNER_VERSION bump
    moved every hash and made them drift targets, with a note blaming an edit nobody made. The edit's own hash
    set is stored with it, so a bump re-reads nothing, as a bump with no edit before it does; the note names
    no cause.

    B13 round 43 C2446 (ruling 169): the bump run kept the build, so it never looked for re-reads and the test
    passed without the fix; a release that bumps the banner changes the build too (``_build_digest``), and
    the test proves ``_drift_targets`` ran. C2447: with the OCR helper failing in the edit's run, its record
    held no hashes, and the bump re-read every page; a later cycle with the same fingerprint and OCR up fills
    the record in."""
    assert loop._REREAD_OPTIONS == (
        "have pages made under other converter options; they are among the files read again"
    )
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    edited = config_with(tmp_path, meetings, "\n[convert]\nmax_rows_per_sheet = 100\n")
    if ocr != "up":
        _fail_ocr(monkeypatch)
    assert run(edited).exit_code == 0
    assert "reread_options" not in _run_record(edited) and _reread_notes(edited) == []

    def edit_record() -> dict[str, Any]:
        with Manifest(edited.state_paths.db) as m:
            return dict(json.loads(m.get_meta(cycle_mod._CONVERT_EDIT_HASHES_META) or "{}"))

    if ocr != "up":
        assert edit_record()["hashes"] == {}, "the edit's run took no hashes with the helper failing"
        _use_ocr(monkeypatch, tmp_path)
        monkeypatch.setattr(cycle_mod, "_build_digest", lambda _root: "contoso-build-2")
        assert run(edited).exit_code == 0  # same fingerprint, OCR up: the record is filled in
    stored = edit_record()
    assert stored["run"] and any(k.startswith("markdown") for k in stored["hashes"]), stored
    monkeypatch.setattr(content_policy, "BANNER_VERSION", content_policy.BANNER_VERSION + 1)
    monkeypatch.setattr(cycle_mod, "_build_digest", lambda _root: "contoso-build-3")  # a real release's
    targets: list[int] = []
    real_targets = cycle_mod._Cycle._drift_targets

    def drift_targets(self: Any, made: Any) -> Any:
        targets.append(1)
        return real_targets(self, made)

    monkeypatch.setattr(cycle_mod._Cycle, "_drift_targets", drift_targets)
    fetched = _fetches(monkeypatch)
    assert run(edited).exit_code == 0
    assert targets, "the bump run looked for re-reads"
    assert "reread_options" not in _run_record(edited) and _reread_notes(edited) == []
    assert "notes.md" not in fetched, fetched


def test_a_banner_bump_commits_nothing_on_a_home_with_guarded_pages_c2929(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 45 C2929 (ruling 196): BANNER_VERSION goes to 2 only if a sync after the bump commits nothing
    on a home with guarded pages (ruling 176's C2270 claim). Measured here on a release that changes the build
    (``_build_digest``): pages of every guarded kind (Markdown, text, Word through pandoc, a workbook, a
    deck), one Markdown source whose own banner line sits under its heading, and a no-ZIP ``.docx`` stub, all
    built by the build before the fix (the eight-line banner scan); the bump run, with the first-line rule,
    reads no file again, fetches none, and HEAD does not move. So the bump keeps an older cached body out and
    costs no commit, and a page the older rule left without a leading banner gets one when its source next
    changes (C2270: a bump re-reads nothing)."""
    from test_convert_builders import build_pptx_rich, build_xlsx_rich  # noqa: PLC0415
    from test_convert_family import word_package  # noqa: PLC0415

    (meetings / "Contoso plan.md").write_text(
        f"# Contoso plan\n\n{content_policy.UNTRUSTED_BANNER}\n\nAgenda\n", encoding="utf-8"
    )
    word_package(meetings / "Contoso notes.docx")
    build_xlsx_rich(meetings / "Contoso book.xlsx")
    build_pptx_rich(meetings / "Contoso deck.pptx")
    (meetings / "Contoso plain.docx").write_bytes(b"Contoso plain text, no ZIP header\n")
    config = config_with(tmp_path, meetings)

    def older_has_banner(body: str) -> bool:  # the eight-line scan before C2929
        return content_policy.UNTRUSTED_BANNER in body.split("\n", 8)[:8]

    with monkeypatch.context() as older:
        older.setattr(content_policy, "has_banner", older_has_banner)
        older.setattr(content_policy, "BANNER_VERSION", 1)
        assert run(config).exit_code == 0
        assert run(config).exit_code == 0
    plan = (config.docs_repo / slug.mirror_rel_path(SID, "Contoso plan.md")).read_text(encoding="utf-8")
    assert "\n# Contoso plan\n\n> [UNTRUSTED CONTENT]" in plan, "the older rule's page: heading above"
    head = gitops.run_git(config.docs_repo, "rev-parse", "HEAD").stdout.strip()
    assert content_policy.BANNER_VERSION == 2, "the bump this measurement allows"
    monkeypatch.setattr(cycle_mod, "_build_digest", lambda _root: "contoso-build-banner")
    fetched = _fetches(monkeypatch)
    report = run(config)
    assert report.exit_code == 0 and report.read_again == 0, report
    assert fetched == [], fetched
    assert gitops.run_git(config.docs_repo, "rev-parse", "HEAD").stdout.strip() == head, "nothing committed"


@pytest.mark.parametrize("value", ["\u00b2", "\u0667"], ids=["superscript-two", "arabic-indic-seven"])
def test_a_convert_record_with_a_non_ascii_digit_is_unrecorded_c2504(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """B13 round 43 C2504 with C2522 (ruling 169): _drift_since took the run from str.isdigit(), so a
    matching fingerprint followed by ``²`` raised ValueError in the sync, and one followed by an Arabic-Indic
    digit read as a run the cycle never wrote. Only ASCII digits are a run; any other value is unrecorded and
    written again, as the setup report reads it."""
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    with Manifest(config.state_paths.db) as m:
        mine = (m.get_meta(cycle_mod._CONVERT_OPTIONS_META) or "").split()[0]
        m.set_meta(cycle_mod._CONVERT_OPTIONS_META, f"{mine} {value}")
    monkeypatch.setattr(cycle_mod, "_build_digest", lambda _root: "contoso-build-2")  # it looks for re-reads
    report = run(config)
    assert report.exit_code == 0, report
    with Manifest(config.state_paths.db) as m:
        fingerprint, run_id = (m.get_meta(cycle_mod._CONVERT_OPTIONS_META) or "").split()
    assert fingerprint == mine and run_id.isascii() and run_id.isdigit(), run_id


@pytest.mark.parametrize(
    "shape",
    ["x 4301", "mine 4301", "garbage 9", "hex superscript", "mine 19", "three fields"],
)
def test_a_convert_record_is_parsed_one_way_c2714(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """B13 round 44 C2714 (completing ruling 169): _drift_since took any two fields, so a matching
    fingerprint before a 4301-digit run id raised int()'s ValueError in the sync, and ``garbage 9`` read as an
    edit in the current run while the report said run 9. Both readers now take manifest.parse_convert_options:
    two fields, a 1-to-64 lowercase hex fingerprint and a 1-to-18 ASCII digit run id, anything else
    unrecorded, so the sync writes ``<mine> 0`` and opens nothing."""
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    with Manifest(config.state_paths.db) as m:
        mine = (m.get_meta(cycle_mod._CONVERT_OPTIONS_META) or "").split()[0]
        value = {
            "x 4301": "x " + "1" * 4301,
            "mine 4301": f"{mine} " + "1" * 4301,
            "garbage 9": "garbage 9",
            "hex superscript": "0123abcd \u00b2",
            "mine 19": f"{mine} " + "1" * 19,
            "three fields": f"{mine} 9 9",
        }[shape]
        m.set_meta(cycle_mod._CONVERT_OPTIONS_META, value)
    assert parse_convert_options(value) is None
    monkeypatch.setattr(cycle_mod, "_build_digest", lambda _root: "contoso-build-2")  # it looks for re-reads
    report = run(config)
    assert report.exit_code == 0, report
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._CONVERT_OPTIONS_META) == f"{mine} 0"
    assert "reread_options" not in _run_record(config)


def test_every_run_reader_reads_a_trailer_as_git_does_c2920(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 45 C2920 (makes worse True for git's extraction without the pin): HEAD recovery read
    ``Agentsync-Run`` with a regex over the whole message while the two history readers took git's trailer
    extraction, so a run line in a body paragraph, a squashed message and an Arabic-Indic digit read one way
    at HEAD and another in history, and a 5000-digit value raised ValueError in all three. One bounded ASCII
    parser and git's extraction serve all three, with ``trailer.separators`` pinned to ``:``, so an operator's
    ``separators = "="`` no longer hides agentsync's own trailers. B13 round 46 C3090: a value is read whole
    and unfolded, so ``invalid 750``, ``7 500`` and a folded ``7`` over `` 500`` are no run; C3091: the newest
    valid trailer is found past newer commits whose line is invalid or in a body paragraph, and a lowercase
    ``agentsync-run:9`` reads in all three, as git's key match reads it."""
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    repo = config.docs_repo

    def readers(message: str) -> tuple[int | None, int, int]:
        gitops.run_git(repo, "commit", "-q", "--allow-empty", "-m", message)
        high = cycle_mod._highest_recorded_run(config)
        return cycle_mod._head_run_id(repo), cycle_mod._newest_run_trailer(repo), high

    base = cycle_mod._highest_recorded_run(config)
    assert base >= 1
    # each newer commit below holds no valid run, so the newest valid one stays the first sync's (C3091)
    assert readers("by hand\n\nAgentsync-Run: \u0667") == (None, base, base)  # an Arabic-Indic seven
    for digits in (20, 5000):  # past int64, and past int()'s 4300-digit limit: ignored, never raised
        assert readers(f"by hand\n\nAgentsync-Run: {'7' * digits}") == (None, base, base)
    # a run line in a body paragraph that is not the trailer block is no run, at HEAD as in history
    assert readers("curated\n\nAgentsync-Run: 7\n\nmore words after it") == (None, base, base)
    # a value read whole and unfolded: no token of it is a run (C3090)
    # and read from git's bytes: text mode turned a lone CR into LF, so ``invalid<CR>750`` gave 750 (C3310)
    for value in ("invalid 750", "7 500", "7\n 500", "invalid\r750", "7\r500"):
        assert readers(f"by hand\n\nAgentsync-Run: {value}") == (None, base, base), value
    # a squashed message: git reads the last paragraph's trailer, at HEAD too
    assert readers("squash\n\nAgentsync-Run: 5\n\nsecond\n\nAgentsync-Run: 6")[:2] == (6, 6)
    # git matches the key blind to case and the space after the colon; so do the prefilter and every reader
    assert readers("by hand\n\nagentsync-run:9") == (9, 9, max(base, 9))
    # past a full batch of matching commits with no valid value, the next batch is read
    monkeypatch.setattr(cycle_mod, "_NEWEST_RUN_BATCH", 2)
    for n in range(3):
        gitops.run_git(repo, "commit", "-q", "--allow-empty", "-m", f"by hand {n}\n\nAgentsync-Run: x{n}")
    assert cycle_mod._newest_run_trailer(repo) == 9
    monkeypatch.setattr(cycle_mod, "_NEWEST_RUN_BATCH", 32)
    # an operator's trailer.separators without ":" (and an alias on the key) hides nothing
    cfg = tmp_path / "contoso-gitconfig"
    cfg.write_text(
        '[trailer]\n\tseparators = "="\n[trailer "Agentsync-Run"]\n\tkey = "Contoso-Key"\n', encoding="utf-8"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    run_n = base + 40
    assert readers(f"sync: contoso\n\nAgentsync-Run: {run_n}\nAgentsync-Version: 1") == (run_n, run_n, run_n)
    # a CRLF-ended message kept verbatim still reads: git trims the CR at a value's end itself (C3310)
    crlf = base + 60
    gitops.run_git(
        repo,
        "commit",
        "-q",
        "--allow-empty",
        "--cleanup=verbatim",
        "-m",
        f"by hand\r\n\r\nAgentsync-Run: {crlf}\r\n",
    )
    assert "\r" in gitops.run_git_raw(repo, "log", "-1", "--format=%B").decode()
    high = cycle_mod._highest_recorded_run(config)
    assert (cycle_mod._head_run_id(repo), cycle_mod._newest_run_trailer(repo), high) == (crlf, crlf, crlf)


@pytest.mark.parametrize("where", ["state", "index", "heading"])
@pytest.mark.parametrize("digits", [19, 5000])
def test_every_run_number_a_page_records_is_bounded_as_a_trailer_is_c3042(
    tmp_path: Path, local_source_dir: Path, where: str, digits: int
) -> None:
    """B13 round 46 C3042 (C2920's twins): STATE.md's ``run:`` line, CHANGELOG.md's index line and a month
    page's ``## <date> · run N ·`` heading were read with a bare int(): 19 digits overflowed SQLite's int64 in
    seed_run_sequence and 5000 raised ValueError before the run began, on every later sync, and publish's
    index rewrite raised on the heading too. Each is read through ``_run_value`` (publish by an equal local
    check), a refused value is no record, and a sync and a dry run go on, numbering from the valid ones."""
    config = config_with(tmp_path, local_source_dir)
    first = run(config)
    assert first.exit_code == 0 and first.commit_sha is not None
    repo, layout, bad = config.docs_repo, config.layout, "9" * digits
    if where == "state":
        path, pattern = layout.state_md, r"^run: \d+ · "
        repl = f"run: {bad} · "
    elif where == "index":
        path, pattern = layout.changelog_md, r"^(- \d{4}-\d{2}-\d{2} · run )\d+( · )"
        repl = rf"\g<1>{bad}\g<2>"
    else:
        [path] = sorted(layout.changelog_dir.glob("*.md"))
        pattern, repl = r"^(## \d{4}-\d{2}-\d{2} · run )\d+( · )", rf"\g<1>{bad}\g<2>"
    text, n = re.subn(pattern, repl, path.read_text(encoding="utf-8"), count=1, flags=re.MULTILINE)
    assert n == 1, (where, path)
    path.write_text(text, encoding="utf-8")
    git(repo, "commit", "-qa", "--allow-empty", "-m", "a run number no build writes")  # STATE.md is untracked
    with Manifest(config.state_paths.db) as m:  # as agentsync's own commit: no recovery resets it
        m.set_tree_sha(git(repo, "rev-parse", "HEAD^{tree}").strip())
    assert cycle_mod._recorded_run_hint(config) <= first.run_id
    assert cycle_mod._highest_recorded_run(config) <= first.run_id
    assert run(config, mode=CycleMode.DRY_RUN).exit_code == 0
    (local_source_dir / "projects" / "Contoso added.txt").write_text("A new page.\n", encoding="utf-8")
    report = run(config)
    assert report.exit_code == 0 and report.commit_sha is not None, report
    assert report.run_id == first.run_id + 1, report.run_id
    assert bad not in layout.changelog_md.read_text(encoding="utf-8")  # the index skipped the bad heading


def test_every_isdigit_that_feeds_int_takes_ascii_digits_only_c2677(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 44 C2677: a superscript ``²`` passes str.isdigit() and int() raised ValueError on it, in the
    run-trailer readers (whose try catches only AgentSyncError), the scope-root record and the recording
    progress; ruling 169's ``isascii() and isdigit()`` now guards each, so such a value is unrecorded."""
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    repo = config.docs_repo
    before = cycle_mod._highest_recorded_run(config)
    for value in ("3", "\u00b2"):  # the newest commit's trailer is the superscript
        gitops.run_git(repo, "commit", "-q", "--allow-empty", "-m", f"by hand\n\nAgentsync-Run: {value}")
    assert cycle_mod._newest_run_trailer(repo) == 3  # the newest valid one, past it (B13 round 46 C3091)
    assert cycle_mod._highest_recorded_run(config) == max(before, 3)
    with Manifest(config.state_paths.db) as m:
        m.set_meta(cycle_mod._SCOPE_ROOT_META + "contoso", "\u00b2:/x")
        assert loop_mod._root_since(m, "contoso") == 0
        stub = SimpleNamespace(manifest=m, run_id=7)
        assert cycle_mod._Cycle._root_since(stub, SimpleNamespace(id="contoso")) == 7  # type: ignore[arg-type]
    assert loop_mod._progress("\u00b2 3") is None and loop_mod._progress("1 3") == (1, 3)
    assert run(config, mode=CycleMode.DRY_RUN).exit_code == 0


def test_parse_convert_options_takes_the_shape_the_cycle_writes_c2714() -> None:
    """C2714's parser: the cycle's own ``<16 hex> <run>`` and a longer digest read; nothing else does."""
    assert parse_convert_options("0123456789abcdef 7") == ("0123456789abcdef", 7)
    assert parse_convert_options("ab" * 32 + " " + "9" * 18) == ("ab" * 32, 10**18 - 1)
    for bad in (None, "", "0123abcd", "0123ABCD 7", "ab" * 33 + " 7", "0123abcd -7", "0123abcd 7.0", "g 7"):
        assert parse_convert_options(bad) is None, bad


def test_an_options_edit_made_before_the_first_recorded_sync_opens_nothing_c2297(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 42 C2297 (ruling 154), the first limit the guides now name: a manifest with no record of
    [convert] (written by a build from before C2021) takes the section as it finds it, so an edit made before
    that first recorded sync re-reads no page; the record starts there."""
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    with Manifest(config.state_paths.db) as m, m._db:
        m._db.execute("DELETE FROM meta WHERE key = ?", (cycle_mod._CONVERT_OPTIONS_META,))
    capped = config_with(tmp_path, meetings, "\n[convert]\nmax_page_bytes = 8192\n")
    fetched = _fetches(monkeypatch)
    assert run(capped).exit_code == 0
    assert "reread_options" not in _run_record(capped) and fetched == [], fetched
    with Manifest(capped.state_paths.db) as m:
        assert (m.get_meta(cycle_mod._CONVERT_OPTIONS_META) or "").endswith(" 0")


def test_an_options_edit_reads_no_recording_again_c2297(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2297's second limit: a recording is not read again for an options edit, even one its converter's
    options hold (the piece key held max_page_bytes until C2296); its page keeps the old cap until the
    recording is read again for another reason. Sending recordings through the drift redid every recording's
    OCR (makes worse True)."""
    monkeypatch.setattr(
        StubRecording,
        "options",
        lambda self: {"piece_ms": PIECE_MS, "max_page_bytes": self._cfg.max_page_bytes},
    )
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 10)
    for _ in range(3):
        run(config)
    assert rec.converts, "the recording has its page"
    read = len(rec.converts)
    capped = config_with(tmp_path, meetings, "\n[convert]\nmax_page_bytes = 8192\n")
    for _ in range(2):
        assert run(capped).exit_code == 0
    assert len(rec.converts) == read, rec.converts
    assert "reread_options" not in _run_record(capped) or _run_record(capped)["reread_options"] == 0


def test_a_pdf_converted_before_comments_were_kept_gains_them_and_is_read_again_once(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PDF mirrored by emitter 2.0.0 gets its reviewers' comments without its bytes changing: the next
    cycle reads it again, once.  A PDF with no comment is read too, and its page stays as it is, byte for
    byte, its 2.0.0 line included.  After that no cycle looks: none of the three queries is run."""
    _commented(local_source_dir / REVIEW, "Contoso widget review")
    fetched = _fetches(monkeypatch)
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
        fm, body = _mirror_page(sample_config, REVIEW)
        assert fm["converter"].startswith("pdf-pypdfium2@2.0.0+") and COMMENTS not in body
        del fetched[:]
        # The floor is above the emitter that runs here: what a re-read wrote would be below it too, so
        # nothing is outdated and no file is read every cycle.
        assert _reread_record(sample_config) == (True, [])
        assert run(sample_config).commit_sha is None and fetched == []
    plain = _mirror_bytes(sample_config, PLAIN_PDF)
    assert run(sample_config, mode=CycleMode.DRY_RUN).exit_code == 0 and fetched == [], (
        "a dry run reads nothing"
    )
    second = run(sample_config)
    [rep] = second.sources
    assert second.commit_sha is not None and sorted(fetched) == [REVIEW, PLAIN_PDF]
    assert (rep.converted, rep.deferred, rep.errors) == (0, 0, ()), "the same bytes are no new conversion"
    assert [c.path for c in second.changes] == [slug.mirror_rel_path(SID, REVIEW)]
    fm, body = _mirror_page(sample_config, REVIEW)
    assert fm["converter"].startswith("pdf-pypdfium2@2.1.3+") and fm["summary"].endswith(
        "1 comment on 1 page"
    )
    assert body.rstrip().endswith(f"{COMMENTS}\n- Note by Roe, John: Check Contoso widget review")
    assert _mirror_bytes(sample_config, PLAIN_PDF) == plain and b"pdf-pypdfium2@2.0.0+" in plain[PLAIN_PDF]
    assert _reread_record(sample_config) == (True, [])
    third = run(sample_config)
    assert third.commit_sha is None and len(fetched) == 2, "no file is read a second time"
    for query in ("produced_by", "reread_candidates", "reread_left", "reread_count"):
        monkeypatch.setattr(Manifest, query, crash)
    assert run(sample_config).commit_sha is None, "nothing is left, and no cycle looks"


_TWO_PARTS = (
    b"From: a@contoso.com\r\nSubject: Contoso two parts\r\nMIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="b1"\r\n\r\n'
    b"--b1\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nContoso first part\r\n"
    b"--b1\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nContoso second part\r\n--b1--\r\n"
)
_NUL_PART = (
    b"From: a@contoso.com\r\nSubject: Contoso nul\r\nMIME-Version: 1.0\r\n"
    b"Content-Type: text/plain\r\nContent-Transfer-Encoding: base64\r\n\r\n//4AAEEAQgA=\r\n"
)


@contextlib.contextmanager
def _before_c3533(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The eml emitter from before B13 round 48's C3533 and C3532: it says 1.1.4, renders only the first text
    part and keeps a part's controls, and msg's body keeps them too."""
    real_walk = eml_mod._body_walk
    with monkeypatch.context() as old:
        old.setattr(eml_mod, "_EMITTER_VERSION", "1.1.4")
        old.setattr(eml_mod, "_body_walk", lambda m: (real_walk(m)[0][:1], set()))
        old.setattr(eml_mod, "_decode_part", eml_mod._decoded_payload)
        old.setattr(msg_mod, "_replace_controls", lambda text: text)
        yield


def test_a_message_page_published_before_c3533_is_read_again_once_c3619(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 49 C3619 (ruling 242, reversing ruling 229's no-re-read): a page eml 1.1.4 wrote dropped
    every text part after the first and kept a NUL, and an unchanged file is never converted again, so it
    stayed so.  eml and msg gain outdated rules on a floor of 1.1.5: the next cycle reads each such .eml and
    .msg again, once, the second part gained and no NUL left, a page that comes out the same kept byte for
    byte, and a third cycle reads nothing."""
    files = {
        "mail/Contoso two parts.eml": _TWO_PARTS,
        "mail/Contoso nul.eml": _NUL_PART,
        "mail/Contoso plain.eml": eml_bytes(plain="Contoso plain body\n"),
        "mail/Contoso mime.msg": _TWO_PARTS,
        "mail/Contoso compound.msg": msg_bytes(plain="Contoso a\x00b body\n"),
    }
    (local_source_dir / "mail").mkdir()
    for rel, data in files.items():
        (local_source_dir / rel).write_bytes(data)
    fetched = _fetches(monkeypatch)
    with _before_c3533(monkeypatch):
        assert run(sample_config).exit_code == 0
        first = _mirror_bytes(sample_config, *files)
        for rel in files:
            assert b"@1.1.4" in first[rel] or b"+eml-1.1.4" in first[rel], rel
        assert b"Contoso second part" not in first["mail/Contoso two parts.eml"]
        assert b"\x00" in first["mail/Contoso nul.eml"] and b"\x00" in first["mail/Contoso compound.msg"]
        del fetched[:]
        assert run(sample_config).commit_sha is None and fetched == [], "the old build never reads it again"
    second = run(sample_config)
    messages = sorted([*files, "projects/sample.eml"])  # the fixture's own .eml, 1.1.4's page too
    assert second.commit_sha is not None and sorted(fetched) == messages, fetched
    changed = {"mail/Contoso two parts.eml", "mail/Contoso nul.eml", "mail/Contoso mime.msg"}
    changed.add("mail/Contoso compound.msg")
    assert sorted(c.path for c in second.changes) == sorted(slug.mirror_rel_path(SID, rel) for rel in changed)
    pages = _mirror_bytes(sample_config, *files)
    for rel in ("mail/Contoso two parts.eml", "mail/Contoso mime.msg"):
        assert b"Contoso second part" in pages[rel] and b"### Part 2 (text/plain)" in pages[rel], rel
    for rel, data in pages.items():
        assert b"\x00" not in data, rel
    assert pages["mail/Contoso plain.eml"] == first["mail/Contoso plain.eml"], "the same page keeps its bytes"
    fm, _body = _mirror_page(sample_config, "mail/Contoso two parts.eml")
    assert fm["converter"].startswith(f"eml-stdlib@{eml_mod._EMITTER_VERSION}+")
    third = run(sample_config)
    assert third.commit_sha is None and len(fetched) == len(messages), "no file is read a second time"


def test_files_mirrored_before_there_was_an_engine_are_read_by_it_once(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files OCR exists for were mirrored before it: an image refused as ``no converter``, a scan
    quarantined as ``no text layer``, a PDF whose scanned page was a marker.  With an engine each is read
    again, once.  A page the engine adds nothing to stays as it is, byte for byte.  The stub of a scan it
    reads nothing in no longer says OCR was not run."""
    scans = local_source_dir / "scans"
    scans.mkdir()
    note, agreement, blank = (
        f"scans/Contoso {n}.pdf" for n in ("delivery note", "supply agreement", "blank scan")
    )
    cover = ["The cover page has a text layer of its own"]
    _shade_png(local_source_dir / SITE_PLAN, 70)
    build_picture_pdf(local_source_dir / note, [([], [page_picture(90)])])
    build_picture_pdf(local_source_dir / agreement, [(cover, []), ([], [page_picture(91)])])
    build_picture_pdf(local_source_dir / blank, [([], [page_picture(92)])])
    assert run(sample_config).exit_code == 0
    assert _mirror_page(sample_config, SITE_PLAN)[0]["reason"] == "no converter for .png"
    for scan in (note, blank):
        fm, _body = _mirror_page(sample_config, scan)
        assert (fm["status"], fm["reason"]) == ("unreadable", pdf_mod._NO_TEXT)
    fm, body = _mirror_page(sample_config, agreement)
    assert fm["status"] == "current" and "ocr" not in fm["converter"]
    assert body.rstrip().endswith("[scanned page: no text layer]")
    assert run(sample_config).commit_sha is None and _reread_record(sample_config) == (True, [])
    documents = [PLAIN_PDF, "projects/sample.pptx", "projects/sample.docx", KICKOFF]
    before = _mirror_bytes(sample_config, *documents)

    said = {70: ["Loading dock"], 90: ["Delivery note 7"], 91: ["Signed in Rotterdam"]}
    engine = shade_engine(tmp_path / "ocr-bin", said)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    fetched = _fetches(monkeypatch)
    second = run(sample_config)
    [rep] = second.sources
    assert sorted(fetched) == sorted([SITE_PLAN, note, agreement, blank, *documents])
    assert (rep.converted, rep.deferred, rep.errors) == (1, 0, ()), (
        "the image: its bytes were never read before"
    )
    fm, body = _mirror_page(sample_config, SITE_PLAN)
    assert fm["status"] == "current" and body.rstrip().endswith("(Apple Vision)]\n\nLoading dock")
    fm, body = _mirror_page(sample_config, note)
    assert fm["status"] == "current" and "+ocr-paper-vision-" in fm["converter"]
    assert body.rstrip().endswith("(Apple Vision)]\n\nDelivery note 7")
    fm, body = _mirror_page(sample_config, agreement)
    assert "+ocr-paper-vision-" in fm["converter"] and body.rstrip().endswith("Signed in Rotterdam")
    assert _mirror_bytes(sample_config, *documents) == before
    fm, _body = _mirror_page(sample_config, blank)
    assert (fm["status"], fm["reason"]) == ("unreadable", pdf_mod._NO_TEXT_FOUND)
    assert "+ocr-paper-vision-" in fm["converter"]
    assert sorted(c.path for c in second.changes) == sorted(
        slug.mirror_rel_path(SID, rel) for rel in (SITE_PLAN, note, agreement, blank)
    )
    rows = _file_rows(sample_config)
    assert [rows[rel].state for rel in (SITE_PLAN, note, blank)] == [
        RowState.LIVE,
        RowState.LIVE,
        RowState.QUARANTINED,
    ]
    assert _reread_record(sample_config) == (True, []) and loop.next_step(sample_config).rule != 3
    runs = len(calls(engine.helper))
    third = run(sample_config)
    assert third.commit_sha is None and len(fetched) == 8 and len(calls(engine.helper)) == runs


def test_pages_the_field_build_of_ocr_wrote_are_read_again_once(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One Mac mirrored with a build of OCR that was never on main: image pages from emitter 1.0.0, which
    named the file in the page, and documents under versions ending ``+ocr-off``.  Both read as current.
    This build reads each such file again, once, and what it writes is not read again."""
    engine = _use_ocr(monkeypatch, tmp_path)
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    real = pdf_mod.PdfConverter.version
    with monkeypatch.context() as field:
        field.setattr(image_mod, "_EMITTER_VERSION", "1.0.0")
        field.setattr(pdf_mod.PdfConverter, "version", lambda self: real(self).split("+ocr-")[0] + "+ocr-off")
        assert run(sample_config).exit_code == 0
        assert _image_page(sample_config, SITE_PLAN)[0]["converter"].startswith("image-ocr@1.0.0+ocr-")
        assert _mirror_page(sample_config, PLAIN_PDF)[0]["converter"].endswith("+ocr-off")
    fetched = _fetches(monkeypatch)
    again = run(sample_config)
    assert again.exit_code == 0 and sorted(fetched) == sorted([SITE_PLAN, PLAIN_PDF])
    assert again.sources[0].converted == 0, "the same bytes are no new conversion"
    assert len(reads(engine.helper)) == 2, "the image is read by the helper under this build's version"
    assert _reread_record(sample_config) == (True, [])
    assert run(sample_config).commit_sha is None and len(fetched) == 2


def test_a_transcript_mirrored_as_plain_text_is_read_again_once_as_turns(
    sample_config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``.vtt`` mirrored before ``vtt-turns`` existed is a ``text-plain`` page.  This build reads it again,
    once, as timed turns, and its re-read record looks again though it said done.  ``text-plain``'s other
    pages (the ``.txt``, the ``.csv``) are not read: ``replaces`` covers the suffixes of the converter that
    replaces, only."""
    vtt = "projects/sample.vtt"
    with monkeypatch.context() as old:
        old.setattr(
            text_mod.PlainTextConverter, "extensions", (*text_mod.PlainTextConverter.extensions, ".vtt")
        )
        old.setattr(vtt_mod.VttConverter, "extensions", ())
        old.setattr(vtt_mod.VttConverter, "replaces", ())
        old.setattr(vtt_mod.VttConverter, "outdated_key", "")
        assert run(sample_config).exit_code == 0
        fm, body = _mirror_page(sample_config, vtt)
        assert fm["converter"].startswith("text-plain@") and "```text\nWEBVTT" in body
        assert run(sample_config).commit_sha is None and _reread_record(sample_config) == (True, [])
    fetched = _fetches(monkeypatch)
    again = run(sample_config)
    assert again.commit_sha is not None and fetched == [vtt]
    assert again.sources[0].converted == 0, "the same bytes are no new conversion"
    assert [c.path for c in again.changes] == [slug.mirror_rel_path(SID, vtt)]
    fm, body = _mirror_page(sample_config, vtt)
    assert fm["converter"].startswith("vtt-turns@1.0.5+")
    assert "\n[00:00:07] SAID Sam Roe: Thanks, I will check them.\n" in body
    assert _mirror_page(sample_config, "projects/sample.txt")[0]["converter"].startswith("text-plain@")
    assert _reread_record(sample_config) == (True, [])
    assert run(sample_config).commit_sha is None and fetched == [vtt], "no file is read a second time"


def test_an_internet_shortcut_stub_from_before_its_converter_is_read_once_as_a_page(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``.url`` refused before ``text-plain`` claimed it is read again, once, with no step of the
    person's: the page is titled by the file's name and its summary names the link target."""
    rel = "projects/Contoso Roadmap.url"
    (local_source_dir / rel).write_bytes(b"[InternetShortcut]\r\nURL=https://contoso.example/roadmap\r\n")
    with monkeypatch.context() as old:
        old.setattr(
            text_mod.PlainTextConverter,
            "extensions",
            tuple(e for e in text_mod.PlainTextConverter.extensions if e != ".url"),
        )
        assert run(sample_config).exit_code == 0
        assert _mirror_page(sample_config, rel)[0]["reason"] == "no converter for .url"
    fetched = _fetches(monkeypatch)
    again = run(sample_config)
    assert again.commit_sha is not None and fetched == [rel]
    fm, body = _mirror_page(sample_config, rel)
    assert fm["converter"].startswith("text-plain@") and fm["status"] == "current"
    assert fm["source_title"] == "Contoso Roadmap.url"
    assert fm["summary"] == "Internet shortcut to https://contoso.example/roadmap"
    assert "```ini\n[InternetShortcut]\nURL=https://contoso.example/roadmap\n```" in body
    assert run(sample_config).commit_sha is None and fetched == [rel], "no file is read a second time"


def test_a_diagram_stub_from_before_its_converter_is_read_once_as_a_page(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``.drawio`` or ``.vsdx`` mirrored before ``diagram-stdlib`` existed is a ``no converter`` stub. This
    build reads each again, once, with no operator step, and nothing else (N47)."""
    rels = ["projects/Contoso Architecture.drawio", "projects/Contoso Network.vsdx"]
    build_drawio(local_source_dir / rels[0], compressed=True)
    build_vsdx(local_source_dir / rels[1])
    with monkeypatch.context() as old:
        old.setattr(diagram_mod.DiagramConverter, "extensions", ())
        assert run(sample_config).exit_code == 0
        assert [_mirror_page(sample_config, rel)[0]["reason"] for rel in rels] == [
            "no converter for .drawio",
            "no converter for .vsdx",
        ]
    fetched = _fetches(monkeypatch)
    again = run(sample_config)
    assert again.commit_sha is not None and sorted(fetched) == rels
    fm, body = _mirror_page(sample_config, rels[0])
    assert (fm["status"], fm["source_title"]) == ("current", "Contoso Architecture.drawio")
    assert (
        fm["converter"].startswith(f"diagram-stdlib@{diagram_mod._EMITTER_VERSION}+")
        and "\n- Contoso API\n" in body
    )
    fm, body = _mirror_page(sample_config, rels[1])
    assert fm["status"] == "current" and "\n- Contoso router -> Server 42: uplink\n" in body
    assert run(sample_config).commit_sha is None and sorted(fetched) == rels, "no file is read a second time"


def test_a_potx_stub_from_before_the_deck_converter_read_templates_is_read_once_as_a_page(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PowerPoint template mirrored as ``no converter for .potx`` is read again, once, with no step of the
    person's, now that the deck converter claims ``.potx`` (R85)."""
    rel = "projects/Contoso Board Template.potx"
    build_potx(local_source_dir / rel)
    with monkeypatch.context() as old:
        old.setattr(pptx_mod.PptxConverter, "extensions", (".pptx",))
        assert run(sample_config).exit_code == 0
        assert _mirror_page(sample_config, rel)[0]["reason"] == "no converter for .potx"
    fetched = _fetches(monkeypatch)
    again = run(sample_config)
    assert again.commit_sha is not None and fetched == [rel]
    # B13 round 4 Q28: one file, read again and read for the first time, so converted as well
    assert (again.read_again, again.read_first, again.sources[0].converted) == (1, 1, 1)
    fm, body = _mirror_page(sample_config, rel)
    assert (fm["status"], fm["source_title"]) == ("current", "Contoso Quarterly Template")
    assert fm["converter"].startswith("pptx-python-pptx@1.0.4+") and "## Contoso Quarterly Template" in body
    assert run(sample_config).commit_sha is None and fetched == [rel], "no file is read a second time"


def _changelog_lines(config: Config, op: str) -> list[str]:
    """Every ``- <op>`` line of the month files under ``CHANGELOG/``."""
    return [
        line
        for month in sorted((config.docs_repo / "CHANGELOG").glob("*.md"))
        for line in month.read_text(encoding="utf-8").splitlines()
        if line.startswith(f"- {op} ")
    ]


@pytest.mark.parametrize(
    ("rel", "converter", "cut", "made_by"),
    [
        ("projects/Contoso Board Template.potx", "pptx-python-pptx@", pptx_mod.PptxConverter, (".pptx",)),
        (KICKOFF_MSG, "msg-olefile@", msg_mod.MsgConverter, ()),
    ],
)
def test_a_stub_rendered_again_and_read_in_one_sync_is_one_change(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel: str,
    converter: str,
    cut: type[Any],
    made_by: tuple[str, ...],
) -> None:
    """B13 round 6 G7, G28: a ``no converter`` stub from an older rendering, whose name a converter claims
    now, is rewritten by the one-time stub re-render and then read into its page by the re-read in the same
    sync. Each write appended a change, so one page was counted twice: ``0a 2m`` in the commit subject, two
    ``- M`` lines in CHANGELOG and M=2 beside converted=1 in the run record. One page is one change."""
    if rel.endswith(".potx"):
        build_potx(local_source_dir / rel)
    else:
        (local_source_dir / rel).write_bytes(msg_bytes(plain="Renewal is in March.\n"))
    with monkeypatch.context() as old:  # a stub made before the converter claimed the name, and its banner
        old.setattr(cut, "extensions", made_by)
        old.setattr(publish_mod, "policy", _OldPolicy())
        assert run(sample_config).exit_code == 0
    assert _mirror_page(sample_config, rel)[0]["reason"].startswith("no converter for .")
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._STUB_RENDER_META, "")  # an install from before the stub rendering version
    m_lines = len(_changelog_lines(sample_config, "M"))
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    at = str(slug.mirror_rel_path(SID, rel))
    assert [(c.op, c.path) for c in report.changes] == [(ChangeOp.MODIFIED, at)]
    assert git(sample_config.docs_repo, "log", "-1", "--format=%s").strip() == f"sync: 0a 1m 0r 0d {SID}"
    assert len(_changelog_lines(sample_config, "M")) == m_lines + 1
    record = _run_record(sample_config)
    assert (record.get("M"), report.sources[0].converted) == (1, 1)
    fm, body = _mirror_page(sample_config, rel)
    assert (
        fm["status"] == "current"
        and fm["converter"].startswith(converter)
        and body.startswith(UNTRUSTED_BANNER)
    )
    assert run(sample_config).commit_sha is None


def test_a_stub_rendered_again_whose_read_fails_in_that_sync_is_one_change_and_rendered_once(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 6 G28: the re-render does not wait for the re-read the same sync makes. When that read
    fails, the stub still has the new rendering (one change) and the rendering is recorded as done, so a
    stub is never left on the old one."""
    rel = "projects/Contoso Board Template.potx"
    build_potx(local_source_dir / rel)
    with monkeypatch.context() as old:
        old.setattr(pptx_mod.PptxConverter, "extensions", (".pptx",))
        old.setattr(publish_mod, "policy", _OldPolicy())
        assert run(sample_config).exit_code == 0
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._STUB_RENDER_META, "")

    def broken(self: Any, src: Path, *, name: str) -> Any:
        raise RuntimeError("the deck cannot be opened")

    monkeypatch.setattr(pptx_mod.PptxConverter, "convert", broken)
    report = run(sample_config)
    assert report.exit_code == 0 and report.commit_sha is not None
    assert [(c.op, c.path) for c in report.changes] == [
        (ChangeOp.MODIFIED, str(slug.mirror_rel_path(SID, rel)))
    ]
    fm, body = _mirror_page(sample_config, rel)
    assert (fm["status"], fm["reason"]) == ("refused", "no converter for .potx") and body.startswith(
        UNTRUSTED_BANNER
    )
    with Manifest(sample_config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._STUB_RENDER_META) == str(publish_mod.STUB_RENDER)


@pytest.mark.parametrize("fault", ["the helper fails on it", "the converter breaks on it"])
def test_an_image_that_cannot_be_read_at_its_re_read_keeps_the_stub_it_has(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """An image mirrored as ``no converter`` was never read, so its re-read is the first look at its bytes.
    When that fails, the stub stays: nothing is published or committed, the source gets no error line
    naming the file, and the read counts against the file, as a document's does: after two cycles of it
    the file is given up.  It used to become a failed conversion, which no later re-read selects."""
    repo = sample_config.docs_repo
    _shade_png(local_source_dir / SITE_PLAN, 70)
    assert run(sample_config).exit_code == 0
    before, head = _mirror_bytes(sample_config, SITE_PLAN), git(repo, "rev-parse", "HEAD")
    assert b"no converter for .png" in before[SITE_PLAN]
    engine = shade_engine(tmp_path / "ocr-bin", {70: "fail" if fault.startswith("the helper") else ["Dock"]})
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    if fault.startswith("the converter"):

        def broken(self: Any, src: Path, *, name: str) -> Any:
            raise RuntimeError(f"cannot decode /Users/someone/Pictures/{name}")

        monkeypatch.setattr(image_mod.ImageConverter, "convert", broken)
    report = run(sample_config)
    [rep] = report.sources
    assert (report.exit_code, report.commit_sha, rep.errors, rep.converted) == (0, None, (), 0)
    kept = "1 file read again for what its converter has gained could not be converted; its page(s)"
    assert [a for a in rep.alarms if a.startswith(kept)] == ([] if fault.startswith("the helper") else [ANY])
    assert _mirror_bytes(sample_config, SITE_PLAN) == before
    assert git(repo, "rev-parse", "HEAD") == head and porcelain(repo) == ""
    row = _file_rows(sample_config)[SITE_PLAN]
    assert (row.state, row.state_reason) == (RowState.REFUSED, "no converter for .png")
    assert _reread_record(sample_config) == (False, []) and _reread_failed(sample_config) == {
        row.stable_id: 1
    }
    assert run(sample_config).commit_sha is None and _reread_record(sample_config) == (True, [row.stable_id])
    assert _mirror_bytes(sample_config, SITE_PLAN) == before
    fetched = _fetches(monkeypatch)
    assert run(sample_config).commit_sha is None and fetched == []


def test_under_a_label_rule_a_refused_image_is_not_read_and_without_the_rule_it_is(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An image can carry a label nothing here reads, so under a label rule it has no converter, engine or
    not: the stub it got before there was an engine stays, and the file is not read.  When the rule goes,
    the registry has a converter for it again, and the image is read like any file from before it."""
    picture(local_source_dir / SITE_PLAN, "Loading dock")
    assert run(config_with(tmp_path, local_source_dir)).exit_code == 0
    engine = _use_ocr(monkeypatch, tmp_path)
    labelled = config_with(tmp_path, local_source_dir, LABEL_RULE)
    fetched = _fetches(monkeypatch)
    assert run(labelled).exit_code == 0 and run(labelled).exit_code == 0
    assert SITE_PLAN not in fetched and not any(
        SITE_PLAN.endswith(Path(r[0]).name) for r in reads(engine.helper)
    )
    # B13 round 6 G29: with an engine the rule is why, and the page's reason says so
    assert _image_page(labelled, SITE_PLAN)[0]["reason"] == (
        "withheld by label rule: the label of a .png file cannot be read"
    )
    opened = config_with(tmp_path, local_source_dir)
    assert run(opened).exit_code == 0 and fetched.count(SITE_PLAN) == 1
    fm, body = _image_page(opened, SITE_PLAN)
    assert fm["status"] == "current" and body.rstrip().endswith("Loading dock")
    assert run(opened).commit_sha is None and fetched.count(SITE_PLAN) == 1


def test_a_re_read_that_fails_keeps_the_page_and_a_file_is_given_up_after_two_cycles_of_it(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A converter that breaks while files are read again costs no page: nothing is published, nothing is
    committed, and the rows keep their hashes and their verdict.  A fault that passes costs nothing else
    either: the next cycle reads the files again.  A file whose re-read fails in two cycles is given up for
    what this install has, so one that cannot be converted is not read every cycle.  Something new to look
    for starts over."""
    repo = sample_config.docs_repo
    other = "projects/Contoso gadget review.pdf"
    _commented(local_source_dir / REVIEW, "Contoso widget review")
    _commented(local_source_dir / other, "Contoso gadget review")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
    pages = _mirror_bytes(sample_config, REVIEW, other, PLAIN_PDF)
    rows, head = _file_rows(sample_config), git(repo, "rev-parse", "HEAD")
    fetched = _fetches(monkeypatch)
    real = pdf_mod.PdfConverter.convert
    broken_for = {Path(rel).name for rel in pages}

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if name in broken_for:
            raise RuntimeError(f"cannot open /Users/someone/Library/{name}")
        return real(self, src, name=name)

    monkeypatch.setattr(pdf_mod.PdfConverter, "convert", convert)
    report = run(sample_config)
    [rep] = report.sources
    assert (report.exit_code, report.commit_sha, rep.errors) == (0, None, ())
    assert rep.alarms == (
        "3 files read again for what their converter has gained could not be converted; their page(s) are "
        "kept as they were",
    )
    assert _mirror_bytes(sample_config, *pages) == pages
    assert git(repo, "rev-parse", "HEAD") == head and porcelain(repo) == ""
    after = _file_rows(sample_config)
    for rel in pages:
        was, now = rows[rel], after[rel]
        assert (now.state, now.state_reason, now.last_verdict) == (RowState.LIVE, None, Verdict.UNCHANGED)
        assert (now.content_sha256, now.canonical_sha256) == (was.content_sha256, was.canonical_sha256)
    assert _reread_record(sample_config) == (False, []) and sorted(fetched) == sorted(pages)
    assert _reread_failed(sample_config) == {after[rel].stable_id: 1 for rel in pages}
    # The fault passes for one of them.  The next cycle reads all three again: that one gains its comments,
    # and the two that failed in a second cycle are given up.
    broken_for.discard(Path(REVIEW).name)
    second = run(sample_config)
    assert second.commit_sha is not None and COMMENTS in _mirror_page(sample_config, REVIEW)[1]
    assert len(fetched) == 6 and _mirror_bytes(sample_config, other, PLAIN_PDF) == {
        rel: pages[rel] for rel in (other, PLAIN_PDF)
    }
    given_up = sorted(after[rel].stable_id for rel in (other, PLAIN_PDF))
    assert _reread_record(sample_config) == (True, given_up) and _reread_failed(sample_config) == {}
    # The converter works again.  The two were given up for what this install has: they are left alone.
    broken_for.clear()
    assert run(sample_config).commit_sha is None and len(fetched) == 6
    assert loop.next_step(sample_config).rule != 3
    # A new floor is something new to look for, so the files are read once more.
    monkeypatch.setattr(pdf_mod.PdfConverter, "outdated_key", "2.1.0<2.1.0, and one thing more")
    again = run(sample_config)
    assert again.commit_sha is not None and len(fetched) == 8
    assert COMMENTS in _mirror_page(sample_config, other)[1] and _reread_record(sample_config) == (True, [])
    assert run(sample_config).commit_sha is None and len(fetched) == 8


def test_the_build_digest_follows_the_installed_files_and_nothing_else(tmp_path: Path) -> None:
    """What names a build in a re-read's ``for`` moves with a packaged file's bytes or name, and not with
    its mtime or a compiled cache (16.39 N4)."""
    pkg = tmp_path / "pkg"
    (pkg / "sub").mkdir(parents=True)
    (pkg / "a.py").write_text("A = 1\n")
    (pkg / "sub" / "b.py").write_text("B = 2\n")

    def digest() -> str:
        cycle_mod._build_digest.cache_clear()
        return cycle_mod._build_digest(pkg)

    d0 = digest()
    assert len(d0) == 64
    os.utime(pkg / "a.py", (1, 1))
    assert digest() == d0
    (pkg / "__pycache__").mkdir()
    (pkg / "__pycache__" / "a.cpython-311.pyc").write_bytes(b"\x00compiled")
    assert digest() == d0
    (pkg / "sub" / "b.py").write_text("B = 3\n")
    d1 = digest()
    assert d1 != d0
    (pkg / "sub" / "b.py").rename(pkg / "sub" / "c.py")
    assert digest() not in {d0, d1}


def test_a_build_whose_folder_cannot_be_listed_still_has_a_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tree replaced under the process (an install during a sync) gives a digest and no error."""
    gone = tmp_path / "replaced"
    gone.mkdir()

    def rglob(self: Path, pattern: str) -> Any:
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(Path, "rglob", rglob)
    cycle_mod._build_digest.cache_clear()
    try:
        assert len(cycle_mod._build_digest(gone)) == 64
    finally:
        cycle_mod._build_digest.cache_clear()


@pytest.mark.parametrize("upgrade", ["build", "library"])
def test_a_file_given_up_is_read_again_by_another_build(
    sample_config: Config,
    local_source_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upgrade: str,
) -> None:
    """An install that changes no version, suffix, engine or floor still starts the re-read over: two
    files given up under one build are read again by the next, and only once (16.39 N4).  ``__version__``
    is the same in both, as it has been in every build.  A converter library's upgrade with no agentsync
    change does the same (§16.45 R100): the library here is one no PDF converter version names."""
    other = "projects/Contoso gadget review.pdf"
    _commented(local_source_dir / REVIEW, "Contoso widget review")
    _commented(local_source_dir / other, "Contoso gadget review")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
    pages = _mirror_bytes(sample_config, REVIEW, other, PLAIN_PDF)
    rows = _file_rows(sample_config)
    fetched = _fetches(monkeypatch)
    real = pdf_mod.PdfConverter.convert
    broken_for = {Path(rel).name for rel in pages}

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if name in broken_for:
            raise RuntimeError(f"cannot open /Users/someone/Library/{name}")
        return real(self, src, name=name)

    monkeypatch.setattr(pdf_mod.PdfConverter, "convert", convert)
    assert run(sample_config).exit_code == 0
    broken_for.discard(Path(REVIEW).name)
    assert run(sample_config).commit_sha is not None and len(fetched) == 6
    given_up = sorted(rows[rel].stable_id for rel in (other, PLAIN_PDF))
    assert _reread_record(sample_config) == (True, given_up)
    broken_for.clear()
    assert run(sample_config).commit_sha is None and len(fetched) == 6
    before = _run_record(sample_config)["reread_for"]
    if upgrade == "build":
        build = tmp_path / "another-build"
        build.mkdir()
        (build / "cycle.py").write_text("# another build\n")
        monkeypatch.setattr(cycle_mod, "_BUILD_ROOT", build, raising=False)
    else:
        installed = convert_common._dist_version
        monkeypatch.setattr(
            convert_common, "_dist_version", lambda dist: "99.0" if dist == "openpyxl" else installed(dist)
        )
    again = run(sample_config)
    assert again.commit_sha is not None and len(fetched) == 8
    assert COMMENTS in _mirror_page(sample_config, other)[1] and _reread_record(sample_config) == (True, [])
    assert _run_record(sample_config)["reread_for"] != before
    assert run(sample_config).commit_sha is None and len(fetched) == 8


def test_the_converter_libraries_in_the_re_read_digest_are_dependencies() -> None:
    """``_CONVERTER_DISTS`` names distributions pyproject.toml depends on, so none reads ``unknown``."""
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text("utf-8"))
    names = {re.split(r"[<>=\[ ]", dep, maxsplit=1)[0] for dep in project["project"]["dependencies"]}
    assert set(cycle_mod._CONVERTER_DISTS) <= names
    assert all(convert_common._dist_version(dist) != "unknown" for dist in cycle_mod._CONVERTER_DISTS)


def test_the_converter_libraries_docstring_names_lxml_as_left_out_c2655() -> None:
    """B13 round 44 C2655: the docstring defined ``_CONVERTER_DISTS`` as the distributions the converters
    read files with, which lxml is too (``content_types_tree``), though C2454 leaves it out on purpose so the
    capabilities digest does not move. The docstring says so, and the tuple is kept without it.

    B13 round 45 C2853 with C2857: ``, except lxml, whose installed versions are in ...`` gave ``whose`` lxml
    as its antecedent, the one distribution the digest leaves out. The exception is restrictive now and
    ``their`` is the distributions', the phrase ``except lxml`` kept."""
    import inspect  # noqa: PLC0415

    source = inspect.getsource(cycle_mod)
    doc = source.split("\n_CONVERTER_DISTS = ", 1)[1].split('"""', 2)[1]
    flat = " ".join(doc.split())
    assert "except lxml" in flat and "lxml is left out on purpose" in flat and "C2454" in flat, flat
    assert "lxml" not in cycle_mod._CONVERTER_DISTS
    assert "except lxml, whose" not in flat and "except lxml; their installed versions are in" in flat, flat


def test_three_failed_re_reads_in_a_row_end_the_re_reads_of_that_cycle(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What fails three files running is more likely the Mac than the files (a full disk, a converter that
    cannot start).  The cycle stops there, so a bad hour costs three files one of their attempts and the
    rest of the mirror nothing."""
    for n in range(5):
        _commented(local_source_dir / f"reviews/Contoso review {n}.pdf", f"Contoso review {n}")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0

    def broken(self: Any, src: Path, *, name: str) -> Any:
        raise RuntimeError("no space left on device")

    fetched = _fetches(monkeypatch)
    with monkeypatch.context() as fault:
        fault.setattr(pdf_mod.PdfConverter, "convert", broken)
        [rep] = run(sample_config).sources
    kept = "3 files read again for what their converter has gained could not be converted; their page(s)"
    assert len(fetched) == 3 and rep.errors == () and rep.alarms == (f"{kept} are kept as they were",)
    assert _reread_record(sample_config) == (False, []) and len(_reread_failed(sample_config)) == 3
    assert run(sample_config).commit_sha is not None and len(fetched) == 9, "the fault passed: all six"
    assert _reread_record(sample_config) == (True, [])


def test_a_re_read_downloads_nothing_reads_nothing_out_of_scope_and_waits_for_materialise(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three PDFs from before comments were kept.  One is online-only now, one is under a folder the config
    has since excluded, one is here.  Only the last is read again, on a walk that does not complete, and not
    by the ``materialise PATH`` run before it.  Once the person downloads the first, it is read too."""
    online_rel, excluded_rel = "projects/Contoso online review.pdf", "archive/Contoso old review.pdf"
    _commented(local_source_dir / REVIEW, "Contoso widget review")
    online = _commented(local_source_dir / online_rel, "Contoso online review")
    _commented(local_source_dir / excluded_rel, "Contoso old review")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
    with Manifest(sample_config.state_paths.db) as m:
        record = m.get_meta(cycle_mod._REREAD_META + SID)
    inos = {online.stat().st_ino}
    real = materialise.is_dataless

    def is_dataless(st: Any) -> bool:
        return st.st_ino in inos or real(st)

    monkeypatch.setattr(materialise, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "is_dataless", is_dataless)
    config = _incomplete(sample_config, "archive")
    fetched = _fetches(monkeypatch)
    named = run(config, materialise_paths=[local_source_dir / "README.txt"], budget_bytes=10_000_000)
    assert named.exit_code == 0 and fetched == ["README.txt"], "materialise reads the file it names"
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._REREAD_META + SID) == record, "and looks for nothing to read again"
    second = run(config)
    [rep] = second.sources
    assert not rep.enumeration_complete and sorted(fetched[1:]) == [REVIEW, PLAIN_PDF]
    assert (rep.deferred, rep.deferred_online_only, rep.materialised_bytes) == (0, 0, 0)
    assert COMMENTS in _mirror_page(config, REVIEW)[1] and COMMENTS not in _mirror_page(config, online_rel)[1]
    rows = _file_rows(config)
    assert rows[online_rel].state is RowState.DATALESS and rows[online_rel].last_verdict is Verdict.DATALESS
    assert (rows[excluded_rel].state, rows[excluded_rel].state_reason) == (
        RowState.TOMBSTONE,
        "retired:scope-change",
    )
    step = loop.next_step(config)
    assert step.rule != 3 and not any("online-only" in line for line in step.lines()), step.lines()
    assert _reread_record(config) == (True, []), "a file that is not on this Mac is not waited for"
    assert run(config).commit_sha is None and len(fetched) == 3
    # The person downloads it (Finder's Download Now changes the inode's flags, so its change time).  The
    # walk sees the row move and the work queue reads the file as it reads any touched file.  It finds the
    # bytes its page was made from and a page from before comments, and converts it there and then.
    inos.clear()
    online.chmod(0o600)
    assert run(config).commit_sha is not None and fetched[3:] == [online_rel]
    assert COMMENTS in _mirror_page(config, online_rel)[1] and _reread_record(config) == (True, [])
    assert run(config).commit_sha is None and len(fetched) == 4


def test_a_file_evicted_after_the_walk_listed_it_is_not_downloaded_for_a_re_read(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The walk lists a file as on this Mac and the provider evicts it before it is read.  The work queue
    would download it within the byte budget; a re-read never does.  The row is not deferred, the loop has
    nothing to wait for, and the file is not remembered as tried: it is asked about again."""
    review = _commented(local_source_dir / REVIEW, "Contoso widget review")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
    before = _mirror_bytes(sample_config, REVIEW)
    evicted, real = review.stat().st_ino, materialise.is_dataless
    monkeypatch.setattr(materialise, "is_dataless", lambda st: st.st_ino == evicted or real(st))
    report = run(sample_config, budget_bytes=10_000_000)
    [rep] = report.sources
    assert (rep.deferred, rep.deferred_online_only, rep.materialised_bytes, rep.errors) == (0, 0, 0, ())
    assert _mirror_bytes(sample_config, REVIEW) == before
    row = _file_rows(sample_config)[REVIEW]
    assert (row.state, row.state_reason, row.last_verdict) == (RowState.LIVE, None, Verdict.UNCHANGED)
    assert _reread_record(sample_config) == (False, []) and loop.next_step(sample_config).rule != 3
    monkeypatch.setattr(materialise, "is_dataless", real)  # on this Mac again
    assert run(sample_config).commit_sha is not None and COMMENTS in _mirror_page(sample_config, REVIEW)[1]


def test_a_file_that_cannot_be_read_again_is_asked_about_later_and_no_log_line_names_it(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The file was readable when it was converted and is not now.  Its page stays, the row keeps its
    verdict (it is no pending work), and nothing is counted against the file: it never reached a converter,
    and the fault may pass (a permission, a provider that timed out).  A later cycle asks again.  What the
    cycle says about re-reads at INFO is its one line, and no line at any level holds a name or a path."""
    _commented(local_source_dir / REVIEW, "Contoso widget review")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
    before = _mirror_bytes(sample_config, REVIEW)
    real = LocalArm.fetch
    asked: list[str] = []
    unreadable = {REVIEW}

    def fetch(self: Any, item: Any, dest: Path, budget: Any) -> Any:
        asked.append(item.rel_path)
        if item.rel_path in unreadable:
            raise PermissionError(13, "Permission denied", f"/Users/someone/source/{item.rel_path}")
        return real(self, item, dest, budget)

    monkeypatch.setattr(LocalArm, "fetch", fetch)
    caplog.set_level(logging.DEBUG, logger="agentsync.cycle")
    report = run(sample_config)
    [rep] = report.sources
    assert (report.exit_code, rep.errors, rep.alarms) == (0, (), ()) and sorted(asked) == [REVIEW, PLAIN_PDF]
    assert _mirror_bytes(sample_config, REVIEW) == before
    row = _file_rows(sample_config)[REVIEW]
    assert (row.state, row.last_verdict) == (RowState.LIVE, Verdict.UNCHANGED)
    assert _reread_record(sample_config) == (False, []) and _reread_failed(sample_config) == {}
    assert loop.next_step(sample_config).rule != 3
    said = [r for r in caplog.records if r.name == "agentsync.cycle" and "read again" in r.getMessage()]
    assert [r.getMessage() for r in said if r.levelno >= logging.INFO] == [
        "1 file(s) converted before a capability this install has were read again; 0 of them could not be "
        "converted and keep the page they had"
    ]
    assert [r.getMessage() for r in said if r.levelno < logging.INFO] == [
        "a file could not be read again (PermissionError); its page is as it was"
    ]
    assert run(sample_config).commit_sha is None and asked.count(REVIEW) == 2, "asked about again"
    unreadable.clear()
    assert run(sample_config).commit_sha is not None and COMMENTS in _mirror_page(sample_config, REVIEW)[1]
    assert _reread_record(sample_config) == (True, []) and asked.count(REVIEW) == 3
    assert run(sample_config).commit_sha is None and asked.count(REVIEW) == 3


def test_an_error_while_a_file_is_read_again_does_not_fail_the_source(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Something other than the conversion goes wrong while a file is read again (here: its page cannot be
    written).  The source has synced and stays synced: its removals still run, the report carries one
    line with no name in it, and the cycle exits 0.  The read counts against the file, and as pending work
    the next pass checks its page against the manifest; the files behind it are read by that pass."""
    _commented(local_source_dir / REVIEW, "Contoso widget review")
    doomed = "projects/sample.md"
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0 and run(sample_config).commit_sha is None
    (local_source_dir / doomed).unlink()  # absent from the next two passes: the second removes it
    real = cycle_mod._Cycle._after_fetch
    read: list[str] = []

    def after_fetch(self: Any, src: Any, row: Any, fetched: Any, acc: Any, *, reread: bool = False) -> Any:
        if reread:
            read.append(row.rel_path)
            if len(read) == 1:
                raise OSError(28, "No space left on device", f"/Users/someone/docs/{row.rel_path}")
        return real(self, src, row, fetched, acc, reread=reread)

    monkeypatch.setattr(cycle_mod._Cycle, "_after_fetch", after_fetch)
    first = run(sample_config)
    [rep] = first.sources
    assert first.exit_code == 0 and rep.errors == ("reading files again stopped: OSError",)
    assert any("1 file absent from this complete pass" in a for a in rep.alarms), rep.alarms
    (stopped,) = read
    row = _file_rows(sample_config)[stopped]
    assert row.last_verdict is Verdict.MAYBE_CHANGED and _reread_record(sample_config) == (False, [])
    assert _reread_failed(sample_config) == {row.stable_id: 1}, "one of its two attempts"
    # The next pass's work reads it, finds its page whole, and reads it again there for what it lacks; the
    # file behind it is read once that pass has listed it.
    second = run(sample_config)
    [rep] = second.sources
    (other,) = {REVIEW, PLAIN_PDF} - {stopped}
    assert second.exit_code == 0 and rep.errors == () and sorted(read) == sorted([stopped, stopped, other])
    assert _file_rows(sample_config)[stopped].last_verdict in (Verdict.UNCHANGED, Verdict.OUTPUT_UNCHANGED)
    assert COMMENTS in _mirror_page(sample_config, REVIEW)[1]
    assert _file_rows(sample_config)[doomed].state is RowState.TOMBSTONE
    assert _reread_record(sample_config) == (True, []) and _reread_failed(sample_config) == {}
    assert run(sample_config).exit_code == 0 and len(read) == 3


def test_a_re_read_leaves_the_deletion_breaker_and_its_held_files_as_they_were(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Files absent from a complete listing are deletion candidates, held while the breaker is tripped.
    They are not read again and not tried, the breaker counts what it counted, and nothing is removed; the
    files the pass did list are read again all the same."""
    config = config_with(
        tmp_path, local_source_dir, "\n[breaker]\nfraction = 0.2\nfloor = 2\nhold_days = 7\n"
    )
    _commented(local_source_dir / REVIEW, "Contoso widget review")
    victims = [f"reviews/Contoso review {n}.pdf" for n in range(6)]
    for n, rel in enumerate(victims):
        _commented(local_source_dir / rel, f"Contoso review {n}")
    with _before_comments(monkeypatch):
        assert run(config).commit_sha is not None
    for rel in victims:
        (local_source_dir / rel).unlink()
    fetched = _fetches(monkeypatch)
    report = run(config)
    rep = source_report(report)
    assert rep.breaker_tripped and any("breaker TRIPPED: 6 absent files held" in a for a in rep.alarms)
    assert sorted(fetched) == [REVIEW, PLAIN_PDF]
    assert [c.path for c in report.changes] == [slug.mirror_rel_path(SID, REVIEW)]
    rows = _file_rows(config)
    assert all(rows[rel].state is RowState.LIVE for rel in victims)
    assert all(
        page(config.docs_repo, slug.mirror_rel_path(SID, rel))[0]["status"] == "current" for rel in victims
    )
    with Manifest(config.state_paths.db) as m:
        srow = m.get_source(SID)
        assert (
            srow is not None
            and srow.breaker_candidates == 6
            and m.breaker_active(SID, "2026-09-29T12:00:00Z")
        )
    assert _reread_record(config) == (False, []), "the held files may come back: the look stays open"
    held = run(config)
    assert source_report(held).breaker_tripped and held.changes == () and len(fetched) == 2
    assert all(_file_rows(config)[rel].state is RowState.LIVE for rel in victims)


def test_a_file_an_incomplete_pass_did_not_list_is_not_read_again(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An incomplete pass holds deletions: a file it did not list is unknown, never gone.  It is not read
    again either (there may be nothing to read), and the files the pass did list are."""
    absent_rel = "projects/Contoso absent review.pdf"
    absent = _commented(local_source_dir / absent_rel, "Contoso absent review")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
    absent.unlink()
    config = _incomplete(sample_config)
    fetched = _fetches(monkeypatch)
    report = run(config)
    [rep] = report.sources
    assert not rep.enumeration_complete and not rep.breaker_tripped and fetched == [PLAIN_PDF]
    assert report.changes == () and report.commit_sha is None, "read again, the same page: nothing to commit"
    assert _file_rows(config)[absent_rel].state is RowState.LIVE
    assert _mirror_page(config, absent_rel)[0]["status"] == "current"
    assert _reread_record(config) == (False, []), "it may be listed again: the look stays open"
    assert run(config).commit_sha is None and fetched == [PLAIN_PDF]


def test_a_file_the_engine_fails_on_twice_is_given_up_and_an_engine_that_comes_back_reads_what_is_new(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OCR never fails a document: a PDF the engine fails on keeps the page it has without OCR, under the
    version without OCR.  That version is what a re-read looks for, so the file is given up after the
    second cycle in which the engine fails on it, and is not read every cycle.  An engine that goes away
    and comes back reads the file converted meanwhile, and neither the one it read before nor the one it
    failed on."""
    scans = local_source_dir / "scans"
    scans.mkdir()

    def scan(name: str, shade: int) -> str:
        pages = [([f"{name}: the cover page has a text layer of its own"], []), ([], [page_picture(shade)])]
        build_picture_pdf(scans / f"Contoso {name}.pdf", pages)
        return f"scans/Contoso {name}.pdf"

    good, bad = scan("good scan", 91), scan("bad scan", 95)
    assert run(sample_config).exit_code == 0
    said = {91: ["Signed in Rotterdam"], 93: ["Counted in Antwerp"], 95: "fail"}
    engine = shade_engine(tmp_path / "ocr-bin", said)
    found: list[Any] = [engine]
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(found[0]))
    fetched = _fetches(monkeypatch)
    unread = _mirror_bytes(sample_config, bad)
    second = run(sample_config)
    assert second.exit_code == 0 and second.sources[0].errors == () and second.sources[0].alarms == ()
    assert _mirror_page(sample_config, good)[1].rstrip().endswith("Signed in Rotterdam")
    assert _mirror_bytes(sample_config, bad) == unread and b"ocr" not in unread[bad]
    bad_id = _file_rows(sample_config)[bad].stable_id
    assert _reread_record(sample_config) == (False, []) and _reread_failed(sample_config) == {bad_id: 1}
    # The helper reads the blank image, so the failure is the file's.  A second cycle of it gives it up.
    assert run(sample_config).commit_sha is None and _reread_record(sample_config) == (True, [bad_id])
    runs = len(calls(engine.helper))
    assert run(sample_config).commit_sha is None and len(calls(engine.helper)) == runs
    assert (fetched.count(good), fetched.count(bad)) == (1, 2)
    # The engine goes away.  A scan mirrored meanwhile is converted as on a Mac without one.
    found[0] = None
    late = scan("late scan", 93)
    assert (
        run(sample_config).exit_code == 0 and "ocr" not in _mirror_page(sample_config, late)[0]["converter"]
    )
    assert run(sample_config).commit_sha is None and len(calls(engine.helper)) == runs
    # It comes back: the late scan is read again, the other two are not.
    found[0] = engine
    assert run(sample_config).commit_sha is not None
    assert _mirror_page(sample_config, late)[1].rstrip().endswith("Counted in Antwerp")
    assert (fetched.count(good), fetched.count(bad), fetched.count(late)) == (1, 2, 2)
    assert _mirror_bytes(sample_config, bad) == unread and _reread_record(sample_config) == (True, [bad_id])
    assert run(sample_config).commit_sha is None and fetched.count(late) == 2
    # A new scan the engine fails on is converted without OCR.  That leaves a file to read again, so the
    # two cycles after read it once more each, and then it is given up too.
    worse = scan("worse scan", 95)
    assert run(sample_config).exit_code == 0 and fetched.count(worse) == 1
    assert "ocr" not in _mirror_page(sample_config, worse)[0]["converter"]
    assert _reread_record(sample_config) == (False, [bad_id])
    assert run(sample_config).commit_sha is None and fetched.count(worse) == 2
    assert _reread_record(sample_config) == (False, [bad_id])
    assert run(sample_config).commit_sha is None and fetched.count(worse) == 3
    worse_id = _file_rows(sample_config)[worse].stable_id
    assert _reread_record(sample_config) == (True, sorted([bad_id, worse_id]))
    assert run(sample_config).commit_sha is None and fetched.count(worse) == 3


def test_a_page_from_an_older_emitter_the_engine_fails_on_is_read_again_by_the_next_cycle(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan mirrored by emitter 2.0.0 is read again by an engine that fails on it.  What the read leaves
    is this emitter's page without OCR, a version the cycle's targets did not name when it started: the
    file is still left, the next cycle reads it once more, and then it is given up (16.39 N3)."""
    (local_source_dir / "scans").mkdir()
    bad = "scans/Contoso bad scan.pdf"
    build_picture_pdf(local_source_dir / bad, [(["Contoso bad scan: cover"], []), ([], [page_picture(95)])])
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
    engine = shade_engine(tmp_path / "ocr-bin", {95: "fail"})
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    fetched = _fetches(monkeypatch)
    assert run(sample_config).exit_code == 0 and fetched.count(bad) == 1
    bad_id = _file_rows(sample_config)[bad].stable_id
    assert _reread_record(sample_config) == (False, []) and _reread_failed(sample_config) == {bad_id: 1}
    assert _reread_notes(sample_config) == [_sync_again(1)]
    assert run(sample_config).commit_sha is None and fetched.count(bad) == 2
    assert _reread_record(sample_config) == (True, [bad_id]) and _reread_failed(sample_config) == {}
    assert run(sample_config).commit_sha is None and fetched.count(bad) == 2


def test_a_field_build_image_the_engine_fails_on_once_gets_its_text_back_in_the_next_cycle(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An image page of the field build (emitter 1.0.0) is read again, and the engine fails on it: the image
    gets the ``no converter`` stub a Mac without an engine gives it, a version the targets the cycle took
    before the read did not name.  The file is still left, so the next cycle, whose engine works, reads it
    once more and its page has the picture's text again (16.39 N3)."""
    _shade_png(local_source_dir / SITE_PLAN, 70)
    good = shade_engine(tmp_path / "ocr-good", {70: ["Loading dock"]})
    found: list[Any] = [good]
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(found[0]))
    with monkeypatch.context() as field:
        field.setattr(image_mod, "_EMITTER_VERSION", "1.0.0")
        assert run(sample_config).exit_code == 0
    found[0] = shade_engine(tmp_path / "ocr-bad", {70: "fail"})
    fetched = _fetches(monkeypatch)
    assert run(sample_config).exit_code == 0 and fetched.count(SITE_PLAN) == 1
    assert _mirror_page(sample_config, SITE_PLAN)[0]["status"] == "refused"
    plan_id = _file_rows(sample_config)[SITE_PLAN].stable_id
    assert _reread_record(sample_config) == (False, []) and _reread_failed(sample_config) == {plan_id: 1}
    found[0] = good
    assert run(sample_config).commit_sha is not None and fetched.count(SITE_PLAN) == 2
    assert "Loading dock" in _mirror_page(sample_config, SITE_PLAN)[1]
    assert _reread_record(sample_config) == (True, []) and _reread_failed(sample_config) == {}
    assert run(sample_config).commit_sha is None and fetched.count(SITE_PLAN) == 2


def test_re_reads_stop_at_their_time_and_go_on_in_the_next_cycle_past_a_file_that_fails(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Six PDFs to read again, each read 'taking' 25 s of a cycle's 60: three a cycle.  One of them fails
    every time it is converted.  It costs its two reads and holds nobody up: the other five are read once
    each, and after three cycles nothing is left.  A cycle says what it did in one line, a count, with no
    name in it."""
    reviews = [f"reviews/Contoso review {n}.pdf" for n in range(5)]
    for n, rel in enumerate(reviews):
        _commented(local_source_dir / rel, f"Contoso review {n}")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
    stuck = _mirror_bytes(sample_config, reviews[0])
    real = pdf_mod.PdfConverter.convert

    def convert(self: Any, src: Path, *, name: str) -> Any:
        if name == "Contoso review 0.pdf":
            raise RuntimeError("this file breaks the converter")
        return real(self, src, name=name)

    monkeypatch.setattr(pdf_mod.PdfConverter, "convert", convert)
    ticks = itertools.count(0.0, 25.0)
    monkeypatch.setattr(cycle_mod, "_reread_clock", lambda: next(ticks))
    monkeypatch.setattr(cycle_mod, "_REREAD_BUDGET_S", 60.0)
    monkeypatch.setattr(cycle_mod, "_REREAD_BATCH", 2)
    fetched = _fetches(monkeypatch)
    caplog.set_level(logging.INFO, logger="agentsync.cycle")
    first = run(sample_config)
    assert first.exit_code == 0 and len(fetched) == 3 and not _reread_record(sample_config)[0]
    record = _run_record(sample_config)
    assert record["reread_left"] == 3 + record.get("reread_kept", 0), "six, less the ones that were read"
    assert _reread_notes(sample_config) == [_sync_again(record["reread_left"])]
    assert run(sample_config).exit_code == 0 and len(fetched) == 6
    assert run(sample_config).exit_code == 0 and len(fetched) == 7
    assert "reread_left" not in _run_record(sample_config) and _reread_notes(sample_config) == []
    assert sorted(fetched) == sorted([*reviews, reviews[0], PLAIN_PDF]), "each once, the one that fails twice"
    stuck_id = _file_rows(sample_config)[reviews[0]].stable_id
    assert _reread_record(sample_config) == (True, [stuck_id])
    assert _mirror_bytes(sample_config, reviews[0]) == stuck
    assert all(COMMENTS in _mirror_page(sample_config, rel)[1] for rel in reviews[1:])
    assert run(sample_config).commit_sha is None and len(fetched) == 7
    said = [
        r.getMessage()
        for r in caplog.records
        if r.name == "agentsync.cycle" and "read again" in r.getMessage()
    ]
    line = re.compile(
        r"(\d) file\(s\) converted before a capability this install has were read again; "
        r"(\d) of them could not be converted and keep the page they had"
    )
    counts = [tuple(map(int, found.groups())) for found in map(line.fullmatch, said) if found]
    assert len(counts) == len(said) == 3 and [read for read, _kept in counts] == [3, 3, 1]
    assert sum(kept for _read, kept in counts) == 2
    assert "Contoso" not in "".join(said) and "sample" not in "".join(said)


def test_a_file_given_up_is_read_again_once_its_bytes_have_changed(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a file's re-reads did says nothing about other bytes.  A scan the engine failed on twice is
    given up; then the file is rewritten in place (the same stable id) with a page the engine can read, in
    a cycle whose OCR time is used, so it is converted without OCR.  The id used to stay among the tried,
    and the same cycle stored ``done`` again: the page never got its text.  The work queue's conversion
    takes the id out, and the next cycle reads the file."""
    rel = "scans/Contoso supply agreement.pdf"
    cover = ["The cover page has a text layer of its own"]
    (local_source_dir / "scans").mkdir()
    build_picture_pdf(local_source_dir / rel, [(cover, []), ([], [page_picture(95)])])
    assert run(sample_config).exit_code == 0
    engine = shade_engine(tmp_path / "ocr-bin", {91: ["Signed in Rotterdam"], 95: "fail"})
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    assert run(sample_config).exit_code == 0 and run(sample_config).exit_code == 0
    stable = _file_rows(sample_config)[rel].stable_id
    assert _reread_record(sample_config) == (True, [stable])
    build_picture_pdf(local_source_dir / rel, [(cover, []), ([], [page_picture(91)])])
    with monkeypatch.context() as spent:
        spent.setattr(cycle_mod, "_OCR_BUDGET_S", 0.0)
        assert run(sample_config).exit_code == 0
    assert _file_rows(sample_config)[rel].stable_id == stable, "rewritten in place"
    assert "ocr" not in _mirror_page(sample_config, rel)[0]["converter"]
    assert _reread_record(sample_config) == (False, []) and _reread_failed(sample_config) == {}
    assert run(sample_config).commit_sha is not None and _reread_record(sample_config) == (True, [])
    assert _mirror_page(sample_config, rel)[1].rstrip().endswith("Signed in Rotterdam")


def test_a_file_the_walk_calls_maybe_changed_in_every_pass_is_read_again_by_the_work_queue(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A volume that reports no generation count: every pass calls every file maybe-changed, so the work
    queue reads each one every cycle and no pass ever lists one unchanged.  Such a file was never read
    again, and its source's record stayed open for ever.  The queue has the file in hand, with the bytes
    its page was made from: it converts it there."""
    real = al._file_attrs
    monkeypatch.setattr(al, "_file_attrs", lambda path: dataclasses.replace(real(path), gen_count=None))
    _commented(local_source_dir / REVIEW, "Contoso widget review")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
        assert run(sample_config).commit_sha is None
    assert COMMENTS not in _mirror_page(sample_config, REVIEW)[1]
    plain = _mirror_bytes(sample_config, PLAIN_PDF)
    fetched = _fetches(monkeypatch)
    second = run(sample_config)
    [rep] = second.sources
    assert second.commit_sha is not None and fetched.count(REVIEW) == 1, "read once, by the queue itself"
    assert rep.converted == 0 and rep.errors == (), "the same bytes are no new conversion"
    assert COMMENTS in _mirror_page(sample_config, REVIEW)[1]
    assert _mirror_bytes(sample_config, PLAIN_PDF) == plain, "no comment in it: its page is as it was"
    assert _file_rows(sample_config)[PLAIN_PDF].last_verdict is Verdict.OUTPUT_UNCHANGED
    assert _reread_record(sample_config) == (True, [])
    for query in ("produced_by", "reread_candidates", "reread_left", "reread_count"):
        monkeypatch.setattr(Manifest, query, crash)
    assert run(sample_config).commit_sha is None, "nothing is left, and no cycle looks"


def test_a_cycle_that_died_while_a_file_was_read_again_counts_against_that_file(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-read that hangs or crashes the process (a page PDFium cannot render, the launcher's watchdog)
    takes the manifest transaction with it, so nothing in it can remember the file, and every later cycle
    would start with the same one.  Before a file is read the record says so, in a write committed on its
    own; a cycle that finds such a mark counts one failed read.  Two of them give the file up, and the
    files behind it are read."""
    _commented(local_source_dir / REVIEW, "Contoso widget review")
    with _before_comments(monkeypatch):
        assert run(sample_config).exit_code == 0
    key, review_id = cycle_mod._REREAD_META + SID, _file_rows(sample_config)[REVIEW].stable_id
    real = cycle_mod._Cycle._reread
    marks: list[tuple[str, object]] = []

    def reread(self: Any, src: Any, arm: Any, row: Any, acc: Any) -> Any:
        with Manifest(sample_config.state_paths.db) as other:  # what a new process would find on disk
            marks.append((row.stable_id, json.loads(other.get_meta(key) or "[{}]")[0].get("reading")))
        return real(self, src, arm, row, acc)

    monkeypatch.setattr(cycle_mod._Cycle, "_reread", reread)
    assert run(sample_config).commit_sha is not None and len(marks) == 2
    assert all(reading == stable for stable, reading in marks), "committed before the read starts"
    with Manifest(sample_config.state_paths.db) as m:
        done = json.loads(m.get_meta(key) or "")
        assert "reading" not in done[0] and done[0]["done"] is True
        # What two cycles that died in the read of one file leave: the mark of the second, the count of
        # the first.  (The files are outdated again: the capabilities are what the record is for.)
        left = [
            {
                "done": False,
                "for": done[0]["for"],
                "tried": [],
                "failed": {review_id: 1},
                "reading": review_id,
            }
        ]
        m.set_meta(key, json.dumps(left, sort_keys=True))
    monkeypatch.setattr(pdf_mod.PdfConverter, "outdated", lambda self, produced, reason=None: True)
    del marks[:]
    fetched = _fetches(monkeypatch)
    assert run(sample_config).exit_code == 0
    assert REVIEW not in fetched and fetched == [PLAIN_PDF], "given up; the file behind it is read"
    assert [stable for stable, _reading in marks] != [review_id]


def test_a_file_a_materialise_run_converted_without_ocr_is_read_again_by_the_next_sync(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``materialise PATH`` run reads nothing again, and it can still leave a file to read again: the
    file it names, converted after the cycle's OCR time was used.  The source's record says so in that
    run, so the next sync looks although the run before it had found nothing left."""
    engine = shade_engine(tmp_path / "ocr-bin", {91: ["Signed in Rotterdam"], 93: ["Counted in Antwerp"]})
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    rel = "scans/Contoso supply agreement.pdf"
    cover = ["The cover page has a text layer of its own"]
    (local_source_dir / "scans").mkdir()
    build_picture_pdf(local_source_dir / rel, [(cover, []), ([], [page_picture(91)])])
    assert run(sample_config).exit_code == 0 and _reread_record(sample_config) == (True, [])
    assert _mirror_page(sample_config, rel)[1].rstrip().endswith("Signed in Rotterdam")
    build_picture_pdf(local_source_dir / rel, [(cover, []), ([], [page_picture(93)])])
    with monkeypatch.context() as spent:
        spent.setattr(cycle_mod, "_OCR_BUDGET_S", 0.0)
        named = run(sample_config, materialise_paths=[local_source_dir / rel], budget_bytes=10_000_000)
    fm, body = _mirror_page(sample_config, rel)
    assert named.exit_code == 0 and "ocr" not in fm["converter"] and "Antwerp" not in body
    assert _reread_record(sample_config) == (False, [])
    assert run(sample_config).commit_sha is not None and _reread_record(sample_config) == (True, [])
    assert _mirror_page(sample_config, rel)[1].rstrip().endswith("Counted in Antwerp")
    assert run(sample_config).commit_sha is None


def test_a_converter_that_cannot_run_costs_its_files_neither_a_page_nor_their_one_re_read(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pandoc cannot be run in the cycle that would read the Word files again.  That is no failure of those
    files: they are not read, their pages stay, and they are not remembered as tried, so the cycle in which
    pandoc runs again reads them.  The files of the other converters are read meanwhile."""
    assert run(sample_config).exit_code == 0
    words = ["projects/sample.docx", KICKOFF]
    before = _mirror_bytes(sample_config, *words)
    _use_ocr(monkeypatch, tmp_path)
    fetched = _fetches(monkeypatch)

    def missing(self: Any) -> str:
        raise ConversionError("cannot run pandoc: [Errno 2] No such file or directory")

    with monkeypatch.context() as fault:
        fault.setattr(pandoc_mod._PandocRunner, "version", missing)
        report = run(sample_config)
    [rep] = report.sources
    assert (report.exit_code, rep.errors, rep.alarms) == (0, (), ())
    assert sorted(fetched) == [PLAIN_PDF, "projects/sample.pptx"]
    assert _mirror_bytes(sample_config, *words) == before and _reread_record(sample_config) == (False, [])
    assert run(sample_config).exit_code == 0 and sorted(fetched[2:]) == sorted(words)
    assert _mirror_bytes(sample_config, *words) == before, "no picture in them: the pages stay as they are"
    assert _reread_record(sample_config) == (True, [])
    assert run(sample_config).commit_sha is None and len(fetched) == 4


def test_the_loop_says_sync_again_while_a_sync_reads_more_of_what_is_left_and_not_after_one_read_none(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each run records how many files its re-read left, and ``sync`` prints that as a note.  The note
    says "sync again" while the last sync read some of them.  With pandoc missing the two Word files are
    never read: the first such sync still read the others, the second read nothing, and from then the note
    no longer says "sync again", so an agent told to follow that note stops.  The setup prompt is."""
    assert run(sample_config).exit_code == 0
    assert "reread_left" not in _run_record(sample_config) and _reread_notes(sample_config) == []
    _use_ocr(monkeypatch, tmp_path)

    def missing(self: Any) -> str:
        raise ConversionError("cannot run pandoc: [Errno 2] No such file or directory")

    with monkeypatch.context() as fault:
        fault.setattr(pandoc_mod._PandocRunner, "version", missing)
        assert run(sample_config).exit_code == 0
        record = _run_record(sample_config)
        assert (record["reread"], record["reread_left"]) == (2, 2), "the PDF and the deck; two Word files"
        assert _reread_notes(sample_config) == [_sync_again(2)]
        assert run(sample_config).exit_code == 0
        record = _run_record(sample_config)
        assert "reread" not in record and record["reread_left"] == 2
        assert _reread_notes(sample_config) == [
            f"2 files in {SID} wait to be read again, and the last sync read none of them (a converter or "
            "on-device OCR that cannot run, or a folder that could not be listed): another sync does not "
            "clear it; it does not block the next step"
        ]
    assert run(sample_config).exit_code == 0, "pandoc runs again: whichever sync comes next reads them"
    record = _run_record(sample_config)
    assert record["reread"] == 2 and "reread_left" not in record and _reread_notes(sample_config) == []
    assert all(isinstance(value, int) for value in record.values())


def test_downloads_that_take_the_ocr_time_end_the_sync_again_note_and_a_sync_without_them_reads_on(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder of scans that are still online-only.  Each sync downloads two: the first uses up the
    cycle's OCR time, the second is converted without OCR and joins the files to read again, and the
    re-read never starts.  The note said "sync again: N file(s)" with a larger N after every such sync,
    and the setup prompt ran twelve more of them.  It now says the downloads took the time, and does not
    say "sync again".  A sync that downloads nothing (``--materialise-budget 0``, what the setup prompt
    runs before its report) has the OCR time for them: the count falls, the note says "sync again" while
    it does, and it ends."""
    assert run(sample_config).exit_code == 0
    engine = shade_engine(tmp_path / "ocr-bin", {90 + n: [f"Delivery note {n}"] for n in range(8)})
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(engine))
    assert run(sample_config).exit_code == 0 and _reread_notes(sample_config) == [], "the samples: read"
    (local_source_dir / "scans").mkdir()
    cover = (["The cover page has a text layer of its own"], [])
    scans = [
        build_picture_pdf(
            local_source_dir / "scans" / f"Contoso scan {n}.pdf", [cover, ([], [page_picture(90 + n)])]
        )
        for n in range(8)
    ]
    online = {scan.stat().st_ino for scan in scans}
    real_dataless, real_materialise = materialise.is_dataless, al.materialise

    def is_dataless(st: Any) -> bool:  # mocked SF_DATALESS: no File Provider in a test
        return st.st_ino in online or real_dataless(st)

    def download(src: Path, dest: Path, budget: Any) -> Any:
        result = real_materialise(src, dest, budget)
        online.discard(src.stat().st_ino)  # a file that was read is on this Mac from now on
        return result

    monkeypatch.setattr(materialise, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "materialise", download)
    monkeypatch.setattr(cycle_mod, "_OCR_BUDGET_S", 1e-9)  # the first scanned page of a sync uses it up
    two = 2 * scans[0].stat().st_size

    def sync(budget: int) -> tuple[int | None, int | None, list[str]]:
        """One sync with this download budget: (files read again, files left, the loop's notes)."""
        assert run(sample_config, budget_bytes=budget).exit_code == 0
        record = _run_record(sample_config)
        assert record["ocr_over"] == 1
        return record.get("reread"), record.get("reread_left"), _reread_notes(sample_config)

    crowded = (
        "{n} files in local-fixture wait to be read again, and the last sync read none of them: new and "
        "changed files took its OCR time, more files joined, and more downloads wait. They are read once a "
        "sync has OCR time left; it does not block the next step"
    )
    # B13 round 15 S65: one file's note by its count
    crowded_one = (
        "1 file in local-fixture waits to be read again, and the last sync did not read it: new and "
        "changed files took its OCR time, more files joined, and more downloads wait. It is read once a "
        "sync has OCR time left; it does not block the next step"
    )
    # A file downloaded in a sync is counted from the next one, whose listing finds it on this Mac.
    assert sync(two) == (None, None, [])
    assert sync(two) == (None, 1, [crowded_one])
    assert sync(two) == (None, 2, [crowded.format(n=2)]), "two more scans are still online-only"
    assert len(online) == 2 and "sync again" not in crowded
    # No download: each sync reads one scan again before its OCR time is used, and the count falls.
    assert sync(0) == (1, 2, [_sync_again(2)]), "three were left: the one the third sync converted is counted"
    assert sync(0) == (1, 1, [_sync_again(1)])
    assert sync(0) == (1, None, [])
    assert len(online) == 2, "nothing was downloaded for it"
    assert run(sample_config, budget_bytes=0).commit_sha is None and _reread_notes(sample_config) == []


def test_a_sync_whose_listing_macos_holds_does_not_leave_the_sync_again_note_standing(
    sample_config: Config, local_source_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync read some files again and left two.  Then a macOS privacy prompt holds the folder's listing:
    each sync waits out the listing's time limit and never gets to the re-read, so its run record says
    nothing about one.  The note went by the last run that did, and "sync again: 2 file(s)" stood through
    every held sync.  It now goes by the source's newest pass, and says another sync does not clear it.
    Once the listing is back, the next sync reads the files and the note is gone."""
    assert run(sample_config).exit_code == 0
    _use_ocr(monkeypatch, tmp_path)

    def missing(self: Any) -> str:
        raise ConversionError("cannot run pandoc: [Errno 2] No such file or directory")

    with monkeypatch.context() as fault:
        fault.setattr(pandoc_mod._PandocRunner, "version", missing)
        assert run(sample_config).exit_code == 0
    assert _reread_notes(sample_config) == [_sync_again(2)], "the two Word files: pandoc was missing"
    real = al._list_dir
    release = threading.Event()

    def held(path: Path, *, dir_dataless: bool) -> list[os.DirEntry[str]]:
        if path == local_source_dir / "projects":
            release.wait(5.0)
        return real(path, dir_dataless=dir_dataless)

    with monkeypatch.context() as prompt:
        prompt.setattr(al, "_list_dir", held)
        prompt.setattr(al, "LISTING_TIMEOUT_S", 0.2, raising=False)
        try:
            for _sync in range(2):
                report = run(sample_config)
                assert any("click Allow" in alarm for alarm in report.sources[0].alarms)
                assert "reread_for" not in _run_record(sample_config), "it never got to the re-read"
                assert _reread_notes(sample_config) == [
                    f"file(s) in {SID} wait to be read again, and the last sync read none of them (a "
                    "converter or on-device OCR that cannot run, or a folder that could not be listed): "
                    "another sync does not clear it; it does not block the next step"
                ]
        finally:
            release.set()
    assert run(sample_config).exit_code == 0
    assert _run_record(sample_config)["reread"] == 2 and _reread_notes(sample_config) == []


def test_a_graph_file_is_never_read_again(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every read of a Graph item is a download, and nothing is downloaded for a re-read: a PDF a drive
    source mirrored before comments were kept gains them when its bytes next change."""
    config = config_with(tmp_path, local_source_dir, GRAPH_SOURCE)
    data = _commented(tmp_path / "review.pdf", "Contoso widget review").read_bytes()
    drive = FakeDrive({"I1": ("Contoso widget review.pdf", data)})
    with GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    ) as client:
        with _before_comments(monkeypatch):
            assert run(config, client=client, only=["drive"]).exit_code == 0
        downloads = [entry for entry in drive.log if entry.endswith("/content")]
        assert len(downloads) == 1
        assert run(config, client=client, only=["drive"]).commit_sha is None
        assert [entry for entry in drive.log if entry.endswith("/content")] == downloads
    [mirrored] = (config.docs_repo / "mirror" / "drive").rglob("*.pdf.md")
    text = mirrored.read_text(encoding="utf-8")
    assert "pdf-pypdfium2@2.0.0+" in text and COMMENTS not in text
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._REREAD_META + "drive") is None


# ---------------------------------------------------------------------------------------------------------
# meeting recordings: the recording pass after every source (spec S0 rules 3 to 8, 4.1, S10 rule 2)
# ---------------------------------------------------------------------------------------------------------

PIECE_MS = 300_000  # five minutes of the picture track (spec 4.1)
STUB_MAGIC = b"STUB-REC:"


class FakePieces(PieceStore):
    """The piece store's contract (``convert/pieces.py``) on disk: one file per piece, ``progress.json``."""

    def load(self, sha256: str, piece: int, key: str) -> bytes | None:
        try:
            return (self.root / sha256 / f"{piece:04d}-{key}").read_bytes()
        except OSError:
            return None

    def save(self, sha256: str, piece: int, key: str, data: bytes) -> None:
        folder = self.root / sha256
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob(f"{piece:04d}-*"):
            old.unlink()
        (folder / f"{piece:04d}-{key}").write_bytes(data)

    def set_progress(self, sha256: str, *, done_ms: int, total_ms: int) -> None:
        (self.root / sha256).mkdir(parents=True, exist_ok=True)
        (self.root / sha256 / "progress.json").write_text(json.dumps([done_ms, total_ms]))

    def progress(self, sha256: str) -> tuple[int, int] | None:
        try:
            done, total = json.loads((self.root / sha256 / "progress.json").read_text())
        except (OSError, ValueError):
            return None
        return int(done), int(total)

    def pending(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir() if p.is_dir()) if self.root.is_dir() else []

    def remove(self, sha256: str) -> bool:
        if not (self.root / sha256).is_dir():
            return False
        shutil.rmtree(self.root / sha256)
        return True

    def prune(self, keep: Any) -> int:
        kept = set(keep)
        return sum(self.remove(sha) for sha in self.pending() if sha not in kept)


class FakeMedia(MediaEngine):
    """A media helper that answers ``--version`` while ``up``."""

    def __init__(self) -> None:
        super().__init__(Path("/nonexistent/media-frames"), name="paper-media", helper_version="0.1.0")
        self.up = True
        self.asked = 0

    def alive(self) -> bool:
        self.asked += 1
        return self.up


@dataclasses.dataclass
class Rec:
    """What the stub recording converter did, and the faults a test sets for it."""

    media: FakeMedia
    allowances: list[Allowance] = dataclasses.field(default_factory=list)  # open work allowances
    opened: list[float | None] = dataclasses.field(default_factory=list)  # every allowance opened
    signals: list[RecordingNotFinished] = dataclasses.field(default_factory=list)
    worked: list[tuple[str, int]] = dataclasses.field(default_factory=list)  # (name, piece) read
    converts: list[str] = dataclasses.field(default_factory=list)  # every convert call, by name
    timeout_at: set[tuple[str, int]] = dataclasses.field(default_factory=set)
    crash_at: set[tuple[str, int]] = dataclasses.field(default_factory=set)
    media_fails: bool = False

    def stop(self, signal: RecordingNotFinished) -> None:
        self.signals.append(signal)
        raise signal


class StubRecording(RecordingConverter):
    """The recording converter's contract with the cycle, without AVFoundation: a file ``STUB-REC:{spec}``
    is ``minutes`` long, read in pieces of five minutes, each costing ``piece_s`` of the work allowance and
    ``ocr_s`` of the cycle's OCR time; ``text`` is on screen, ``sidecars`` ({name: text or hex}) are its
    keyframes and full text."""

    def __init__(self, rec: Rec, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.rec = rec

    def version(self) -> str:
        heard = f"+{self._speech.identity}-n1" if self._speech is not None else ""
        return f"1.0.0+stub-h0.1.0-s1{heard}"

    def options(self) -> dict[str, Any]:
        return {"piece_ms": PIECE_MS}

    @property
    def outdated_key(self) -> str:
        return f"1.0.0<1.0.0|-|{self._speech.identity if self._speech is not None else '-'}"

    def outdated(self, produced: str, reason: str | None = None) -> bool:
        """Only what speech changes: a page made without it, once there is a speech engine (spec 4)."""
        return self._speech is not None and "+asr-" not in produced

    def convert(self, src: Path, *, name: str) -> tuple[RenderedUnit, ...]:
        self.rec.converts.append(name)
        data = src.read_bytes()
        if not data:  # the real converter's empty-head check, before any helper (C1647)
            return super().convert(src, name=name)
        spec = json.loads(data.split(STUB_MAGIC, 1)[1])
        sha, total = hashlib.sha256(data).hexdigest(), spec["minutes"] * 60_000
        allowance = self.rec.allowances[-1] if self.rec.allowances else None
        assert self._pieces is not None, "the cycle hands the converter its piece store"
        worked = False  # a used-up allowance stops a read once it has worked a piece (the real contract)
        for n in range(-(-total // PIECE_MS)):
            if self._pieces.load(sha, n, "k1") is not None:
                continue
            if allowance is not None and allowance.used_up and worked:
                self.rec.stop(RecordingNotFinished(done_ms=n * PIECE_MS, total_ms=total, timed_out=False))
            if (name, n) in self.rec.crash_at:
                raise Crash
            if (name, n) in self.rec.timeout_at:
                self.rec.stop(RecordingNotFinished(done_ms=n * PIECE_MS, total_ms=total, timed_out=True))
            if self.rec.media_fails:
                raise MediaError("the media helper exited 3")
            if spec.get("ocr_frames") and self._ocr is not None:  # its frames read through the cycle's OCR
                with tempfile.TemporaryDirectory() as work:
                    self._ocr.read([src], work_dir=Path(work), budget_s=5.0)
            self.rec.worked.append((name, n))
            worked = True
            if isinstance(self._ocr, cycle_mod._CycleOcr):
                self._ocr.spent_s += spec.get("ocr_s", 0.0)
            self._pieces.save(sha, n, "k1", f"{name}:{n}".encode())
            self._pieces.set_progress(sha, done_ms=min((n + 1) * PIECE_MS, total), total_ms=total)
            if allowance is not None:
                allowance.spent_s += spec.get("piece_s", 70.0)
        lines = [f"[{n * 5:02d}:00] SCREEN {spec.get('text', 'Contoso quarterly review')}" for n in range(3)]
        if self._speech is not None:
            lines.append("[15:00] SAID v1: Contoso speech")
        body = f"# {name}\n\n" + "\n".join(lines) + "\n"
        sidecars = tuple(
            (key, bytes.fromhex(value[4:]) if value.startswith("hex:") else value.encode())
            for key, value in spec.get("sidecars", {}).items()
        )
        unit = RenderedUnit(
            unit_id="whole",
            kind=UnitKind.WHOLE,
            index=0,
            of=1,
            name="",
            file_stem="",
            title=name,
            summary=f"Recording of {spec['minutes']} minutes",
            tokens_estimate=estimate_tokens(body),
            body=body,
            rendered_sha256=rendered_sha256(body),
            sidecars=sidecars,
        )
        return (unit,)


def stub_recording(path: Path, minutes: int, **spec: Any) -> Path:
    """A recording the stub converter reads (see :class:`StubRecording`)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    spec.setdefault("text", f"Contoso review: {path.stem}")  # two recordings never share their bytes
    path.write_bytes(
        b"\x00\x00\x00\x18ftypmp42" + STUB_MAGIC + json.dumps({"minutes": minutes, **spec}).encode()
    )
    return path


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Rec:
    """Every cycle from now on finds an OCR engine, a media helper and the piece store, and its registry
    reads recordings with :class:`StubRecording` (the cycle's side of the recording contracts)."""
    found = Rec(FakeMedia())
    _use_ocr(monkeypatch, tmp_path)
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: found.media)
    monkeypatch.setattr(
        PieceStore, "under", classmethod(lambda cls, cache_dir: FakePieces(cache_dir / "recordings"))
    )

    def registry(
        config: Config, policy: Any, engine: Any, media: Any, pieces: Any, *, speech: Any = None
    ) -> Registry:
        plain = Registry.default(config.convert, policy=policy, ocr=engine)
        if media is None:
            return plain
        stub = StubRecording(
            found,
            config.convert,
            engine,
            media,
            pieces=pieces,
            label_rule=policy.labels_active,
            speech=speech,
        )
        built = Registry([*(c.inner for c in plain.converters()), stub], policy=policy, banner=True)  # type: ignore[attr-defined]
        built._without_ocr = plain.without_ocr
        return built

    monkeypatch.setattr(cycle_mod, "_cycle_registry", registry)

    @contextlib.contextmanager
    def work_allowance(seconds: float | None) -> Iterator[Allowance]:
        allowance = Allowance(seconds)
        found.opened.append(seconds)
        found.allowances.append(allowance)
        try:
            yield allowance
        finally:
            found.allowances.pop()

    monkeypatch.setattr(recording_mod, "work_allowance", work_allowance)
    real_convert = cycle_mod.convert_file

    def convert_file(*args: Any, **kwargs: Any) -> Any:
        """``convert_file`` re-raises the "not finished" signal (the recording teammate's contract)."""
        found.signals.clear()
        result = real_convert(*args, **kwargs)
        if found.signals:
            raise found.signals.pop()
        return result

    monkeypatch.setattr(cycle_mod, "convert_file", convert_file)
    return found


MEETING = "meetings/Contoso weekly sync.mp4"


@pytest.fixture
def meetings(tmp_path: Path) -> Path:
    """A small local source: the sentinel and one note (no converter needs pandoc)."""
    root = tmp_path / "meetings-source"
    root.mkdir()
    (root / "README.txt").write_text("sentinel: this file must always be present\n", encoding="utf-8")
    (root / "notes.md").write_text("# Notes\n\nContoso agenda\n", encoding="utf-8")
    return root


def _row(config: Config, rel: str, sid: str = SID) -> Any:
    return _file_rows(config, sid)[rel]


def _record(config: Config, sid: str = SID) -> dict[str, Any]:
    with Manifest(config.state_paths.db) as m:
        raw = m.get_meta(cycle_mod._RECORDING_META + sid)
    return json.loads(raw) if raw else {}


def _progress(config: Config, rel: str, sid: str = SID) -> str | None:
    stable = _row(config, rel, sid).stable_id
    with Manifest(config.state_paths.db) as m:
        return m.get_meta(f"{cycle_mod.RECORDING_PROGRESS_META}{sid}:{stable}")


def _recording_page(config: Config, rel: str, sid: str = SID) -> tuple[dict[str, Any], str]:
    return page(config.docs_repo, slug.mirror_rel_path(sid, rel))


def _pieces_of(config: Config, path: Path) -> Path:
    return config.cache_dir / "recordings" / hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.usefixtures("rec")
def test_manifest_damage_while_reading_a_recording_stops_the_sync_c843(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 34 C843: 49051bc3a re-raises manifest damage in the recording pass's per-recording catch, and
    no test put a DatabaseError into a recording read, so dropping it passed the suite. A real SQLITE_NOTADB
    from _read_recording stops the sync on the state, never "reading a recording stopped". ``--mode poll``,
    since an explicit mode reads recordings."""
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 10)
    damage = _notadb(tmp_path)
    called: list[str] = []

    def read_recording(self: Any, *args: Any, **kwargs: Any) -> None:
        called.append("read")
        raise damage

    monkeypatch.setattr(cycle_mod._Cycle, "_read_recording", read_recording)
    assert cli.main(["sync", "--mode", "poll", "--config", str(config.config_path)]) == cli.EXIT_STATE
    assert called and doctor.recorded_unreadable(config.state_paths.db) is not None


@pytest.mark.usefixtures("rec")
def test_manifest_damage_inside_a_recordings_read_stops_the_sync_c843(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C843: the inner catch in _read_recording (a recording's pages half written) re-raises manifest damage
    too: a real SQLITE_NOTADB from _after_fetch during the recording pass stops the sync on the state. Only
    the recording pass's call raises, since notes.md goes through _after_fetch in the source pass."""
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 10)
    damage = _notadb(tmp_path)
    real = cycle_mod._Cycle._after_fetch
    called: list[str] = []

    def after_fetch(self: Any, *args: Any, **kwargs: Any) -> Any:
        if self._in_recording_pass:
            called.append("recording")
            raise damage
        return real(self, *args, **kwargs)

    monkeypatch.setattr(cycle_mod._Cycle, "_after_fetch", after_fetch)
    assert cli.main(["sync", "--mode", "poll", "--config", str(config.config_path)]) == cli.EXIT_STATE
    assert called and doctor.recorded_unreadable(config.state_paths.db) is not None


@pytest.mark.parametrize(
    ("mode", "extra"),
    [(CycleMode.POLL, ""), (None, ""), (CycleMode.POLL, LABEL_RULE)],
    ids=["poll", "interactive", "label-rule"],
)
def test_an_unchanged_recording_keeps_its_page_while_the_ocr_helper_fails_c1442(
    tmp_path: Path,
    meetings: Path,
    rec: Rec,
    monkeypatch: pytest.MonkeyPatch,
    mode: CycleMode | None,
    extra: str,
) -> None:
    """B13 round 38 C1442 (ruling 127; data integrity): C1268 gave a recording waiting on a failed OCR helper
    the OCR-down words while the media helper is ready, but C1286's keep path took only the image converter's
    pages, so a recording whose mtime alone moved during the outage lost its transcript to the OCR-down stub.
    It is kept: the page byte for byte, nothing counted as OCR-unread, and once the helper works the next
    cycle reads no piece again. B13 round 39 C1641: the keep path copied and hashed the recording to compare
    it, outside the recording pass and its budget, in an interactive sync too (spec S0 rules 4 and 5); it is
    kept unread in every mode, and its row waits for the recording pass (DEFERRED, RECORDING_WAITS), which
    status counts with the recordings, never as a file to sync again (rule 3); C1442's row was settled, it no
    longer is (B13 round 40 C1885). C1679: a label rule never
    withholds a recording, so one waits, and is kept, under a label rule too
    (which reads it again once the helper works, as any label rule does)."""
    config = config_with(tmp_path, meetings)
    recording = stub_recording(meetings / MEETING, 10)
    assert run(config).exit_code == 0
    path = config.docs_repo / slug.mirror_rel_path(SID, MEETING)
    before = path.read_bytes()
    fm, body = _recording_page(config, MEETING)
    assert fm["status"] == "current" and "SCREEN Contoso review" in body, fm
    config = config_with(tmp_path, meetings, extra)
    _fail_ocr(monkeypatch)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    _touch(recording)
    fetched = _fetches(monkeypatch)
    report = run(config, mode=mode)
    assert report.exit_code == 0
    assert [f for f in fetched if f.endswith(".mp4")] == [], fetched
    assert path.read_bytes() == before
    row = _row(config, MEETING)
    assert row.last_verdict is Verdict.DEFERRED and row.state is RowState.LIVE, row
    assert row.state_reason == cycle_mod.RECORDING_WAITS, row
    assert sum(s.ocr_unread + s.refused_unread for s in report.sources) == 0, report.sources
    with Manifest(config.state_paths.db) as m:
        files = loop_mod._unpublished(m, config.sources)
    assert (files.recording, files.local, files.online) == ({SID: 1}, {}, {}), files
    if extra:
        return
    _use_ocr(monkeypatch, tmp_path)
    rec.worked.clear()
    assert run(config).exit_code == 0
    assert path.read_bytes() == before and rec.worked == []
    back = _row(config, MEETING)  # the pass compared it, through the cache, and it waits no more
    assert (back.last_verdict, back.state_reason) == (Verdict.OUTPUT_UNCHANGED, None), back


def _recording_words(config: Config) -> str:
    step = loop_mod.next_step(config)
    return "\n".join([*step.waits, *step.notes])


def test_a_recording_waiting_through_an_ocr_outage_waits_for_the_ocr_helper_c1841(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 40 C1841: C1641 leaves a recording touched in an OCR outage waiting (RECORDING_WAITS), and
    status told the person to install the background job or run `materialise`, neither of which reads a
    recording while the helper fails (no media engine without OCR), or said each background sync reads more.
    The run records the outage found at its start (``ocr_helper_failed``), and every waiting recording is a
    note that it waits for the OCR helper, with the job installed or not; its state reason stays the one the
    re-read keys read, and a run still going does not hide it, nor one crash recovery closed `aborted` (B13
    round 41 C2041). Once a sync runs with the helper working, the usual words come back."""
    config = config_with(tmp_path, meetings)
    recording = stub_recording(meetings / MEETING, 10)
    assert run(config).exit_code == 0
    _fail_ocr(monkeypatch)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    _touch(recording)
    assert run(config, mode=None).exit_code == 0
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS
    assert _run_record(config).get("ocr_helper_failed") == 1
    for installed in (False, True):
        monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c, on=installed: on)
        said = _recording_words(config)
        assert f"1 recording in {SID} waits {loop_mod.RECORDING_OCR_WAIT}" in said, said
        for gone in ("--confirm-install-agent", "materialise", "reads more"):
            assert gone not in said, (gone, said)
        assert not any("recording" in w for w in loop_mod.next_step(config).waits)
    assert cli.OCR_WAIT_CLAUSE.endswith(loop_mod.RECORDING_OCR_WAIT)
    with Manifest(config.state_paths.db) as m:  # a run still going holds no counts yet: the last one counts
        m.begin_run(CycleMode.POLL, host="contoso-mac", pid=os.getpid())
    assert f"waits {loop_mod.RECORDING_OCR_WAIT}" in _recording_words(config)
    with Manifest(config.state_paths.db) as m:  # C2041: crash recovery closes it `aborted`, counts {}, and a
        recover(config, m)  # new run starts: the aborted one is passed over too
        m.begin_run(CycleMode.POLL, host="contoso-mac", pid=os.getpid())
        assert m.last_runs(1)[0][2] == "running" and m.last_runs(2)[1][2] == "aborted", m.last_runs(3)
    assert f"waits {loop_mod.RECORDING_OCR_WAIT}" in _recording_words(config)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    _use_ocr(monkeypatch, tmp_path)
    _touch(recording)
    assert run(config, mode=None).exit_code == 0  # an interactive sync reads no recording: it still waits
    assert "ocr_helper_failed" not in _run_record(config)
    said = _recording_words(config)
    assert "--confirm-install-agent" in said and loop_mod.RECORDING_OCR_WAIT not in said, said


def _ocr_down_marked(config: Config, rel: str, sid: str = SID) -> str | None:
    with Manifest(config.state_paths.db) as m:
        (row,) = [r for r in m.iter_items(sid) if r.rel_path == rel]
        return m.get_meta(f"{cycle_mod.RECORDING_OCR_DOWN_META}{sid}:{row.stable_id}")


def test_a_waiting_recording_stub_is_rendered_again_once_c2647(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 44 C2647 (ruling 183): STUB_RENDER 7 gave a waiting stub its ``# [WAITING]`` heading, but
    _rerender_stubs walked only REFUSED and QUARANTINED rows, so a waiting recording stub, whose row is LIVE
    (RECORDING_WAITS), written before 7 kept its REFUSED heading for good. _rerender_stubs passes each LIVE or
    DATALESS row whose page already says the wait through replan_waiting_recording, which writes only when
    the page differs: one sync rewrites it, the next commits nothing. Amended 2026-11-23 (B13 round 45 C2851,
    ruling 195): a home that ran 7 before this loop existed never reached it, so STUB_RENDER went to 8 (the
    test below starts from 7)."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    # a build from before rendering 7: no WAITING label, and its render version recorded as 6
    monkeypatch.setattr(publish_mod, "STUB_WAITING_LABEL", "REFUSED")
    monkeypatch.setattr(publish_mod, "STUB_RENDER", 6)
    monkeypatch.setattr(cycle_mod, "STUB_RENDER", 6)
    _fail_ocr(monkeypatch)
    stub_recording(meetings / MEETING, 10)
    assert run(config, mode=None).exit_code == 0
    _use_ocr(monkeypatch, tmp_path)
    assert run(config, mode=None).exit_code == 0
    row = _row(config, MEETING)
    assert (row.state, row.state_reason) == (RowState.LIVE, cycle_mod.RECORDING_WAITS), row
    fm, body = _recording_page(config, MEETING)
    assert fm["reason"] == publish_mod.RECORDING_PASS_WAIT_REASON and "\n# [REFUSED] " in body, body
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._STUB_RENDER_META) == "6"
    # this build: rendering 7
    monkeypatch.setattr(publish_mod, "STUB_WAITING_LABEL", "WAITING")
    monkeypatch.setattr(publish_mod, "STUB_RENDER", 7)
    monkeypatch.setattr(cycle_mod, "STUB_RENDER", 7)
    assert run(config, mode=None).exit_code == 0
    fm, body = _recording_page(config, MEETING)
    assert "\n# [WAITING] " in body and fm["summary"].startswith("waiting: "), (fm, body)
    assert fm["status"] == "refused" and fm["reason"] == publish_mod.RECORDING_PASS_WAIT_REASON, fm
    assert rec.worked == [], "no recording was read"
    assert run(config, mode=None).commit_sha is None, "the next sync writes nothing"


def _waiting_stub_at(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch, render: int
) -> tuple[Config, Path]:
    """A waiting recording stub written as REFUSED by a build at rendering ``render``, its meta stored."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    monkeypatch.setattr(publish_mod, "STUB_WAITING_LABEL", "REFUSED")
    monkeypatch.setattr(publish_mod, "STUB_RENDER", render)
    monkeypatch.setattr(cycle_mod, "STUB_RENDER", render)
    _fail_ocr(monkeypatch)
    stub_recording(meetings / MEETING, 10)
    assert run(config, mode=None).exit_code == 0
    _use_ocr(monkeypatch, tmp_path)
    assert run(config, mode=None).exit_code == 0
    fm, body = _recording_page(config, MEETING)
    assert fm["reason"] == publish_mod.RECORDING_PASS_WAIT_REASON and "\n# [REFUSED] " in body, body
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._STUB_RENDER_META) == str(render)
    monkeypatch.setattr(publish_mod, "STUB_WAITING_LABEL", "WAITING")
    monkeypatch.setattr(publish_mod, "STUB_RENDER", STUB_RENDER_NOW)
    monkeypatch.setattr(cycle_mod, "STUB_RENDER", STUB_RENDER_NOW)
    return config, config.docs_repo / "mirror"


STUB_RENDER_NOW = publish_mod.STUB_RENDER


def _replaced_tombstone_at_7(
    config: Config, folder: Path, sync: Callable[[], CycleReport]
) -> tuple[str, str]:
    """A real replaced tombstone in a home at STUB_RENDER 7 (B13 round 46 C3041 with C3095, ruling 201): a
    workbook first read as a whole-page stub (bytes no reader opens) is republished as its ``.d/`` pages, so
    the stub's page becomes a ``unit-removed`` tombstone with ``superseded_by``; it is then aged to the
    heading an older build wrote, ``# [NO LONGER PRODUCED]``, with that page's own hashes stored in its row so
    it stays intact (else ``_rerender_tombstones`` leaves it to the repair path), committed, and the meta set
    to 7, the manifest recording that commit's tree as its own. The tombstone's path and its successor."""
    book = folder / "Contoso Book.xlsx"
    book.write_bytes(b"not a workbook\n")
    sync()
    build_xlsx_rich(book)
    os.utime(book, (1_900_000_000, 1_900_000_000))
    sync()
    repo, at = config.docs_repo, str(slug.mirror_rel_path(SID, "Contoso Book.xlsx"))
    fm, body = page(repo, at)
    successor = fm["superseded_by"]
    assert fm["status"] == "deleted" and successor and successor.endswith(".xlsx.d/00-index.md"), fm
    assert "\n# [REPLACED] " in f"\n{body}", body
    aged = (repo / at).read_text(encoding="utf-8").replace("# [REPLACED] ", "# [NO LONGER PRODUCED] ")
    (repo / at).write_text(aged, encoding="utf-8")
    with Manifest(config.state_paths.db) as m:
        [out] = [o for o in m.iter_outputs(source_id=SID) if o.output_path == at]
        assert out.status is OutputStatus.TOMBSTONE
        m.replace_outputs(
            SID,
            out.stable_id,
            [
                dataclasses.replace(
                    o,
                    page_sha256=publish_mod._sha256_text(aged),
                    rendered_sha256=publish_mod._sha256_text(split_frontmatter(aged)[1]),
                )
                if o.output_path == at
                else o
                for o in m.outputs_for(SID, out.stable_id)
            ],
        )
        m.set_meta(cycle_mod._STUB_RENDER_META, "7")
    git(repo, "commit", "-qam", "a replaced tombstone from before C2812")
    with Manifest(config.state_paths.db) as m:  # as the older build's own commit: no recovery resets it
        m.set_tree_sha(git(repo, "rev-parse", "HEAD^{tree}").strip())
    return at, successor


def _assert_replaced(config: Config, at: str, successor: str) -> None:
    """The tombstone at ``at`` reads as this build renders a replaced page (C2812, C2646, C2613)."""
    fm, body = page(config.docs_repo, at)
    assert (fm["status"], fm["superseded_by"]) == ("deleted", successor), fm
    lines = body.splitlines()
    heading = next(n for n, line in enumerate(lines) if line.startswith("# ["))
    assert lines[heading].startswith("# [REPLACED] "), lines[: heading + 1]
    first = next(line for line in lines[heading + 1 :] if line.strip())
    assert first.startswith(f"This page was replaced by {successor} on "), first


def test_a_home_at_stub_render_7_renders_its_waiting_stubs_and_tombstones_again_c2851(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 45 C2851 with C2917 (ruling 195): a home that ran STUB_RENDER 7 before C2647's loop stored
    meta 7, and _rerender_stubs returns at once on a meta equal to STUB_RENDER, so its waiting recording stubs
    kept ``# [REFUSED]`` and its tombstones never took C2646's and C2613's rendering. STUB_RENDER is 8: one
    sync over a meta at 7 gives ``# [WAITING]`` and walks every tombstone again, and the next commits
    nothing."""
    assert STUB_RENDER_NOW == 8
    config, _ = _waiting_stub_at(tmp_path, meetings, monkeypatch, 7)
    # the tombstone is seeded under rendering 7, so its seeding syncs leave the waiting stub as it is
    for mod in (publish_mod, cycle_mod):
        monkeypatch.setattr(mod, "STUB_RENDER", 7)
    monkeypatch.setattr(publish_mod, "STUB_WAITING_LABEL", "REFUSED")
    at, successor = _replaced_tombstone_at_7(config, meetings, lambda: run(config, mode=None))
    for mod in (publish_mod, cycle_mod):
        monkeypatch.setattr(mod, "STUB_RENDER", STUB_RENDER_NOW)
    monkeypatch.setattr(publish_mod, "STUB_WAITING_LABEL", "WAITING")
    walked: list[str] = []
    counts: list[int] = []
    again = cycle_mod._Cycle._rerender_tombstones

    def spy(self: Any, source_id: str) -> tuple[int, bool]:
        walked.append(source_id)
        got = again(self, source_id)
        counts.append(got[0])
        return got

    monkeypatch.setattr(cycle_mod._Cycle, "_rerender_tombstones", spy)
    assert run(config, mode=None).exit_code == 0
    fm, body = _recording_page(config, MEETING)
    assert "\n# [WAITING] " in body and fm["summary"].startswith("waiting: "), (fm, body)
    assert sum(counts) >= 1, (walked, counts)  # a real tombstone was rendered again, not only walked
    _assert_replaced(config, at, successor)
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._STUB_RENDER_META) == "8"
    walked.clear()
    assert run(config, mode=None).commit_sha is None, "the next sync writes nothing"
    assert walked == [], "once per version"
    assert rec.worked == [], "no recording was read"


def _stub_render_meta(config: Config) -> str | None:
    with Manifest(config.state_paths.db) as m:
        return m.get_meta(cycle_mod._STUB_RENDER_META)


@pytest.mark.parametrize("fault", ["raises", "mode-000"])
def test_a_tombstone_not_rendered_again_holds_the_stub_render_meta_c3040(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fault: str,
) -> None:
    """B13 round 46 C3040 with C3106 and C3092 (ruling 201): _rerender_tombstones caught a failed render and
    read an unreadable page as an edited one, returned only a count, and the meta went to 8 over a tombstone
    left in its old heading for good. A tombstone whose render raises OSError once, or whose page is at mode
    000, keeps the meta at 7, and the next readable sync renders it and writes 8."""
    if fault == "mode-000" and os.geteuid() == 0:
        pytest.skip("root reads a mode-000 page")
    at, successor = _replaced_tombstone_at_7(sample_config, local_source_dir, lambda: run(sample_config))
    path = sample_config.docs_repo / at
    aged = path.read_text(encoding="utf-8")
    real = Publisher.rerender_tombstone
    if fault == "raises":

        def once(self: Publisher, out: OutputRow, **kw: Any) -> OutputRow | None:
            monkeypatch.setattr(Publisher, "rerender_tombstone", real)
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(Publisher, "rerender_tombstone", once)
    else:
        path.chmod(0)
    try:
        with caplog.at_level(logging.WARNING, logger="agentsync"):
            run(sample_config)  # the land gate may refuse a page it cannot read; the cycle runs on
        meta = _stub_render_meta(sample_config)
    finally:
        path.chmod(0o644)
    assert "a tombstone could not be rendered again" in caplog.text, caplog.text
    assert meta == "7", "a tombstone left unrendered keeps the meta, so the next sync tries again"
    assert path.read_text(encoding="utf-8") == aged
    assert run(sample_config).exit_code == 0
    _assert_replaced(sample_config, at, successor)
    assert _stub_render_meta(sample_config) == "8"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 page")
def test_an_unreadable_refused_stub_holds_the_stub_render_meta_c3106(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B13 round 46 C3106 with C3092 (ruling 201): _pages_intact and _stub_again read an unreadable refused
    stub as no stub, the loop went on without marking it pending, and the meta went to 8, so the stub never
    took the new rendering. Its page at mode 000 logs the warning and keeps the meta at 7; the next readable
    sync calls _stub_again on it and writes 8."""
    (local_source_dir / "projects" / "blob.xyz").write_bytes(b"contoso\n")
    assert run(sample_config).exit_code == 0
    path = sample_config.docs_repo / slug.mirror_rel_path(SID, "projects/blob.xyz")
    assert page(sample_config.docs_repo, str(slug.mirror_rel_path(SID, "projects/blob.xyz")))[0]["status"]
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._STUB_RENDER_META, "7")
    seen: list[str] = []
    again = cycle_mod._Cycle._stub_again

    def spy(self: Any, src: Any, row: ItemRow) -> Any:
        got = again(self, src, row)
        seen.append(row.rel_path)
        return got

    monkeypatch.setattr(cycle_mod._Cycle, "_stub_again", spy)
    path.chmod(0)
    try:
        with caplog.at_level(logging.WARNING, logger="agentsync"):
            run(sample_config)
        meta = _stub_render_meta(sample_config)
    finally:
        path.chmod(0o644)
    assert "a stub could not be rendered again" in caplog.text, caplog.text
    assert meta == "7"
    assert "projects/blob.xyz" not in seen, "the unreadable page raised before it was read as no stub"
    run(sample_config)
    assert "projects/blob.xyz" in seen
    assert _stub_render_meta(sample_config) == "8"


def test_a_refused_stub_is_rendered_again_from_one_read_of_its_page_c3314(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 47 C3314: _stub_again read its page up to three times (a probe, _pages_intact's hash and the
    parse), so a page that read once and then failed (an I/O error, a mode change between reads) was judged
    not intact, a skip, and the meta moved on without the new rendering. It reads the page once and judges
    and parses those bytes: with every read after the first failing, the stub is still rebuilt."""
    (local_source_dir / "projects" / "blob.xyz").write_bytes(b"contoso\n")
    assert run(sample_config).exit_code == 0
    path = sample_config.docs_repo / slug.mirror_rel_path(SID, "projects/blob.xyz")
    with Manifest(sample_config.state_paths.db) as m:
        m.set_meta(cycle_mod._STUB_RENDER_META, "7")
    again = cycle_mod._Cycle._stub_again
    real_read = Path.read_bytes
    reads: list[int] = []
    results: list[Any] = []

    def flaky(self: Path) -> bytes:
        if reads and self == path:
            reads.append(1)
            raise OSError(errno.EIO, "Input/output error", str(self))
        if self == path:
            reads.append(1)
        return real_read(self)

    def spy(self: Any, src: Any, row: ItemRow) -> Any:
        if row.rel_path != "projects/blob.xyz":
            return again(self, src, row)
        reads.clear()
        with monkeypatch.context() as mp:
            mp.setattr(Path, "read_bytes", flaky)
            got = again(self, src, row)
        results.append(got)
        assert len(reads) == 1, "the page is read once"
        return got

    monkeypatch.setattr(cycle_mod._Cycle, "_stub_again", spy)
    assert run(sample_config).exit_code == 0
    assert results and results[0] is not None, "one good read is enough to rebuild the stub"
    assert _stub_render_meta(sample_config) == "8"


def test_hand_edited_stubs_and_tombstones_still_let_the_stub_render_meta_through_c3106(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 46 C3106 (ruling 201): only a page that cannot be read now is pending; a hand-edited stub
    and tombstone are the repair path's and never hold the meta, which would walk every stub and tombstone on
    every full sync for good."""
    (local_source_dir / "projects" / "blob.xyz").write_bytes(b"contoso\n")
    at, _ = _replaced_tombstone_at_7(sample_config, local_source_dir, lambda: run(sample_config))
    stub = sample_config.docs_repo / slug.mirror_rel_path(SID, "projects/blob.xyz")
    for path in (stub, sample_config.docs_repo / at):
        path.write_text(path.read_text(encoding="utf-8") + "\nedited by hand\n", encoding="utf-8")
    run(sample_config)
    assert _stub_render_meta(sample_config) == "8"


@pytest.mark.usefixtures("rec")
@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 page")
def test_an_unreadable_waiting_stub_is_rendered_once_it_is_readable_c2918(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """B13 round 45 C2918 (ruling 195): says_recording_wait read the page outside the try, so a waiting stub
    at mode 000 stopped the sync with PermissionError; moving the read into the try alone still wrote the
    render meta, and the stub kept ``# [REFUSED]`` for good. The read is in the try, the warning logged, the
    meta left at 7, and once the page is readable the next sync renders it ``# [WAITING]``."""
    config, _ = _waiting_stub_at(tmp_path, meetings, monkeypatch, 7)
    page = config.docs_repo / slug.mirror_rel_path(SID, MEETING)
    page.chmod(0)
    try:
        with caplog.at_level(logging.WARNING, logger="agentsync"):
            run(config, mode=None)  # the land gate may refuse a page it cannot read; the cycle runs on
        with Manifest(config.state_paths.db) as m:
            meta = m.get_meta(cycle_mod._STUB_RENDER_META)
    finally:
        page.chmod(0o600)
    assert "a stub could not be rendered again" in caplog.text, caplog.text
    stopped = [r.getMessage() for r in caplog.records if "failed" in r.getMessage() and r.exc_info]
    assert not stopped, stopped  # the unreadable page no longer stops the cycle
    assert meta == "7", "a stub left unrendered keeps the meta, so the next sync tries again"
    assert run(config, mode=None).exit_code == 0
    fm, body = _recording_page(config, MEETING)
    assert "\n# [WAITING] " in body, (fm, body)
    with Manifest(config.state_paths.db) as m:
        assert m.get_meta(cycle_mod._STUB_RENDER_META) == "8"


def test_a_recording_first_seen_in_an_ocr_outage_is_counted_and_read_again_once_the_helper_works_c2039(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 41 C2039 with C2007 (ruling 144): a recording first seen while the OCR helper failed (the
    media helper ready) got the OCR-down stub, `no converter for .mp4`, and dropped out of status, during the
    outage and after it: listed unchanged, it was in no queue, the re-read leaves recordings to the recording
    pass and an interactive sync runs none, so on a Mac with no background job its page promised a read that
    never came. The planner marks the OCR-down page (``RECORDING_OCR_DOWN_META``) and status counts a REFUSED
    recording by that mark: C1841's note during the outage. Once the helper works, every sync plans the stub
    again: the 0-byte one `empty`, the 10-minute one waiting (``RECORDING_WAITS``) with the usual
    install-the-job-or-materialise wait, in each of two interactive syncs."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    _fail_ocr(monkeypatch)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    (meetings / EMPTY_MEETING).parent.mkdir(parents=True, exist_ok=True)
    (meetings / EMPTY_MEETING).write_bytes(b"")
    stub_recording(meetings / MEETING, 10)
    assert run(config, mode=None).exit_code == 0
    for rel in (EMPTY_MEETING, MEETING):
        row = _row(config, rel)
        assert (row.state, row.state_reason) == (RowState.REFUSED, "no converter for .mp4"), row
        fm, body = _recording_page(config, rel)
        assert fm["reason"] == publish_mod.OCR_DOWN_RECORDING_REASON, fm
        assert fm["status"] == "refused" and fm["summary"].startswith("waiting: "), fm  # C2413
        assert "\n# [WAITING] " in body, body
    said = _recording_words(config)
    assert f"2 recordings in {SID} wait {loop_mod.RECORDING_OCR_WAIT}" in said, said
    assert "--confirm-install-agent" not in said and "materialise" not in said, said
    assert [_ocr_down_marked(config, rel) for rel in (EMPTY_MEETING, MEETING)] == ["1", "1"]
    _use_ocr(monkeypatch, tmp_path)
    for _ in range(2):  # two interactive syncs, no background job: no recording pass
        assert run(config, mode=None).exit_code == 0
        fm, _body = _recording_page(config, EMPTY_MEETING)
        assert fm["status"] == "unreadable" and fm.get("reason") == content_policy.ZERO_BYTES_REASON, fm
        row = _row(config, MEETING)
        assert (row.state, row.state_reason) == (RowState.LIVE, cycle_mod.RECORDING_WAITS), row
        said = _recording_words(config)
        assert f"1 recording in {SID} waits to be read" in said and "--confirm-install-agent" in said, said
        assert loop_mod.RECORDING_OCR_WAIT not in said, said
        assert rec.worked == [], "an interactive sync reads no recording"
        # B13 round 42 C2245: the page says the wait it is in now, never the OCR-down words or a
        # QUARANTINE.tsv row that is gone with the REFUSED state
        fm, body = _recording_page(config, MEETING)
        assert fm["status"] == "refused" and fm["reason"] == publish_mod.RECORDING_PASS_WAIT_REASON, fm
        assert "QUARANTINE.tsv" not in body and "agentsync status` counts it" in body, body
        # B13 round 43 C2413: the wait's heading and summary, status still refused
        assert fm["summary"].startswith("waiting: ") and "\n# [WAITING] " in body, (fm, body)
        _every_tsv_pointer_has_its_row(config)
    assert run(config, mode=None).commit_sha is None, "the page is written only when its reason changes"
    assert run(config).exit_code == 0  # a background sync reads it
    fm, body = _recording_page(config, MEETING)
    assert fm["status"] == "current" and "Contoso review" in body, (fm, body)
    assert _recording_words(config) == ""
    _every_tsv_pointer_has_its_row(config)
    # B13 round 43 C2514: the check reads the row's fields, so a row of the same path under another source
    # (which a substring match took for the page's) is no row of the page's
    tsv = config.docs_repo / "_sync" / "QUARANTINE.tsv"
    kept = tsv.read_text(encoding="utf-8")
    assert f"{SID}\t" in kept, kept
    tsv.write_text(kept.replace(f"{SID}\t", "contoso-other\t"), encoding="utf-8")
    with pytest.raises(AssertionError):
        _every_tsv_pointer_has_its_row(config)
    tsv.write_text(kept, encoding="utf-8")


def _every_tsv_pointer_has_its_row(config: Config) -> None:
    """Every mirror page that says "See `_sync/QUARANTINE.tsv`" has a row there (C2245): its source id and
    path as the row's first two fields, the path as the publisher writes it (``_tsv_field``), never a
    substring of some other row (B13 round 43 C2514)."""
    tsv = config.docs_repo / "_sync" / "QUARANTINE.tsv"
    listed = tsv.read_text(encoding="utf-8") if tsv.is_file() else ""
    rows = [
        tuple(line.split("\t"))
        for line in listed.splitlines()
        if line and not line.startswith("#") and line != "source_id\tpath\treason"
    ]
    for path in (config.docs_repo / "mirror").rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        if "See `_sync/QUARANTINE.tsv`" in text:
            fm, _body = page(config.docs_repo, str(path.relative_to(config.docs_repo)))
            want = (fm["source_id"], publish_mod._tsv_field(fm["source_path"]))
            assert any(row[:2] == want for row in rows), (path, listed)


def test_a_recording_deferred_before_an_ocr_outage_keeps_its_count_through_it_c2007(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 41 C2007: a recording an interactive sync left waiting, never read, had no page OCR made,
    so a sync in the outage gave it the OCR-down stub and status dropped it, where one read before kept
    C1841's note. Its mark keeps the note through the outage, and the usual wait follows once the helper
    works, before any background sync reads it."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    stub_recording(meetings / MEETING, 10)
    assert run(config, mode=None).exit_code == 0
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS
    _fail_ocr(monkeypatch)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    assert run(config, mode=None).exit_code == 0
    assert _row(config, MEETING).state is RowState.REFUSED
    said = _recording_words(config)
    assert f"1 recording in {SID} waits {loop_mod.RECORDING_OCR_WAIT}" in said, said
    assert _ocr_down_marked(config, MEETING) == "1"
    assert not any("recording" in w for w in loop_mod.next_step(config).waits), said
    _use_ocr(monkeypatch, tmp_path)
    assert run(config, mode=None).exit_code == 0
    said = _recording_words(config)
    assert "--confirm-install-agent" in said and loop_mod.RECORDING_OCR_WAIT not in said, said


def test_unpublished_reads_the_ocr_down_mark_only_for_a_recording_stub_c2247(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 42 C2247: ``loop._unpublished`` read the OCR-down meta key of every REFUSED row, recording
    or not, one query each on every status. It reads it only for a ``no converter`` recording stub; what it
    counts is unchanged."""
    (meetings / "Contoso layout.xyz").write_bytes(b"not a format agentsync reads\n")
    config = config_with(tmp_path, meetings)
    assert run(config, mode=None).exit_code == 0
    assert _row(config, "Contoso layout.xyz").state is RowState.REFUSED
    read: list[str] = []
    real = Manifest.get_meta

    def get_meta(self: Manifest, key: str) -> str | None:
        read.append(key)
        return real(self, key)

    monkeypatch.setattr(Manifest, "get_meta", get_meta)
    with Manifest(config.state_paths.db) as m:
        assert loop_mod._unpublished(m, config.sources).recording == {}
    assert not [k for k in read if k.startswith(cycle_mod.RECORDING_OCR_DOWN_META)], read


def test_the_h2_cutoff_comments_say_which_rows_take_the_new_options_hash_c2248() -> None:
    """B13 round 42 C2248: two comments said the H2 cutoff keeps a page's old options hash, which C2021
    changed: an unchanged page's rows take the new hash, a re-screened refusal's keep theirs."""
    assert "since B13 round 41 C2021, the options hash" in (Manifest.produced_by.__doc__ or "")
    source = inspect.getsource(cycle_mod._Cycle)
    assert "keeping its old options_hash as an unchanged page does" not in source
    assert "where an unchanged page's rows take the new one" in source


def _ocr_down_stub(
    tmp_path: Path, meetings: Path, monkeypatch: pytest.MonkeyPatch, extra: str = ""
) -> Config:
    """C2039's start: a 10-minute recording first seen in an OCR outage with the media helper ready, its
    OCR-down stub marked and counted."""
    config = config_with(tmp_path, meetings, extra)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    _fail_ocr(monkeypatch)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    stub_recording(meetings / MEETING, 10)
    assert run(config, mode=None).exit_code == 0
    assert _ocr_down_marked(config, MEETING) == "1"
    with Manifest(config.state_paths.db) as m:
        assert loop_mod._unpublished(m, config.sources).recording == {SID: 1}
    return config


def test_a_materialised_waiting_recording_is_no_re_screen_c2407(
    tmp_path: Path,
    meetings: Path,
    rec: Rec,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 43 C2407 (ruling 165): a recording first seen in an OCR outage has a stub made from its name
    (no hash), an interactive sync after the helper is back sets it waiting (LIVE), and ``materialise`` read
    it and counted ``re-screened 1 for a rule change`` with no rule changed: the re-screen test took the
    missing hash for one a rule change forgot, and the waiting row was no longer a REFUSED no-converter stub.
    A page made with no byte read counts only through the persisted re-screen queue."""
    config = _ocr_down_stub(tmp_path, meetings, monkeypatch)
    _use_ocr(monkeypatch, tmp_path)
    assert run(config, mode=None).exit_code == 0
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS
    report = run(config, materialise_paths=[meetings / MEETING])
    assert report.exit_code == 0 and rec.worked, rec.worked
    assert source_report(report).converted == 1 and report.rescreened == 0, report
    capsys.readouterr()
    cli._print_report(report)
    out = capsys.readouterr().out
    assert "re-screened" not in out, out


@pytest.mark.parametrize("gone", ["media-helper", "recordings-off"])
def test_the_ocr_down_mark_goes_with_the_recording_converter_c2244(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch, gone: str
) -> None:
    """B13 round 42 C2244 (ruling 155): the OCR-down mark was judged only for a queued row, and an unchanged
    refused stub is in no queue and no replan once the registry has no recording converter, so with the OCR
    helper back and the media helper gone (or ``[convert] recordings = false``) status kept asking for a read
    nothing on this Mac could make, through interactive and background syncs. A cycle whose registry has no
    recording converter judges the mark again through _mark_ocr_down: the page's words no longer say the OCR
    helper is not working, so the mark clears and status counts nothing.

    B13 round 43 C2511 (ruling 165): the mark cleared but the page kept the OCR-down words, and so did
    QUARANTINE.tsv. Clearing it re-plans the stub with this run's words (no byte read) in the same savepoint:
    the page and the queue say ``no converter for .mp4``, and the next sync makes no commit."""
    config = _ocr_down_stub(tmp_path, meetings, monkeypatch)
    _use_ocr(monkeypatch, tmp_path)
    if gone == "media-helper":
        monkeypatch.setattr(cycle_mod.media, "engine", lambda _c, _d: None)
        monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("not-built", ""))
    else:
        config = config_with(tmp_path, meetings, "\n[convert]\nrecordings = false\n")
    heads: list[str] = []
    for mode in (None, None, CycleMode.POLL):
        assert run(config, mode=mode).exit_code == 0
        assert _ocr_down_marked(config, MEETING) in (None, ""), mode
        with Manifest(config.state_paths.db) as m:
            assert loop_mod._unpublished(m, config.sources).recording == {}, mode
        assert "recording" not in _recording_words(config), mode
        fm, _body = _recording_page(config, MEETING)
        assert fm["reason"] == "no converter for .mp4", (mode, fm)  # never the OCR-down words (C2511)
        assert _quarantine_reason(config, MEETING) == "no converter for .mp4", mode
        heads.append(gitops.run_git(config.docs_repo, "rev-parse", "HEAD").stdout.strip())
    assert heads[1] == heads[0], "the second sync makes no commit"


def test_the_ocr_down_mark_stays_while_the_recording_converter_has_not_read_the_stub_c2244(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2244's guard (makes worse True for clearing the mark whenever recordings do not wait on OCR): with the
    OCR helper back and the media helper ready, a background sync whose recording pass does not reach the stub
    leaves the mark, so status still counts the recording until the pass or a replan reads it."""
    config = _ocr_down_stub(tmp_path, meetings, monkeypatch)
    _use_ocr(monkeypatch, tmp_path)
    monkeypatch.setattr(cycle_mod._Cycle, "_recording_pass", lambda *_a, **_k: None)
    assert run(config).exit_code == 0
    assert _ocr_down_marked(config, MEETING) == "1"
    with Manifest(config.state_paths.db) as m:
        assert loop_mod._unpublished(m, config.sources).recording == {SID: 1}


def _page_state(config: Config, rel: str) -> tuple[str, bool]:
    """A recording page's ``reason:`` and whether its output row's page_sha256 is the file's (B13 round 43
    C2508 with C2443)."""
    out_path = slug.mirror_rel_path(SID, rel)
    stable = _row(config, rel).stable_id
    with Manifest(config.state_paths.db) as m:
        digests = [o.page_sha256 for o in m.outputs_for(SID, stable) if o.output_path == out_path]
    fm, _body = _recording_page(config, rel)
    on_disk = hashlib.sha256((config.docs_repo / out_path).read_bytes()).hexdigest()
    return str(fm.get("reason")), digests == [on_disk]


@pytest.mark.parametrize("put_back", [True, False], ids=["put-back", "healed-on-retry"])
def test_a_replanned_recording_that_raises_rolls_back_alone_c2249(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch, put_back: bool
) -> None:
    """B13 round 42 C2249 (ruling 155): _replan_recording_stubs planned a batch in one transaction, so a row
    that raised rolled back every row before it. Each row has a savepoint inside the batch: the rows before it
    commit (their state matches their pages), the raising row's own writes roll back, and the next sync plans
    it. A plain per-row catch would commit a raising row's half (makes worse True).

    B13 round 43 C2508 with C2443 (ruling 165): the savepoint rolled back the row but not the waiting page
    its replan had written, so the run committed a page the row no longer had, its page_sha256 stale, and the
    retry kept it, since the page already said the wait. The row's page bytes are kept before its savepoint
    and put back on rollback, so the page, its digest and the commit agree; and the retry writes a page whose
    row's digest is not the file's again (the heal, shown with the put-back turned off)."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    _fail_ocr(monkeypatch)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    other = "meetings/Contoso planning.mp4"
    stub_recording(meetings / MEETING, 10)
    stub_recording(meetings / other, 5)
    assert run(config, mode=None).exit_code == 0
    _use_ocr(monkeypatch, tmp_path)
    planned: list[str] = []
    real = cycle_mod._Cycle._recording_defer

    def defer(self: Any, src: Any, row: Any, acc: Any) -> None:
        planned.append(row.rel_path)
        real(self, src, row, acc)
        if len(planned) == 2:
            raise OSError(errno.EIO, "injected after the row's writes")

    monkeypatch.setattr(cycle_mod._Cycle, "_recording_defer", defer)
    pages = {r: (config.docs_repo / slug.mirror_rel_path(SID, r)).read_bytes() for r in (MEETING, other)}
    if not put_back:
        monkeypatch.setattr(cycle_mod._Cycle, "_put_back", lambda *_a, **_k: None)
    raised = run(config, mode=None)
    first, second = planned
    if put_back:  # the books go back with the row: only the row before it is counted as deferred
        assert [r.deferred for r in raised.sources if r.source_id == SID] == [1], raised.sources
    assert _row(config, first).state_reason == cycle_mod.RECORDING_WAITS, "the row before it commits"
    row = _row(config, second)
    assert (row.state, row.state_reason) == (RowState.REFUSED, "no converter for .mp4"), row
    wait = publish_mod.RECORDING_PASS_WAIT_REASON
    if put_back:
        assert (config.docs_repo / slug.mirror_rel_path(SID, second)).read_bytes() == pages[second]
        assert _page_state(config, second)[1], "its page went back, and its row's digest is the file's"
        stat = gitops.run_git(config.docs_repo, "show", "--stat", "--format=", "HEAD").stdout
        assert slug.mirror_rel_path(SID, second) not in stat, stat
    else:
        assert _page_state(config, second) == (wait, False)  # what the heal meets
    monkeypatch.setattr(cycle_mod._Cycle, "_recording_defer", real)
    assert run(config, mode=None).exit_code == 0
    assert _row(config, second).state_reason == cycle_mod.RECORDING_WAITS
    assert _page_state(config, second) == (wait, True), "the retry leaves the page and its digest agreeing"


def _counts_json(config: Config) -> dict[str, int]:
    """The newest run's ``runs.counts_json`` (``_Cycle._run_tally``)."""
    with Manifest(config.state_paths.db) as m:
        (raw,) = m._db.execute("SELECT counts_json FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
    counts: dict[str, int] = json.loads(raw)
    return counts


@pytest.mark.parametrize(
    "twin",
    [
        "zero-byte pass",
        "recording replan",
    ],
)
def test_a_first_read_whose_publish_fails_counts_nothing_in_either_twin_c2923(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch, twin: str
) -> None:
    """B13 round 45 C2923 (ruling 196), the twin test: the zero-byte pass and the recording replan each read a
    row under a savepoint, and each reaches ``_after_fetch``'s first-read branch, which counts the row
    converted (and its run tally's ``converted_unreadable``) before ``_publish``. The same failure, a publish
    that raises, is fed to both: the zero-byte pass puts the counts back (``_row_books`` and
    ``_restore_row_books``), so the run says nothing was converted. The recording replan, measured here at
    round 45, kept them (``converted 1`` for a row that rolled back); ruling 196 gives lane B that adoption,
    and its commit takes the xfail away. Amended 2026-11-23 (B13 round 45 lane B): the replan takes the pair,
    and both twins count nothing."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    if twin == "zero-byte pass":
        rel, before = "Contoso a.docx", content_policy.NOT_OOXML_REASON
        with monkeypatch.context() as old:
            _older_zero_byte_answers(old)
            (meetings / rel).write_bytes(b"")
            assert run(config, mode=None).exit_code == 0
        stable = _row(config, rel).stable_id
        with Manifest(config.state_paths.db) as m:
            (out,) = m.outputs_for(SID, stable)
        (config.docs_repo / out.output_path).unlink()  # not intact: the re-read is a first read
    else:
        rel, before = EMPTY_MEETING, "no converter for .mp4"
        _fail_ocr(monkeypatch)
        monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
        (meetings / rel).parent.mkdir(parents=True, exist_ok=True)
        (meetings / rel).write_bytes(b"")
        assert run(config, mode=None).exit_code == 0
        _use_ocr(monkeypatch, tmp_path)
    assert _row(config, rel).state_reason == before
    real = cycle_mod._Cycle._publish

    def raises(self: Any, src: Any, row: Any, *a: Any, **kw: Any) -> None:
        if row.rel_path == rel:
            raise OSError(errno.EIO, "injected in the row's publish")
        real(self, src, row, *a, **kw)

    monkeypatch.setattr(cycle_mod._Cycle, "_publish", raises)
    report = run(config, mode=None)
    assert "reading files again stopped: OSError" in [e for s in report.sources for e in s.errors]
    assert _row(config, rel).state_reason == before, "the row rolls back"
    counted = (
        sum(s.converted for s in report.sources),
        sum(s.unreadable for s in report.sources),
        report.read_first,
    )
    counts = _counts_json(config)
    assert counted == (0, 0, 0) and counts.get("converted") == 0, (counted, counts)
    assert not {"converted_unreadable", "reread_first"} & set(counts), counts


def test_a_settling_inbox_recording_is_not_replanned_until_it_settles_c2293(
    tmp_path: Path, local_source_dir: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 42 C2293 (ruling 155): the recording replan read the inbox's withheld files too (a row keeps
    an earlier pass's unchanged verdict), so a recording rewritten inside its quiescence window was classed
    ``empty`` or set waiting from bytes still being written. Withheld ids join the replan's and the re-read's
    skip set: the rows, pages and verdicts stay as they are while the file settles, and the next sync after it
    settles plans them (the empty one ``empty``, the other waiting)."""
    ahead = [3600 * 1_000_000_000]

    class FakeClockInbox(al.InboxArm):
        def __init__(self, cfg: Any) -> None:
            super().__init__(cfg)
            self._clock = lambda: time.time_ns() + ahead[0]
            self._sleep = lambda _s: None

    monkeypatch.setattr(cycle_mod, "InboxArm", FakeClockInbox)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    empty, clip = "Contoso empty.mp4", "Contoso clip.mp4"
    (inbox / empty).write_bytes(b"")
    stub_recording(inbox / clip, 10)
    sources = INBOX_SOURCE.format(path=inbox).replace("quiescence_s = 0", "quiescence_s = 600")
    config = config_with(tmp_path, local_source_dir, sources)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    _fail_ocr(monkeypatch)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    assert run(config, mode=None, only=["inbox"]).exit_code == 0
    pages = {
        rel: (config.docs_repo / slug.mirror_rel_path("inbox", rel)).read_bytes() for rel in (empty, clip)
    }
    for rel in (empty, clip):
        row = _row(config, rel, "inbox")
        assert (row.state, row.state_reason) == (RowState.REFUSED, "no converter for .mp4"), row
    _use_ocr(monkeypatch, tmp_path)
    ahead[0] = 0
    for rel in (empty, clip):
        os.utime(inbox / rel)  # rewritten in place: its ctime is now, inside the window
    report = run(config, mode=None, only=["inbox"])
    assert report.exit_code == 0, report
    for rel in (empty, clip):
        row = _row(config, rel, "inbox")
        assert (row.state, row.state_reason) == (RowState.REFUSED, "no converter for .mp4"), (rel, row)
        assert row.last_verdict is not Verdict.DEFERRED, row
        assert (config.docs_repo / slug.mirror_rel_path("inbox", rel)).read_bytes() == pages[rel]
    ahead[0] = 3600 * 1_000_000_000
    assert run(config, mode=None, only=["inbox"]).exit_code == 0
    fm, _body = _recording_page(config, empty, "inbox")
    assert fm["status"] == "unreadable" and fm.get("reason") == content_policy.ZERO_BYTES_REASON, fm
    assert _row(config, clip, "inbox").state_reason == cycle_mod.RECORDING_WAITS


@pytest.mark.parametrize("pending", [False, True], ids=["settled-stub", "pending-row"])
def test_a_poll_reads_no_inbox_recording_inside_its_window_c2509(
    tmp_path: Path, local_source_dir: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch, pending: bool
) -> None:
    """B13 round 43 C2509 (ruling 165): C2293's skip set held only the interactive replan, so a background
    poll still read an inbox recording the walk withheld as settling: an UNCHANGED stub was a re-read
    candidate of the recording pass, and a pending row stayed in the source's work queue. _sync_source drops
    held ids from an unforced work queue and _recording_candidates skips them, so no stage fetches the file
    inside its quiescence window; the poll after the window reads it."""
    ahead = [3600 * 1_000_000_000]
    fetched: list[str] = []

    class FakeClockInbox(al.InboxArm):
        def __init__(self, cfg: Any) -> None:
            super().__init__(cfg)
            self._clock = lambda: time.time_ns() + ahead[0]
            self._sleep = lambda _s: None

        def fetch(self, item: Any, dest_dir: Path, budget: Any) -> Any:
            fetched.append(item.rel_path)
            return super().fetch(item, dest_dir, budget)

    monkeypatch.setattr(cycle_mod, "InboxArm", FakeClockInbox)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    clip = "Contoso clip.mp4"
    stub_recording(inbox / clip, 10)
    sources = INBOX_SOURCE.format(path=inbox).replace("quiescence_s = 0", "quiescence_s = 600")
    config = config_with(tmp_path, local_source_dir, sources)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    _fail_ocr(monkeypatch)
    for _ in range(2):  # the second leaves the stub's verdict unchanged
        assert run(config, mode=None, only=["inbox"]).exit_code == 0
    page_path = config.docs_repo / slug.mirror_rel_path("inbox", clip)
    page = page_path.read_bytes()
    row = _row(config, clip, "inbox")
    assert (row.state, row.state_reason) == (RowState.REFUSED, "no converter for .mp4"), row
    assert row.last_verdict is Verdict.UNCHANGED, row
    sid = row.stable_id
    if pending:
        with Manifest(config.state_paths.db) as m:
            m.set_verdict("inbox", sid, Verdict.MAYBE_CHANGED)
    _use_ocr(monkeypatch, tmp_path)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    ahead[0] = 0
    os.utime(inbox / clip)  # rewritten in place: its ctime is now, inside the window
    fetched.clear()
    rec.worked.clear()
    assert run(config, mode=CycleMode.POLL, only=["inbox"]).exit_code == 0
    assert fetched == [] and rec.worked == [], (fetched, rec.worked)
    after = _row(config, clip, "inbox")
    assert (after.state, after.state_reason) == (RowState.REFUSED, "no converter for .mp4"), after
    want = Verdict.MAYBE_CHANGED if pending else Verdict.UNCHANGED
    assert after.last_verdict is want, after
    assert page_path.read_bytes() == page
    ahead[0] = 3600 * 1_000_000_000
    assert run(config, mode=CycleMode.POLL, only=["inbox"]).exit_code == 0
    assert fetched and rec.worked, (fetched, rec.worked)
    assert page_path.read_bytes() != page


@pytest.mark.parametrize("kind", ["settled-stub", "pending-row", "regular-file"])
def test_materialise_reads_a_settling_inbox_file_it_names_c2645(
    tmp_path: Path, local_source_dir: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """B13 round 44 C2645 with C2705 (ruling 183): C2509's hold made _recording_candidates skip every
    withheld id, a ``materialise PATH`` run included, so a settling inbox recording the person named was
    never read while the source queue (which exempts a forced run) read a regular file. The recording pass
    applies the hold only when no paths are forced: inside the 600-second window, materialise fetches the
    recording it names, the converter runs and its row no longer waits; a regular file is the queue's twin."""
    ahead = [3600 * 1_000_000_000]
    fetched: list[str] = []

    class FakeClockInbox(al.InboxArm):
        def __init__(self, cfg: Any) -> None:
            super().__init__(cfg)
            self._clock = lambda: time.time_ns() + ahead[0]
            self._sleep = lambda _s: None

        def fetch(self, item: Any, dest_dir: Path, budget: Any) -> Any:
            fetched.append(item.rel_path)
            return super().fetch(item, dest_dir, budget)

    monkeypatch.setattr(cycle_mod, "InboxArm", FakeClockInbox)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    name = "Contoso notes.txt" if kind == "regular-file" else "Contoso clip.mp4"
    if kind == "regular-file":
        (inbox / name).write_text("The purchase order is approved.\n", encoding="utf-8")
    else:
        stub_recording(inbox / name, 10)
    sources = INBOX_SOURCE.format(path=inbox).replace("quiescence_s = 0", "quiescence_s = 600")
    config = config_with(tmp_path, local_source_dir, sources)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    _fail_ocr(monkeypatch)
    for _ in range(2):  # the second leaves the verdict unchanged
        assert run(config, mode=None, only=["inbox"]).exit_code == 0
    page_path = config.docs_repo / slug.mirror_rel_path("inbox", name)
    page = page_path.read_bytes()
    row = _row(config, name, "inbox")
    if kind == "pending-row":
        with Manifest(config.state_paths.db) as m:
            m.set_verdict("inbox", row.stable_id, Verdict.MAYBE_CHANGED)
    _use_ocr(monkeypatch, tmp_path)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    ahead[0] = 0
    os.utime(inbox / name)  # rewritten in place: its ctime is now, inside the window
    fetched.clear()
    rec.worked.clear()
    assert run(config, mode=None, materialise_paths=[inbox / name]).exit_code == 0
    assert fetched == [name], fetched
    if kind != "regular-file":
        assert rec.worked, "the recording converter ran"
        after = _row(config, name, "inbox")
        assert after.state_reason not in (cycle_mod.RECORDING_WAITS, "no converter for .mp4"), after
        assert page_path.read_bytes() != page


@pytest.mark.parametrize("known", [True, False])
def test_materialise_never_calls_a_file_it_names_withheld_or_unknown_c2813(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    """B13 round 45 C2813 (makes worse True for marking the pass complete): ``materialise PATH`` of a settling
    inbox file printed the arm's ``withheld ... (still being written?)`` alarm beside the read that converted
    it, and for a new file with no row yet ``is not a known file``. The cycle builds the withheld alarm with
    the named paths left out; a new settling file named at once reads ``is still being written (changed
    within the last 600s)``. The pass stays INCOMPLETE and an unnamed settling file is still reported."""
    ahead = [3600 * 1_000_000_000]

    class FakeClockInbox(al.InboxArm):
        def __init__(self, cfg: Any) -> None:
            super().__init__(cfg)
            self._clock = lambda: time.time_ns() + ahead[0]
            self._sleep = lambda _s: None

    monkeypatch.setattr(cycle_mod, "InboxArm", FakeClockInbox)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    name, other = "Contoso notes.txt", "Contoso draft.txt"
    if known:
        (inbox / name).write_text("The purchase order is approved.\n", encoding="utf-8")
    sources = INBOX_SOURCE.format(path=inbox).replace("quiescence_s = 0", "quiescence_s = 600")
    config = config_with(tmp_path, local_source_dir, sources)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    assert run(config, mode=None, only=["inbox"]).exit_code == 0
    ahead[0] = 0
    if known:
        os.utime(inbox / name)  # rewritten in place: inside the window
    else:
        (inbox / name).write_text("The invoice is paid.\n", encoding="utf-8")
    (inbox / other).write_text("Not named.\n", encoding="utf-8")
    report = run(config, mode=None, materialise_paths=[inbox / name])
    (box,) = [r for r in report.sources if r.source_id == "inbox"]
    assert box.enumeration_complete is False, "the walk held a file back: INCOMPLETE stays"
    withheld = [a for a in box.alarms if "withheld" in a]
    assert withheld == [
        "1 inbox item withheld: changed within the last 600s (still being written?): 'Contoso draft.txt'"
    ], box.alarms
    assert not any("not a known file" in a for a in box.alarms), box.alarms
    settling = (
        f"materialise: {name} is still being written (changed within the last 600s); run materialise again "
        "once it settles"
    )
    assert (settling in box.alarms) is not known, box.alarms
    assert not any("named by materialise" in a for a in box.alarms), "an unnamed file still says withheld"
    # B13 round 46 C3093 with C3045 (ruling 204): a dry run shows the withheld alarm as a real run does
    dry = run(config, mode=CycleMode.DRY_RUN, only=["inbox"])
    (box,) = [r for r in dry.sources if r.source_id == "inbox"]
    assert box.enumeration_complete is False, box
    assert any(a.startswith("2 inbox items withheld: ") and "'Contoso draft.txt'" in a for a in box.alarms), (
        box
    )
    # B13 round 46 C3010 (makes worse True for marking the pass complete): naming the only settling file
    # leaves INCOMPLETE and the cursor hold with no withheld alarm, so one note says why
    (inbox / other).rename(tmp_path / "draft-moved")  # moved aside, never removed
    report = run(config, mode=None, materialise_paths=[inbox / name])
    (box,) = [r for r in report.sources if r.source_id == "inbox"]
    assert box.enumeration_complete is False and box.cursor_advanced is False, box
    assert not any("withheld" in a for a in box.alarms), box.alarms
    note = (
        "1 inbox item named by materialise is inside the 600s settle window, so the listing stays "
        "INCOMPLETE and the cursor held until a sync after it settles"
    )
    # B13 round 47 C3214 with C3229 and C3259: no ``note: `` head under an alarm, and a named file with no row
    # yet is told once, by _forced_ids' line, never also counted in the settle-window line
    told = [a for a in box.alarms if name in a or "named by materialise" in a]
    assert told == ([note] if known else [settling]), box.alarms


def test_a_no_media_recording_stub_stays_uncounted_and_unplanned_c2039(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2039, C2007 (makes worse for the reason alone): with no media helper a recording's stub says `no
    converter for .mp4` and is never marked, in an OCR outage or not, so status never says it waits for a
    read nothing on this Mac can make; with no recording converter it is not planned again either."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(loop_mod.launchd, "agents_installed", lambda _c: False)
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _c, _d: None)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("not-built", ""))
    stub_recording(meetings / MEETING, 10)
    _fail_ocr(monkeypatch)
    assert run(config, mode=None).exit_code == 0
    _use_ocr(monkeypatch, tmp_path)
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _c, _d: None)
    for _ in range(2):
        row = _row(config, MEETING)
        assert (row.state, row.state_reason) == (RowState.REFUSED, "no converter for .mp4"), row
        fm, _body = _recording_page(config, MEETING)
        assert fm["reason"] == "no converter for .mp4", fm
        assert _ocr_down_marked(config, MEETING) in (None, "")
        with Manifest(config.state_paths.db) as m:
            assert loop_mod._unpublished(m, config.sources).recording == {}
        assert "recording" not in _recording_words(config)
        assert run(config, mode=None).exit_code == 0


def test_a_recording_changed_during_an_ocr_outage_carries_its_new_text_once_the_helper_works_c1641(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 39 C1641: a recording kept unread while the OCR helper fails is never compared, so one whose
    bytes changed in the outage keeps its old page only until the helper works: the first cycle after it
    reads the recording in the recording pass and its page carries the new text, never a stale transcript."""
    config = config_with(tmp_path, meetings)
    recording = stub_recording(meetings / MEETING, 10)
    assert run(config).exit_code == 0
    path = config.docs_repo / slug.mirror_rel_path(SID, MEETING)
    before = path.read_bytes()
    _fail_ocr(monkeypatch)
    monkeypatch.setattr(cycle_mod.media, "probe", lambda _c, _d: ("ready", ""))
    stub_recording(recording, 10, text="Contoso review, second cut")
    fetched = _fetches(monkeypatch)
    for mode in (CycleMode.POLL, None):
        assert run(config, mode=mode).exit_code == 0
        assert [f for f in fetched if f.endswith(".mp4")] == [] and path.read_bytes() == before, fetched
    _use_ocr(monkeypatch, tmp_path)
    assert run(config).exit_code == 0
    fm, body = _recording_page(config, MEETING)
    assert fm["status"] == "current" and "SCREEN Contoso review, second cut" in body, (fm, body)


EMPTY_MEETING = "meetings/Contoso empty.mp4"


def _empty_recording_synced(config: Config, rec: Rec) -> None:
    """One interactive sync of a zero-byte recording on this Mac: its page is the `empty` stub, read with no
    work allowance, its row waits for nothing, and no recording line asks for a background sync."""
    report = run(config, mode=None)
    assert report.exit_code == 0
    fm, _body = _recording_page(config, EMPTY_MEETING)
    assert fm["status"] == "unreadable" and fm.get("reason") == content_policy.ZERO_BYTES_REASON, fm
    row = _row(config, EMPTY_MEETING)
    assert row.state_reason != cycle_mod.RECORDING_WAITS and row.last_verdict is not Verdict.DEFERRED, row
    assert rec.opened == [] and rec.worked == [], (rec.opened, rec.worked)
    with Manifest(config.state_paths.db) as m:
        files = loop_mod._unpublished(m, config.sources)
    assert files.recording == {}, files
    assert loop_mod._recording_lines(files, background=False) == ([], [])


def test_an_interactive_sync_classes_a_zero_byte_recording_empty_c1820(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """B13 round 40 C1820 with C1806 (ruling 141): a recording is left to the recording pass by its name, so
    a zero-byte one on a Mac with no background sync waited "to be read" in every sync, and asked the person
    to install the background job for an empty file. One listed at 0 bytes, on this Mac, is fetched with a
    probe budget and, the staged copy empty, converted: `empty`, as a zero-byte image is (C1647)."""
    config = config_with(tmp_path, meetings)
    (meetings / EMPTY_MEETING).parent.mkdir(parents=True, exist_ok=True)
    (meetings / EMPTY_MEETING).write_bytes(b"")
    _empty_recording_synced(config, rec)


def test_a_zero_byte_recording_is_empty_with_the_ocr_time_used_up_c1806(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1806: past the cycle's OCR time a queue converts with the registry that has no OCR, and no recording
    converter, so an empty recording would read `no converter`; it is converted with the whole registry."""
    monkeypatch.setattr(cycle_mod, "_OCR_BUDGET_S", 0)
    config = config_with(tmp_path, meetings)
    (meetings / EMPTY_MEETING).parent.mkdir(parents=True, exist_ok=True)
    (meetings / EMPTY_MEETING).write_bytes(b"")
    _empty_recording_synced(config, rec)


def _no_recording_byte_read(monkeypatch: pytest.MonkeyPatch, staging: Path) -> dict[str, list[str]]:
    """Spies on every way a cycle reads or stages a file's bytes: ``LocalArm.fetch``, ``materialise``'s copy,
    both ``sha256_file`` names (InboxArm's second read is arm_local's) and every ``os.write`` to a file under
    ``staging``. Each list holds what it saw from now on."""
    seen: dict[str, list[str]] = {"fetch": [], "copy": [], "hash": [], "staged": []}
    real_fetch, real_copy = LocalArm.fetch, materialise._copy_once

    def fetch(self: Any, item: Any, dest: Path, budget: Any) -> Any:
        seen["fetch"].append(item.rel_path)
        return real_fetch(self, item, dest, budget)

    def copy(src: Path, tmp_fd: int, st0: Any) -> Any:
        seen["copy"].append(str(src))
        return real_copy(src, tmp_fd, st0)

    def hasher(real: Any) -> Any:
        def spy(path: Any, *a: Any, **kw: Any) -> Any:
            seen["hash"].append(str(path))
            return real(path, *a, **kw)

        return spy

    real_write = os.write

    def write(fd: int, data: Any) -> int:
        with contextlib.suppress(OSError, AttributeError):
            import fcntl  # noqa: PLC0415 - macOS only: the path an fd writes to

            where = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0].decode()  # type: ignore[attr-defined]
            if len(data) and Path(where).resolve().is_relative_to(staging.resolve()):
                seen["staged"].append(where)
        return real_write(fd, data)

    monkeypatch.setattr(LocalArm, "fetch", fetch)
    monkeypatch.setattr(materialise, "_copy_once", copy)
    monkeypatch.setattr(materialise, "sha256_file", hasher(materialise.sha256_file))
    monkeypatch.setattr(al, "sha256_file", hasher(al.sha256_file))
    monkeypatch.setattr(os, "write", write)
    return seen


@pytest.mark.parametrize("when", ["before its lstat", "between its lstat and open", "after it staged"])
@pytest.mark.parametrize("kind", ["local", "inbox"])
def test_a_recording_listed_empty_that_grows_before_its_probe_waits_with_no_byte_read_c2038(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch, when: str, kind: str
) -> None:
    """B13 round 41 C2038 with C2086 (ruling 144): the zero-byte probe fetched a recording listed at 0 bytes
    with a probe budget, which bounds downloads only, so one a recorder filled after the walk was copied and
    hashed in full inside an interactive sync (an inbox's twice) and only then discarded. The probe
    (``LocalArm.stage_if_empty``, an InboxArm's inherited) reads no byte: wherever the file grows, before its
    lstat, between the lstat and the open, or after the empty copy is staged, nothing is fetched, copied,
    hashed or written to staging, and the row waits for the recording pass, nothing converted (spec S0
    rules 4 and 5)."""
    if kind == "inbox":
        root = tmp_path / "inbox"
        root.mkdir()
        config = config_with(tmp_path, meetings, INBOX_SOURCE.format(path=root))
        sid, rel = "inbox", "Contoso empty.mp4"
    else:
        root, sid, rel = meetings, SID, EMPTY_MEETING
        config = config_with(tmp_path, meetings)
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    ino = path.stat().st_ino
    real_probe, real_open = LocalArm.stage_if_empty, os.open
    grown: list[str] = []

    def grow() -> None:
        if not grown:
            grown.append(when)
            stub_recording(path, 60)  # the recorder writes it now, same inode
            assert path.stat().st_ino == ino and path.stat().st_size

    def probe(self: Any, item: Any, dest: Path) -> Any:
        if item.rel_path == rel and when == "before its lstat":
            grow()
        return real_probe(self, item, dest)

    def opener(name: Any, flags: int, *a: Any, **kw: Any) -> int:
        target = Path(os.fsdecode(name))
        if target == path and not flags & os.O_CREAT and when == "between its lstat and open":
            grow()
        fd = real_open(name, flags, *a, **kw)
        if flags & os.O_CREAT and target.name == path.name and when == "after it staged":
            grow()  # the empty copy is staged: the recording grows before the checks after it
        return fd

    monkeypatch.setattr(LocalArm, "stage_if_empty", probe)
    monkeypatch.setattr(os, "open", opener)
    seen = _no_recording_byte_read(monkeypatch, config.state_paths.staging)
    assert run(config, mode=None).exit_code == 0
    assert grown == [when], grown
    row = _row(config, rel, sid)
    assert (row.last_verdict, row.state_reason) == (Verdict.DEFERRED, cycle_mod.RECORDING_WAITS), row
    assert rec.converts == [] and rec.worked == [] and rec.opened == [], rec.converts
    assert not (config.docs_repo / slug.mirror_rel_path(sid, rel)).exists()
    mine = {k: [v for v in vs if path.name in v] for k, vs in seen.items()}
    assert mine == {"fetch": [], "copy": [], "hash": [], "staged": []}, mine
    assert not list(config.state_paths.staging.rglob("*.mp4")), "nothing staged is left"
    assert not [p for p in config.state_paths.staging.rglob("*") if p.is_dir() and not any(p.iterdir())]


@pytest.mark.parametrize("kind", ["local", "inbox"])
def test_a_zero_byte_recording_is_classed_empty_with_no_byte_read_c2038(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """C2038 with C2086: a recording that stays at 0 bytes is still `empty` (C1820), now staged by the
    probe with no fetch, no copy and no hash, an inbox's second read included."""
    if kind == "inbox":
        root = tmp_path / "inbox"
        root.mkdir()
        config = config_with(tmp_path, meetings, INBOX_SOURCE.format(path=root))
        sid, rel = "inbox", "Contoso empty.mp4"
    else:
        root, sid, rel = meetings, SID, EMPTY_MEETING
        config = config_with(tmp_path, meetings)
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_bytes(b"")
    seen = _no_recording_byte_read(monkeypatch, config.state_paths.staging)
    assert run(config, mode=None).exit_code == 0
    fm = parse_frontmatter((config.docs_repo / slug.mirror_rel_path(sid, rel)).read_text(encoding="utf-8"))[0]
    assert fm["status"] == "unreadable" and fm.get("reason") == content_policy.ZERO_BYTES_REASON, fm
    mine = {k: [v for v in vs if Path(rel).name in v] for k, vs in seen.items()}
    assert mine == {"fetch": [], "copy": [], "hash": [], "staged": []}, mine
    assert rec.opened == [] and rec.worked == [], (rec.opened, rec.worked)


def test_a_dataless_zero_byte_recording_still_waits_c1820(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C1820: only a recording on this Mac is probed; an online-only one listed at 0 bytes is a placeholder,
    and it waits for the recording pass's download as before, never fetched in a queue."""
    config = config_with(tmp_path, meetings)
    path = meetings / EMPTY_MEETING
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    _mark_online_only(monkeypatch, path)
    fetched = _fetches(monkeypatch)
    assert run(config, mode=None).exit_code == 0
    row = _row(config, EMPTY_MEETING)
    assert row.dataless and row.state_reason == cycle_mod.RECORDING_WAITS, row
    assert EMPTY_MEETING not in fetched and rec.converts == [], fetched


def test_an_interactive_sync_starts_no_recording_and_prints_the_count(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """Ruling 5: a tool's timeout may end an interactive sync, so it reads no recording and opens no work
    allowance; the recording waits (``RECORDING_WAITS``) and its document neighbours are published.  The next
    background sync reads it."""
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 12)
    report = run(config, mode=None)
    assert report.exit_code == 0 and rec.converts == [] and rec.opened == []
    row = _row(config, MEETING)
    assert row.state_reason == cycle_mod.RECORDING_WAITS and row.last_verdict is Verdict.DEFERRED
    assert _row(config, "notes.md").last_verdict is Verdict.UNCHANGED
    assert not (config.docs_repo / slug.mirror_rel_path(SID, MEETING)).exists()
    assert run(config).exit_code == 0 and rec.opened == [cycle_mod._RECORDING_BUDGET_S]
    fm, body = _recording_page(config, MEETING)
    assert fm["status"] == "current" and "SCREEN Contoso review: Contoso weekly sync" in body
    assert _row(config, MEETING).state_reason is None and not _progress(config, MEETING)


def test_a_background_cycle_works_pieces_until_180_s_and_materialise_path_works_to_the_end(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """A background cycle works pieces of one recording at a time until 180 s of recording work is used; the
    piece in flight finishes and the next recording waits.  ``materialise PATH`` reads what it names to the
    end with no allowance."""
    config = config_with(tmp_path, meetings)
    for name in ("a.mp4", "b.mp4"):
        stub_recording(meetings / "meetings" / name, 30, piece_s=70.0)
    assert run(config).exit_code == 0
    (first,) = rec.converts  # the allowance is used up: the other one waits
    other = "b.mp4" if first == "a.mp4" else "a.mp4"
    assert rec.worked == [(first, 0), (first, 1), (first, 2)], "70 + 70 + 70 s: the third passes 180"
    assert _progress(config, f"meetings/{first}") == f"{3 * PIECE_MS} {30 * 60_000}"
    for name in (first, other):
        assert _row(config, f"meetings/{name}").state_reason == cycle_mod.RECORDING_WAITS
    rec.worked.clear()
    named = run(config, materialise_paths=[meetings / "meetings" / other])
    assert named.exit_code == 0 and rec.opened[-1] is None
    assert rec.worked == [(other, n) for n in range(6)], (
        "every piece of the named recording, none of the other"
    )
    assert _recording_page(config, f"meetings/{other}")[0]["status"] == "current"
    assert _row(config, f"meetings/{first}").state_reason == cycle_mod.RECORDING_WAITS
    assert _pieces_of(config, meetings / "meetings" / first).is_dir()
    assert not _pieces_of(config, meetings / "meetings" / other).exists()


def test_a_stored_piece_is_never_redone_and_three_cycles_equal_one_byte_for_byte(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """Spec 4.1: a recording read over three cycles reads each piece once, and its page is the page one pass
    makes; its piece folder goes once the page is in the converter cache."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 40, piece_s=70.0)
    for _ in range(3):
        assert run(config).exit_code == 0
    assert rec.worked == [("Contoso weekly sync.mp4", n) for n in range(8)]
    assert not _pieces_of(config, path).exists()
    over_three = _recording_page(config, MEETING)[1]
    other = tmp_path / "one-pass"
    other.mkdir()
    shutil.copytree(meetings, other / "meetings-source")
    one = config_with(other, other / "meetings-source")
    assert run(one, materialise_paths=[other / "meetings-source" / MEETING]).exit_code == 0
    assert _recording_page(one, MEETING)[1] == over_three, "the body; the front matter names the file"


@pytest.mark.parametrize("raised", [False, True])
def test_a_copy_of_a_finished_recording_is_read_again_in_full_once_the_index_revision_rises(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch, raised: bool
) -> None:
    """B13 round 11 M64: a finished read leaves no pieces, so the file's cache entry is all that spares a copy
    of the same bytes a second read.  The index revision is in the options (round 10 L51): once it rises, the
    copy reads every piece again, frames and sound; with the revision where it was, the copy reads none."""
    monkeypatch.setattr(
        StubRecording,
        "options",
        lambda _self: {"piece_ms": PIECE_MS, "recording_index_revision": recording_mod._INDEX_REVISION},
    )
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10)
    assert run(config).exit_code == 0
    assert rec.worked == [("Contoso weekly sync.mp4", 0), ("Contoso weekly sync.mp4", 1)]
    assert not _pieces_of(config, path).exists()
    rec.worked.clear()
    if raised:
        monkeypatch.setattr(recording_mod, "_INDEX_REVISION", recording_mod._INDEX_REVISION + 1)
    shutil.copy2(path, path.with_name("Contoso weekly sync copy.mp4"))
    assert run(config).exit_code == 0
    again = [("Contoso weekly sync copy.mp4", 0), ("Contoso weekly sync copy.mp4", 1)]
    assert rec.worked == (again if raised else [])
    assert "Contoso weekly sync" in _recording_page(config, "meetings/Contoso weekly sync copy.mp4")[1]


def test_a_piece_that_times_out_leaves_the_recording_waiting_never_failed(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """Ruling 4: a piece past its deadline is discarded and the recording waits, with no error and no
    stub; the read is counted once, and the next cycle finishes it and clears the count."""
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 15)
    rec.timeout_at.add(("Contoso weekly sync.mp4", 1))
    report = run(config)
    assert report.exit_code == 0 and source_report(report).errors == ()
    row = _row(config, MEETING)
    assert row.state is RowState.LIVE and row.state_reason == cycle_mod.RECORDING_WAITS
    assert row.last_verdict is Verdict.DEFERRED and _progress(config, MEETING) == f"{PIECE_MS} {15 * 60_000}"
    assert _record(config)["failed"] == {row.stable_id: 1}
    rec.timeout_at.clear()
    assert run(config).exit_code == 0
    assert _recording_page(config, MEETING)[0]["status"] == "current" and _record(config) == {}


def test_a_piece_stopped_in_two_cycles_settles_as_a_stub_on_both_paths(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O13: a recording whose read is killed or times out in two cycles becomes a stub that says to run
    ``agentsync materialise`` on it, whether it was being read for the first time or was a ``no converter``
    stub from before recordings were read.  Its stored pieces are kept."""
    config = config_with(tmp_path, meetings)
    first = stub_recording(meetings / "meetings/first.mp4", 15)
    rec.timeout_at.add(("first.mp4", 1))
    assert (
        run(config).exit_code == 0
        and _row(config, "meetings/first.mp4").state_reason == cycle_mod.RECORDING_WAITS
    )
    assert run(config).exit_code == 0
    fm, body = _recording_page(config, "meetings/first.mp4")
    row = _row(config, "meetings/first.mp4")
    assert row.state is RowState.QUARANTINED and row.state_reason == cycle_mod._RECORDING_STOPPED
    assert (
        fm["status"] == "unreadable"
        and "run ~/.local/bin/agentsync materialise on it from a terminal" in body
    )
    assert "first.mp4" not in cycle_mod._RECORDING_STOPPED and _pieces_of(config, first).is_dir()
    assert _progress(config, "meetings/first.mp4") == "" and row.last_verdict is Verdict.QUARANTINED
    # the stub path: a ``no converter`` stub made without a media helper, killed in two cycles
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: None)
    stub_recording(meetings / "meetings/old.mp4", 15)
    assert run(config).exit_code == 0
    assert _row(config, "meetings/old.mp4").state_reason == "no converter for .mp4"
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: rec.media)
    rec.crash_at.add(("old.mp4", 0))
    for _ in range(2):
        with pytest.raises(Crash):
            run(config)
    rec.crash_at.clear()
    converts = len(rec.converts)
    assert run(config).exit_code == 0 and len(rec.converts) == converts, "given up without a third read"
    old = _row(config, "meetings/old.mp4")
    assert old.state is RowState.QUARANTINED and old.state_reason == cycle_mod._RECORDING_STOPPED


def test_materialise_path_resumes_a_recording_given_up_after_two_kills_from_its_pieces(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """O13: ``agentsync materialise PATH`` clears the count of a recording given up after two kills and
    resumes it from the pieces stored before them."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 15)
    rec.crash_at.add(("Contoso weekly sync.mp4", 1))
    for _ in range(2):
        with pytest.raises(Crash):
            run(config)
    assert run(config).exit_code == 0
    assert _row(config, MEETING).state_reason == cycle_mod._RECORDING_STOPPED
    assert rec.worked == [("Contoso weekly sync.mp4", 0)], "piece 0 was stored before the first kill"
    rec.crash_at.clear()
    assert run(config, materialise_paths=[path]).exit_code == 0
    assert rec.worked[1:] == [("Contoso weekly sync.mp4", 1), ("Contoso weekly sync.mp4", 2)]
    row = _row(config, MEETING)
    assert row.state is RowState.LIVE and row.state_reason is None and _record(config) == {}
    assert _recording_page(config, MEETING)[0]["status"] == "current"


@pytest.mark.parametrize("stored", ["now", "before"])
def test_a_recording_given_up_under_either_stub_text_is_read_in_the_recording_pass(stored: str) -> None:
    """B13 round 5 F95: the stopped recording's stub and quarantine reason name the binary by its full path
    now. A row given up before that stores the old text; it is still a stopped recording, which the recording
    pass reads from its stored hash all the same (as the piece store's prune keeps its pieces)."""
    assert "run ~/.local/bin/agentsync materialise on it" in cycle_mod._RECORDING_STOPPED
    reason = cycle_mod._RECORDING_STOPPED if stored == "now" else cycle_mod._RECORDING_STOPPED_OLD
    row = SimpleNamespace(state=RowState.QUARANTINED, state_reason=reason)
    pass_ = SimpleNamespace(_in_recording_pass=True, forced_paths={})
    assert cycle_mod._Cycle._reads_anyway(pass_, row)  # type: ignore[arg-type]


@pytest.mark.parametrize("stored", ["now", "before"])
def test_a_recording_given_up_under_either_stub_text_keeps_its_pieces_at_the_prune(stored: str) -> None:
    """B13 round 5 F95: the other place a stopped recording's reason is compared, the piece store's prune,
    keeps the pieces under its stored hash for either text."""
    reason = cycle_mod._RECORDING_STOPPED if stored == "now" else cycle_mod._RECORDING_STOPPED_OLD
    sha, kept = "a" * 64, set[str]()
    row = SimpleNamespace(
        stable_id="1",
        name="Contoso weekly sync.mp4",
        canonical_sha256=sha,
        state=RowState.QUARANTINED,
        state_reason=reason,
        last_verdict=Verdict.QUARANTINED,
    )
    pass_ = SimpleNamespace(
        _recording_suffixes=lambda: {".mp4"},
        pieces=SimpleNamespace(pending=lambda: [sha], prune=lambda keep: kept.update(keep) or 0),
        config=SimpleNamespace(sources=[SimpleNamespace(id=SID)]),
        _recording_load=lambda _sid: SimpleNamespace(staged={}),
        manifest=SimpleNamespace(iter_items=lambda _sid, states: [row]),
        _recording=lambda _name: True,
        _save_recording=lambda _sid: None,
    )
    cycle_mod._Cycle._prune_pieces(pass_)  # type: ignore[arg-type]
    assert kept == {sha}


def test_an_ocr_helper_that_first_fails_in_the_recording_pass_has_its_alarm(
    tmp_path: Path,
    meetings: Path,
    rec: Rec,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B13 round 16 T56: an OCR helper that first failed while a recording's frames were read logged its
    WARNING, but the recording pass raised _HelperDown before any alarm was added, so the report said nothing
    and the WARNING was the only line telling the person to run scripts/install.sh. The pass now adds the
    alarm, and the WARNING is marked as one the report prints (the CLI holds it back only when it does)."""
    _use_ocr(monkeypatch, tmp_path, fail=True)
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / "meetings/a.mp4", 10, piece_s=10.0, ocr_frames=True)
    with caplog.at_level(logging.WARNING, logger=cycle_mod.__name__):
        report = run(config)
    assert source_report(report).alarms.count(cycle_mod._OCR_DOWN) == 1, source_report(report).alarms
    [down] = [r for r in caplog.records if r.getMessage() == cycle_mod._OCR_DOWN]
    assert getattr(down, cycle_mod.ECHOED_WHEN) == "alarm"


def test_a_cycle_killed_in_a_recording_loses_no_other_row(tmp_path: Path, meetings: Path, rec: Rec) -> None:
    """The recording pass runs after every source's queue, one recording per transaction: a kill in it
    loses nothing the queues settled, and the next cycle counts the killed read once."""
    config = config_with(tmp_path, meetings)
    assert run(config).exit_code == 0
    (meetings / "notes.md").write_text("# Notes\n\nContoso agenda, second draft\n", encoding="utf-8")
    (meetings / "plan.md").write_text("# Plan\n\nContoso launch\n", encoding="utf-8")
    stub_recording(meetings / MEETING, 60, piece_s=70.0)
    rec.crash_at.add(("Contoso weekly sync.mp4", 0))
    with pytest.raises(Crash):
        run(config)
    rows = _file_rows(config)
    assert (
        rows["notes.md"].last_verdict is Verdict.UNCHANGED
        and rows["plan.md"].last_verdict is Verdict.UNCHANGED
    )
    assert rows[MEETING].last_verdict is Verdict.DEFERRED
    rec.crash_at.clear()
    with Manifest(config.state_paths.db) as m:
        assert (
            json.loads(m.get_meta(cycle_mod._RECORDING_META + SID) or "{}")["reading"]
            == rows[MEETING].stable_id
        )
    assert run(config).exit_code == 0
    assert _record(config)["failed"] == {rows[MEETING].stable_id: 1}, "the kill, counted once"
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS, "three of twelve pieces read"
    assert "second draft" in page(config.docs_repo, slug.mirror_rel_path(SID, "notes.md"))[1]
    assert "Contoso launch" in page(config.docs_repo, slug.mirror_rel_path(SID, "plan.md"))[1]


def test_a_media_helper_that_fails_on_everything_costs_no_recording_its_reading(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """Spec S0 rule 8: after a MediaError the cycle asks the helper for ``--version``.  When it does not
    answer, the failure is no file's: nothing is published or counted, no further recording is staged, and
    the source's report says once to run scripts/install.sh.  When it answers, the failure is the file's."""
    config = config_with(tmp_path, meetings)
    both = ("meetings/a.mp4", "meetings/b.mp4")
    for rel in both:
        stub_recording(meetings / rel, 10, piece_s=10.0)
    rec.media_fails, rec.media.up = True, False
    report = run(config)
    assert report.exit_code == 0 and len(rec.converts) == 1 and rec.media.asked == 1
    assert source_report(report).alarms.count(cycle_mod._MEDIA_DOWN) == 1
    assert "scripts/install.sh" in cycle_mod._MEDIA_DOWN
    for rel in both:
        row = _row(config, rel)
        assert row.state_reason == cycle_mod.RECORDING_WAITS and row.last_verdict is Verdict.DEFERRED
        assert not (config.docs_repo / slug.mirror_rel_path(SID, rel)).exists()
    assert _record(config) == {}, "no read was counted against either file"
    rec.media.up = True  # the helper answers: the failure is the file's, and counts against it
    assert run(config).exit_code == 0
    assert all(_row(config, rel).state_reason == "no converter for .mp4" for rel in both)
    assert _record(config)["failed"] == {_row(config, rel).stable_id: 1 for rel in both}
    rec.media_fails = False
    assert run(config).exit_code == 0
    assert all(_recording_page(config, rel)[0]["status"] == "current" for rel in both)
    assert _record(config) == {}


def test_no_recording_is_staged_once_either_helper_is_down(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recording is read by both helpers: once the OCR helper failed on everything in this cycle, or the
    media helper stopped answering, the recording pass stages no recording (no copy, no hash)."""
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 10)
    failing = fake_engine(tmp_path / "failing-ocr", fail=True)
    monkeypatch.setattr(cycle_mod.ocr, "engine_state", lambda _convert, _cache_dir: _ocr_state(failing))
    picture(meetings / "shots" / "Contoso board.png", "Roadmap")  # the OCR helper fails on it, then a blank
    fetched = _fetches(monkeypatch)
    assert run(config).exit_code == 0
    assert "shots/Contoso board.png" in fetched and MEETING not in fetched and rec.converts == []
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS and _record(config) == {}
    _use_ocr(monkeypatch, tmp_path)
    rec.media_fails, rec.media.up = True, False
    stub_recording(meetings / "meetings/second.mp4", 10)
    fetched.clear()
    assert run(config).exit_code == 0
    assert fetched.count(MEETING) + fetched.count("meetings/second.mp4") == 1, "the second is never staged"


def test_a_no_converter_mp4_stub_is_read_in_the_recording_pass(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recording stubbed ``no converter for .mp4`` before this Mac read recordings is read once the
    converter is registered, by the recording pass of a background cycle, never by an interactive sync or
    the source's re-read pass."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: None)
    stub_recording(meetings / MEETING, 10)
    assert run(config).exit_code == 0
    row = _row(config, MEETING)
    assert row.state is RowState.REFUSED and row.state_reason == "no converter for .mp4"
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: rec.media)
    assert run(config, mode=None).exit_code == 0 and rec.converts == []
    assert run(config).exit_code == 0 and rec.converts == ["Contoso weekly sync.mp4"]
    row = _row(config, MEETING)
    assert row.state is RowState.LIVE and row.state_reason is None
    assert _recording_page(config, MEETING)[0]["status"] == "current"


def test_a_speech_engine_that_appears_without_an_upgrade_reopens_the_record(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec 4, "A speech engine appears": the operator places the models by hand, with no upgrade.  The speech
    identity is in the recording converter's ``outdated_key``, so ``_capabilities`` changes and the source's
    re-read record is opened again; the recording pass reads the recording once, and the page then carries
    speech.  A later cycle reads nothing."""
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 10)
    assert run(config).exit_code == 0 and rec.converts == ["Contoso weekly sync.mp4"]
    assert "+asr-" not in _recording_page(config, MEETING)[0]["converter"]
    with Manifest(config.state_paths.db) as m:
        before = json.loads(m.get_meta(cycle_mod._REREAD_META + SID) or "[]")[0]["for"]
    assert run(config).exit_code == 0 and len(rec.converts) == 1, "nothing changed: nothing is read"
    heard = SpeechEngine(
        Path("/nonexistent/speech"),
        Path("/nonexistent/models"),
        name="paper-speech",
        helper_version="0.1.0",
        fluidaudio="04e363c29d9a754022d602d6fe1468ab80a0f705",
        model_digest="ab" * 32,
    )
    monkeypatch.setattr(cycle_mod.speech, "engine", lambda _convert, _cache_dir: heard)
    assert run(config).exit_code == 0 and len(rec.converts) == 2, "read again once"
    with Manifest(config.state_paths.db) as m:
        after = json.loads(m.get_meta(cycle_mod._REREAD_META + SID) or "[]")[0]["for"]
    assert after != before, "the record is reopened for what this cycle can do"
    assert f"+{heard.identity}-n1" in _recording_page(config, MEETING)[0]["converter"]
    assert run(config).exit_code == 0 and len(rec.converts) == 2, "once only"


SHOTS_SOURCE = """
[[source]]
id = "shots"
kind = "local"
path = "{path}"
sentinel = "README.txt"
"""


def test_a_recording_takes_no_ocr_time_from_a_later_source(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recordings are read after every source: a recording in the first source that uses the cycle's whole
    OCR time leaves the screenshots of a later source theirs, all read by OCR in the same cycle."""
    shots = tmp_path / "shots-source"
    (shots / "board").mkdir(parents=True)
    (shots / "README.txt").write_text("sentinel\n", encoding="utf-8")
    for n in range(3):
        picture(shots / "board" / f"Contoso slide {n}.png", f"Milestone {n}")
    config = config_with(tmp_path, meetings, SHOTS_SOURCE.format(path=shots))
    stub_recording(meetings / MEETING, 10, ocr_s=10 * cycle_mod._OCR_BUDGET_S)
    assert run(config).exit_code == 0 and rec.converts == ["Contoso weekly sync.mp4"]
    for n in range(3):
        fm, body = page(config.docs_repo, slug.mirror_rel_path("shots", f"board/Contoso slide {n}.png"))
        assert fm["converter"].startswith("image-ocr@") and f"Milestone {n}" in body
    assert _run_record(config).get("ocr_deferred") is None


def test_screenshots_beside_a_pending_recording_keep_their_ocr_time(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """A recording read in part, with screenshots beside it: the screenshots are read by OCR in the cycle
    that sees them, before the recording's pieces take any of the cycle's OCR time."""
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 60, piece_s=70.0, ocr_s=cycle_mod._OCR_BUDGET_S)
    assert run(config).exit_code == 0 and _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS
    for n in range(3):
        picture(meetings / "meetings" / f"Contoso screenshot {n}.png", f"Action item {n}")
    assert run(config).exit_code == 0 and rec.converts[-1] == "Contoso weekly sync.mp4"
    for n in range(3):
        fm, body = page(config.docs_repo, slug.mirror_rel_path(SID, f"meetings/Contoso screenshot {n}.png"))
        assert fm["converter"].startswith("image-ocr@") and f"Action item {n}" in body
    assert _run_record(config).get("ocr_deferred") is None


def test_a_graph_document_in_a_later_source_converts_in_the_cycle_that_reads_a_recording(
    tmp_path: Path, meetings: Path, fixture_files: dict[str, Path], rec: Rec
) -> None:
    """A Graph document whose converter reads with OCR waits once the cycle's OCR time is used.  A
    recording in an earlier source that uses all of it is read after the Graph source, so the document
    converts in the same cycle."""
    config = config_with(tmp_path, meetings, GRAPH_SOURCE)
    drive = FakeDrive({"I1": ("Contoso brief.pdf", fixture_files["sample.pdf"].read_bytes())})
    client = GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    )
    stub_recording(meetings / MEETING, 10, ocr_s=10 * cycle_mod._OCR_BUDGET_S)
    try:
        assert run(config, client=client).exit_code == 0
    finally:
        client.close()
    assert rec.converts == ["Contoso weekly sync.mp4"]
    (brief,) = _file_rows(config, "drive").values()
    assert brief.last_verdict is Verdict.UNCHANGED and brief.state is RowState.LIVE
    assert _run_record(config).get("ocr_deferred") is None


AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"


def test_a_credential_on_screen_stubs_the_recording_with_its_keyframes(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """O7: a credential read off the screen makes the whole recording a ``contains a credential`` stub, and
    its keyframes and full text go with the page."""
    config = config_with(tmp_path, meetings)
    keyframe = (b"\xff\xd8\xff\xe0" + b"frame" * 20 + b"\xff\xd9").hex()
    sidecars = {"t000010.jpg": f"hex:{keyframe}", "full-text.txt": f"aws key {AWS_KEY}\n"}
    stub_recording(meetings / MEETING, 10, text=f"aws_access_key_id = {AWS_KEY}", sidecars=sidecars)
    assert run(config).exit_code == 0
    fm, body = _recording_page(config, MEETING)
    assert fm["reason"] == "contains a credential" and AWS_KEY not in body + str(fm)
    page_path = config.docs_repo / slug.mirror_rel_path(SID, MEETING)
    assert not [p for p in page_path.parent.rglob("*") if p.suffix in (".jpg", ".txt")]
    assert AWS_KEY not in git(config.docs_repo, "log", "-p", "--all")


def test_a_jpeg_sidecar_does_not_stub_its_recording(tmp_path: Path, meetings: Path, rec: Rec) -> None:
    """S10 rule 2: the secret scan reads pages and text sidecars only.  Bytes in a keyframe that look like a
    credential when decoded as text do not stub the recording."""
    config = config_with(tmp_path, meetings)
    keyframe = (b"\xff\xd8\xff\xe0" + f"PWd={AWS_KEY}".encode() + b"\xff\xd9").hex()
    stub_recording(
        meetings / MEETING, 10, sidecars={"t000010.jpg": f"hex:{keyframe}", "full-text.txt": "x\n"}
    )
    report = run(config)
    assert report.exit_code == 0 and report.commit_sha is not None
    fm, _body = _recording_page(config, MEETING)
    assert fm["status"] == "current" and _row(config, MEETING).state is RowState.LIVE


def test_gc_keeps_the_pieces_of_a_pending_recording_and_purge_removes_them(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """Spec 4.1: reconcile removes the piece folder of a hash no row waits on and keeps the pieces of a
    recording still being read (the converter cache's own gc never reaches the store).  Purge removing a
    purged recording's folder is governance's (``tests/test_governance.py``)."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 60, piece_s=70.0)
    assert run(config).exit_code == 0 and _pieces_of(config, path).is_dir()
    orphan = config.cache_dir / "recordings" / ("0" * 64)
    orphan.mkdir(parents=True)
    (orphan / "0000-k1").write_bytes(b"left by a recording since deleted")
    assert run(config, mode=CycleMode.RECONCILE).exit_code == 0
    assert not orphan.exists() and _pieces_of(config, path).is_dir()
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS


def test_a_policy_change_marks_no_recording(tmp_path: Path, meetings: Path, rec: Rec) -> None:
    """A recording's label cannot be read (ruling 2): its suffixes are not label-capable, so a changed
    ``[policy]`` re-screens no recording and nothing is read again for it."""
    assert not any(ext in cycle_mod._LABEL_CAPABLE for ext in RecordingConverter.extensions)
    stub_recording(meetings / MEETING, 10)
    assert run(config_with(tmp_path, meetings)).exit_code == 0 and len(rec.converts) == 1
    policy = '\n[policy]\nexclude_label_ids = ["00000000-0000-4000-8000-00000000c0de"]\n'
    config = config_with(tmp_path, meetings, policy)
    assert run(config).exit_code == 0 and len(rec.converts) == 1
    row = _row(config, MEETING)
    assert row.last_verdict is Verdict.UNCHANGED and row.state is RowState.LIVE


def _online_only(monkeypatch: pytest.MonkeyPatch, *paths: Path) -> set[int]:
    """Mock SF_DATALESS on these files (a test has no File Provider).  A file ``materialise`` reads is on this
    Mac from then on, as after a download; the returned set holds the inodes still online-only."""
    online = {p.stat().st_ino for p in paths}
    real_dataless, real_materialise = materialise.is_dataless, al.materialise

    def is_dataless(st: Any) -> bool:
        return st.st_ino in online or real_dataless(st)

    def download(src: Path, dest: Path, budget: Any, **kwargs: Any) -> Any:
        result = real_materialise(src, dest, budget, **kwargs)
        online.discard(src.stat().st_ino)
        return result

    monkeypatch.setattr(materialise, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "is_dataless", is_dataless)
    monkeypatch.setattr(al, "materialise", download)
    return online


def test_an_online_only_recording_is_downloaded_by_reconcile_outside_the_document_budget(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 1: a reconcile job downloads an online-only recording under an allowance of its own.  A run
    with no document download budget still reads it, charges nothing to the source's budget, and leaves the
    online-only document beside it for a run whose budget allows it."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10, piece_s=10.0)
    brief = meetings / "brief.md"
    brief.write_text("# Brief\n\nContoso launch plan\n", encoding="utf-8")
    online = _online_only(monkeypatch, path, brief)
    report = run(config, mode=CycleMode.RECONCILE, budget_bytes=0)
    assert report.exit_code == 0 and rec.converts == ["Contoso weekly sync.mp4"]
    assert _recording_page(config, MEETING)[0]["status"] == "current"
    assert source_report(report).materialised_bytes == 0, "the recording is not charged to the budget"
    assert online == {brief.stat().st_ino} and _row(config, "brief.md").last_verdict is Verdict.DEFERRED


def test_a_poll_cycle_and_an_interactive_sync_download_no_recording(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 3 and L9: a poll job's watchdog is too short for a download, and a tool's timeout may end an
    interactive sync, so neither downloads a recording; the reconcile job does."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10, piece_s=10.0)
    online = _online_only(monkeypatch, path)
    fetched = _fetches(monkeypatch)
    assert run(config).exit_code == 0 and run(config, mode=None).exit_code == 0
    assert MEETING not in fetched and rec.converts == [] and online == {path.stat().st_ino}
    row = _row(config, MEETING)
    assert row.dataless and row.state_reason == cycle_mod.RECORDING_WAITS
    assert row.last_verdict is Verdict.DEFERRED
    assert run(config, mode=CycleMode.RECONCILE).exit_code == 0
    assert fetched.count(MEETING) == 1 and _recording_page(config, MEETING)[0]["status"] == "current"


def test_one_recording_download_per_cycle_newest_first_and_none_past_four_gib(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At most one recording is downloaded per cycle, the newest first; one over the size limit is never
    downloaded and is counted as one that could not be (``HYDRATION_REFUSED``)."""
    monkeypatch.setattr(cycle_mod, "_RECORDING_MAX_BYTES", 2000)
    config = config_with(tmp_path, meetings)
    now = time.time()
    paths = {
        "old": stub_recording(meetings / "meetings/old.mp4", 10, piece_s=10.0),
        "new": stub_recording(meetings / "meetings/new.mp4", 10, piece_s=10.0),
        "huge": stub_recording(meetings / "meetings/huge.mp4", 10, piece_s=10.0, pad="x" * 3000),
    }
    for age, key in ((3000, "old"), (1000, "new"), (0, "huge")):
        os.utime(paths[key], (now - age, now - age))
    _online_only(monkeypatch, *paths.values())
    fetched = _fetches(monkeypatch)
    assert run(config, mode=CycleMode.RECONCILE).exit_code == 0
    assert [f for f in fetched if f.endswith(".mp4")] == ["meetings/new.mp4"]
    assert _row(config, "meetings/huge.mp4").state_reason == cycle_mod.HYDRATION_REFUSED
    assert _row(config, "meetings/old.mp4").state_reason == cycle_mod.RECORDING_WAITS
    assert run(config, mode=CycleMode.RECONCILE).exit_code == 0
    assert [f for f in fetched if f.endswith(".mp4")] == ["meetings/new.mp4", "meetings/old.mp4"]
    assert _row(config, "meetings/huge.mp4").state_reason == cycle_mod.HYDRATION_REFUSED


def test_a_recording_download_waits_for_twice_its_size_and_five_gib_free(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A download starts only while the volume keeps twice the recording's size and 5 GiB free."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10, piece_s=10.0)
    _online_only(monkeypatch, path)
    fetched = _fetches(monkeypatch)
    need = 2 * path.stat().st_size + 5 * 1024**3
    monkeypatch.setattr(cycle_mod, "_free_bytes", lambda _path: need - 1)
    assert run(config, mode=CycleMode.RECONCILE).exit_code == 0 and MEETING not in fetched
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS
    monkeypatch.setattr(cycle_mod, "_free_bytes", lambda _path: need)
    assert run(config, mode=CycleMode.RECONCILE).exit_code == 0 and fetched.count(MEETING) == 1


def test_a_download_that_fails_with_errno_89_or_passes_its_deadline_is_a_counted_finder_note_never_rule_three(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A download that passes its deadline or that the OS refuses (``errno 89``) sets ``HYDRATION_REFUSED``
    (the counted Finder note), never an error or a stub.  It is tried once more in a later reconcile, then
    only when the file's stat changes; a ``materialise PATH`` run that names it says what to do in Finder."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10, piece_s=10.0)
    _online_only(monkeypatch, path)
    copy, downloads = al.materialise, list[str]()

    def slow(src: Path, dest: Path, budget: Any, **kwargs: Any) -> Any:
        if src.suffix != ".mp4":
            return copy(src, dest, budget, **kwargs)
        downloads.append(src.name)
        time.sleep(0.5)
        raise AssertionError("past the deadline: nobody waits for this")

    def canceled(src: Path, dest: Path, budget: Any, **kwargs: Any) -> Any:
        if src.suffix != ".mp4":
            return copy(src, dest, budget, **kwargs)
        downloads.append(src.name)
        raise DatalessRefusedError(str(src), 89, "File Provider canceled the read (ECANCELED)")

    monkeypatch.setattr(cycle_mod, "_RECORDING_DEADLINE_S", 0.05)
    monkeypatch.setattr(cycle_mod, "_RECORDING_FLOOR_BPS", 10**12)
    monkeypatch.setattr(al, "materialise", slow)
    report = run(config, mode=CycleMode.RECONCILE)
    row = _row(config, MEETING)
    assert report.exit_code == 0 and source_report(report).errors == () and downloads == [path.name]
    assert row.state is RowState.DATALESS and row.state_reason == cycle_mod.HYDRATION_REFUSED
    assert row.last_verdict is Verdict.DEFERRED and rec.converts == []
    monkeypatch.setattr(al, "materialise", canceled)
    for _ in range(2):
        assert run(config, mode=CycleMode.RECONCILE).exit_code == 0
    assert len(downloads) == 2, "tried once more, then not while its stat is the same"
    assert _row(config, MEETING).state_reason == cycle_mod.HYDRATION_REFUSED
    later = time.time() + 60
    os.utime(path, (later, later))
    assert run(config, mode=CycleMode.RECONCILE).exit_code == 0 and len(downloads) == 3
    named = run(config, materialise_paths=[path])
    assert len(downloads) == 4 and cycle_mod._RECORDING_NOT_DOWNLOADED.format(path=MEETING) in (
        source_report(named).alarms
    )
    assert _row(config, MEETING).state is RowState.DATALESS, "never quarantined, never a stub"


def test_a_document_beside_an_online_only_recording_is_never_held_back(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An online-only recording never takes the source's document download budget: an online-only
    document beside it downloads in the same cycle, whatever the order of their rows."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10, piece_s=10.0)
    brief = meetings / "brief.md"
    brief.write_text("# Brief\n\nContoso launch plan\n", encoding="utf-8")
    _online_only(monkeypatch, path, brief)
    assert run(config, budget_bytes=brief.stat().st_size).exit_code == 0
    assert "Contoso launch plan" in page(config.docs_repo, slug.mirror_rel_path(SID, "brief.md"))[1]
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS and rec.converts == []


def test_a_recording_downloaded_with_its_stat_unchanged_is_read_by_the_cycle_that_sees_it(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Downloaded in Finder (only its online-only flag changes), a recording that waited, or a ``no
    converter`` stub made before recordings were read, is read by the next cycle that lists it on this Mac."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: None)
    old = stub_recording(meetings / "meetings/old.mp4", 10, piece_s=10.0)
    online = _online_only(monkeypatch, old)
    assert run(config).exit_code == 0
    assert _row(config, "meetings/old.mp4").state_reason == "no converter for .mp4"
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: rec.media)
    new = stub_recording(meetings / "meetings/new.mp4", 10, piece_s=10.0)
    online.add(new.stat().st_ino)
    assert run(config).exit_code == 0 and rec.converts == []
    assert _row(config, "meetings/new.mp4").state_reason == cycle_mod.RECORDING_WAITS
    online.clear()  # Download Now in Finder: same size, same modification time
    assert run(config).exit_code == 0 and sorted(rec.converts) == ["new.mp4", "old.mp4"]
    for rel in ("meetings/old.mp4", "meetings/new.mp4"):
        assert _recording_page(config, rel)[0]["status"] == "current"


def test_a_recording_read_while_local_keeps_its_pages_once_online_only(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recording read while it was on this Mac keeps its page once OneDrive evicts it: no reconcile and
    no ``materialise PATH`` downloads it again to read the same bytes."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10, piece_s=10.0)
    assert run(config).exit_code == 0 and rec.converts == ["Contoso weekly sync.mp4"]
    before = (config.docs_repo / slug.mirror_rel_path(SID, MEETING)).read_bytes()
    _online_only(monkeypatch, path)
    fetched = _fetches(monkeypatch)
    assert run(config, mode=CycleMode.RECONCILE).exit_code == 0
    assert run(config, materialise_paths=[path]).exit_code == 0
    assert MEETING not in fetched and rec.converts == ["Contoso weekly sync.mp4"]
    assert (config.docs_repo / slug.mirror_rel_path(SID, MEETING)).read_bytes() == before
    assert _row(config, MEETING).dataless and _row(config, MEETING).state_reason is None


def test_the_operator_verbs_reconcile_and_accept_deletions_read_and_download_no_recording(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec S0 rule 5: ``agentsync reconcile`` and ``accept-deletions`` run in RECONCILE mode but are an
    operator's runs, which a tool's timeout can end: they read no recording and download none.  Only the
    LaunchAgent's ``sync --mode`` is a background run."""
    from agentsync import cli  # noqa: PLC0415

    config = config_with(tmp_path, meetings)
    local = stub_recording(meetings / "meetings/local.mp4", 10, piece_s=10.0)
    online = stub_recording(meetings / "meetings/online.mp4", 10, piece_s=10.0)
    _online_only(monkeypatch, online)
    fetched = _fetches(monkeypatch)
    cfg = str(config.config_path)
    assert cli.main(["reconcile", "--config", cfg]) == cli.EXIT_OK
    assert cli.main(["accept-deletions", SID, "--config", cfg]) == cli.EXIT_OK
    assert rec.converts == [] and rec.opened == [] and not [f for f in fetched if f.endswith(".mp4")]
    assert _row(config, "meetings/local.mp4").state_reason == cycle_mod.RECORDING_WAITS
    assert cli.main(["sync", "--mode", "reconcile", "--config", cfg]) == cli.EXIT_OK
    assert sorted(rec.converts) == ["local.mp4", "online.mp4"] and local.is_file()


def test_a_graph_recording_is_read_to_the_end_in_the_run_that_downloaded_it(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing keeps a Graph recording's bytes for a later cycle, so the reconcile job that downloads one
    reads it to the end (one recording is under 900 s of work, the job's watchdog 14,400 s): one download,
    no second one to finish it, and the 180 s allowance does not cut it short."""
    monkeypatch.setattr(cycle_mod, "_free_bytes", lambda _path: 10**15)
    config = config_with(tmp_path, meetings, GRAPH_SOURCE)
    name = "Contoso all hands.mp4"
    body = stub_recording(tmp_path / "upload" / name, 60, piece_s=70.0).read_bytes()
    drive = FakeDrive({"I1": (name, body)})
    client = GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    )
    fetched = _fetches(monkeypatch, DriveArm)
    try:
        assert run(config, client=client, mode=CycleMode.RECONCILE).exit_code == 0
        assert run(config, client=client, mode=CycleMode.RECONCILE).exit_code == 0
    finally:
        client.close()
    assert fetched == [f"Projects/{name}"] and rec.converts == [name]
    assert rec.worked == [(name, n) for n in range(12)], "twelve pieces, 840 s of work, in one run"
    assert rec.opened[:2] == [cycle_mod._RECORDING_BUDGET_S, None]
    (row,) = _file_rows(config, "drive").values()
    assert row.state is RowState.LIVE and row.state_reason is None and row.last_verdict is Verdict.UNCHANGED


SYNC = "Contoso weekly sync.mp4"


def test_a_new_version_read_over_two_cycles_replaces_the_page_of_the_old_one(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """Ruling R1, spec 4.1: a published recording replaced by a longer one is read over two cycles, and the
    second cycle finishes the new one from its pieces; the hash the first cycle stored is never taken for
    the bytes of the page it has."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10, piece_s=10.0)
    assert run(config).exit_code == 0 and _recording_page(config, MEETING)[0]["status"] == "current"
    stub_recording(path, 30, piece_s=70.0, text="Contoso review, second cut")
    rec.worked.clear()
    assert run(config).exit_code == 0 and rec.worked == [(SYNC, n) for n in range(3)]
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS
    assert run(config).exit_code == 0 and rec.worked == [(SYNC, n) for n in range(6)]
    assert "SCREEN Contoso review, second cut" in _recording_page(config, MEETING)[1]
    assert _row(config, MEETING).state_reason is None and not _pieces_of(config, path).exists()


def test_materialise_path_reads_a_recording_given_up_after_two_time_outs(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """O13: a piece that timed out in two cycles gives the recording up with its hash stored; ``materialise
    PATH`` still reads it, from its pieces, and publishes its page."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 15)
    rec.timeout_at.add((SYNC, 1))
    for _ in range(2):
        assert run(config).exit_code == 0
    assert _row(config, MEETING).state_reason == cycle_mod._RECORDING_STOPPED
    rec.timeout_at.clear()
    converts = len(rec.converts)
    assert run(config, materialise_paths=[path]).exit_code == 0 and len(rec.converts) == converts + 1
    assert rec.worked == [(SYNC, 0), (SYNC, 1), (SYNC, 2)]
    row = _row(config, MEETING)
    assert row.state is RowState.LIVE and row.state_reason is None
    assert _recording_page(config, MEETING)[0]["status"] == "current" and _record(config) == {}


def test_materialise_path_finishes_a_no_converter_stub_the_stub_path_read_in_part(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``no converter`` stub from before recordings were read, read in part by the stub path, is read to
    the end by ``materialise PATH``: its stub is not taken for a page of the bytes the stub path hashed."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: None)
    path = stub_recording(meetings / MEETING, 30, piece_s=70.0)
    assert run(config).exit_code == 0
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: rec.media)
    assert run(config).exit_code == 0 and rec.worked == [(SYNC, n) for n in range(3)]
    assert _row(config, MEETING).state_reason == "no converter for .mp4"
    assert run(config, materialise_paths=[path]).exit_code == 0
    assert rec.worked == [(SYNC, n) for n in range(6)]
    row = _row(config, MEETING)
    assert row.state is RowState.LIVE and row.state_reason is None
    assert _recording_page(config, MEETING)[0]["status"] == "current" and _progress(config, MEETING) == ""


def test_a_recording_changed_while_the_media_helper_was_down_is_read_once_it_answers(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """Spec S0 rule 8: a new version staged in a cycle whose media helper stopped answering waits as it
    was, and the next cycle reads it: the hash that cycle stored does not stand for the old page."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10, piece_s=10.0)
    assert run(config).exit_code == 0
    stub_recording(path, 10, piece_s=10.0, text="Contoso review, second cut")
    rec.media_fails, rec.media.up = True, False
    assert run(config).exit_code == 0 and _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS
    rec.media_fails, rec.media.up = False, True
    assert run(config).exit_code == 0
    assert "SCREEN Contoso review, second cut" in _recording_page(config, MEETING)[1]
    assert _row(config, MEETING).state_reason is None


def test_a_new_version_evicted_before_it_was_read_waits_for_its_download_and_replaces_the_page(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling R1 keeps the page of the bytes it was made from, and only those: a new version that waited
    for the recording pass and was evicted before it was read waits for the recording download, and the
    reconcile job that downloads it replaces the page."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 10, piece_s=10.0)
    assert run(config).exit_code == 0
    stub_recording(path, 10, piece_s=10.0, text="Contoso review, second cut")
    assert run(config, mode=None).exit_code == 0, "an interactive sync reads no recording: it waits"
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS
    _online_only(monkeypatch, path)
    assert run(config).exit_code == 0
    row = _row(config, MEETING)
    assert row.state_reason == cycle_mod.RECORDING_WAITS and row.last_verdict is Verdict.DEFERRED
    assert run(config).exit_code == 0, "a poll cycle downloads no recording"
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS
    assert run(config, mode=CycleMode.RECONCILE).exit_code == 0
    assert "SCREEN Contoso review, second cut" in _recording_page(config, MEETING)[1]


def test_two_kills_at_different_pieces_never_give_a_recording_up(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """Spec 4.1: only two failures of the same piece give a recording up.  A long recording killed at
    piece 1 and, cycles later, at piece 7 keeps being read, and its page is published."""
    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 60, piece_s=70.0)
    rec.crash_at.add((SYNC, 1))
    with pytest.raises(Crash):
        run(config)
    rec.crash_at = {(SYNC, 7)}
    for _ in range(2):
        assert run(config).exit_code == 0
    with pytest.raises(Crash):
        run(config)
    rec.crash_at.clear()
    assert run(config).exit_code == 0
    assert _row(config, MEETING).state_reason == cycle_mod.RECORDING_WAITS, "not the O13 stub"
    assert _record(config)["failed"] == {_row(config, MEETING).stable_id: 1}
    assert run(config, materialise_paths=[path]).exit_code == 0
    assert _recording_page(config, MEETING)[0]["status"] == "current"


def test_the_pieces_of_a_first_read_killed_in_its_transaction_survive_reconcile(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """A kill on the first read rolls back the row's hash; the recording record keeps the hash it was
    staged under (committed before the read), so reconcile keeps its pieces and the next read resumes."""
    from agentsync import cli  # noqa: PLC0415

    config = config_with(tmp_path, meetings)
    path = stub_recording(meetings / MEETING, 15)
    rec.crash_at.add((SYNC, 1))
    with pytest.raises(Crash):
        run(config)
    rec.crash_at.clear()
    assert _row(config, MEETING).canonical_sha256 is None and _pieces_of(config, path).is_dir()
    assert cli.main(["reconcile", "--config", str(config.config_path)]) == cli.EXIT_OK
    assert _pieces_of(config, path).is_dir(), "an operator's reconcile reads no recording and keeps them"
    staged = hashlib.sha256(path.read_bytes()).hexdigest()
    assert _record(config)["staged"] == {_row(config, MEETING).stable_id: staged}
    assert run(config).exit_code == 0 and rec.worked == [(SYNC, 0), (SYNC, 1), (SYNC, 2)]
    assert _recording_page(config, MEETING)[0]["status"] == "current" and _record(config) == {}


def test_the_recording_allowance_is_charged_for_staging_and_a_graph_recordings_whole_read(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec S0 rule 5: the 180 s are recording work of every kind.  The staging copy counts, and so does the
    work of a Graph recording read to the end under an allowance of its own."""
    monkeypatch.setattr(cycle_mod, "_free_bytes", lambda _path: 10**15)
    config = config_with(tmp_path, meetings, GRAPH_SOURCE)
    name = "Contoso all hands.mp4"
    body = stub_recording(tmp_path / "upload" / name, 20, piece_s=70.0).read_bytes()
    drive = FakeDrive({"I1": (name, body)})
    client = GraphClient(
        FakeTokens(),
        user_agent="NONISV|test|agentsync/0",
        transport=httpx.MockTransport(drive.handler),
        sleep=lambda _s: None,
    )
    now = [0.0]
    monkeypatch.setattr(cycle_mod, "_recording_clock", lambda: now[0], raising=False)
    real_fetch = DriveArm.fetch

    def fetch(self: Any, item: Any, dest: Path, budget: Any) -> Any:
        now[0] += 30.0  # the download and the staging copy
        return real_fetch(self, item, dest, budget)

    monkeypatch.setattr(DriveArm, "fetch", fetch)
    kept: list[Allowance] = []
    opened = recording_mod.work_allowance

    @contextlib.contextmanager
    def keeping(seconds: float | None) -> Iterator[Allowance]:
        with opened(seconds) as allowance:
            kept.append(allowance)
            yield allowance

    monkeypatch.setattr(recording_mod, "work_allowance", keeping)
    try:
        assert run(config, client=client, mode=CycleMode.RECONCILE).exit_code == 0
    finally:
        client.close()
    assert rec.worked == [(name, n) for n in range(4)]
    outer, whole = kept[0], kept[1]
    assert (outer.seconds, whole.seconds) == (cycle_mod._RECORDING_BUDGET_S, None)
    assert outer.spent_s == 30.0 + 4 * 70.0 and outer.used_up


def test_a_no_converter_stub_read_in_part_is_counted_with_the_minutes_read(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec S0 rule 6: a ``no converter`` stub from before recordings were read that the stub path reads
    over several cycles is counted with the recordings still being read, with its minutes."""
    config = config_with(tmp_path, meetings)
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: None)
    stub_recording(meetings / MEETING, 30, piece_s=70.0)
    assert run(config).exit_code == 0
    monkeypatch.setattr(cycle_mod.media, "engine", lambda _convert, _cache_dir: rec.media)
    assert run(config).exit_code == 0 and _progress(config, MEETING) == f"{3 * PIECE_MS} {30 * 60_000}"
    with Manifest(config.state_paths.db) as m:
        files = loop._unpublished(m, config.sources)
    assert files.recording == {SID: 1} and (files.read_ms, files.total_ms) == (3 * PIECE_MS, 30 * 60_000)
    assert run(config).exit_code == 0 and _recording_page(config, MEETING)[0]["status"] == "current"
    with Manifest(config.state_paths.db) as m:
        assert loop._unpublished(m, config.sources).recording == {}


# ---------------------------------------------------------------------------------------------------------
# per-source counts: a file two later phases settle in one cycle is counted once (B13 round 12 N30, N39, N50)
# ---------------------------------------------------------------------------------------------------------


def _files(counts: Mapping[Verdict, int]) -> int:
    return sum(v for k, v in counts.items() if k is not Verdict.DELETION_CANDIDATE)


@pytest.mark.parametrize("case", ["labelled", "broken", "credential"])
def test_a_new_file_publish_settles_again_is_counted_once_under_that_verdict(
    tmp_path: Path, local_source_dir: Path, fixture_files: dict[str, Path], case: str
) -> None:
    """B13 round 12 N30, N50: ``_convert_and_publish`` settled a new file CHANGED and ``_publish`` then
    settled it again, REFUSED (a label rule), QUARANTINED (a file not the type its name says, a credential
    re-stub) or ERROR, so one new file read ``changed=1, refused=1``. The last settle moves the count."""
    config = config_with(tmp_path, local_source_dir, f'\n[policy]\nexclude_label_ids = ["{LABEL}"]\n')
    before = _files(run(config).sources[0].counts)
    projects = local_source_dir / "projects"
    if case == "labelled":
        label_ooxml(fixture_files["sample.docx"], projects / "Contoso Board.docx")
    elif case == "broken":
        (projects / "broken.docx").write_bytes(b"this is not a zip archive\n")
    else:
        (projects / "keys.txt").write_text(f"aws key {AWS_KEY}\n", encoding="utf-8")
    report = run(config)
    assert report.exit_code == 0, report
    (rep,) = report.sources
    final = Verdict.REFUSED if case == "labelled" else Verdict.QUARANTINED
    assert rep.counts.get(final) == 1 and Verdict.CHANGED not in rep.counts, rep.counts
    assert _files(rep.counts) == before + 1 and rep.new == 0, rep.counts


def test_a_new_recording_read_in_the_cycle_that_deferred_it_is_counted_once(
    tmp_path: Path, meetings: Path, rec: Rec
) -> None:
    """B13 round 12 N50: ``_recording_defer`` settled a new recording DEFERRED and the same poll cycle's
    recording pass settled it CHANGED, so three files read ``changed=3, deferred=1``. Round 13 O50: the count
    moved but the line still said ``1 deferred``, a file left for a later run, beside no deferred count."""
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 12)
    report = run(config)
    assert report.exit_code == 0 and rec.opened, report
    (rep,) = report.sources
    assert dict(rep.counts) == {Verdict.CHANGED: 3} and rep.new == 3, rep.counts
    assert rep.deferred == 0 and rep.deferred_online_only == 0, rep


def test_a_new_file_the_os_will_not_hydrate_is_counted_deferred(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 12 N50: a fetch refused by the OS set the row DEFERRED but never settled the count, so a new
    file refused hydration still read ``created=1``."""
    config = config_with(tmp_path, local_source_dir)
    before = _files(run(config).sources[0].counts)
    (local_source_dir / "projects" / "Evicted Memo.txt").write_text(
        "A memo from Fabrikam.\n", encoding="utf-8"
    )
    copy = al.materialise

    def refused(src: Path, dest: Path, budget: Any, **kwargs: Any) -> Any:
        if src.name == "Evicted Memo.txt":
            raise DatalessRefusedError(str(src), errno.EDEADLK, "materialisation refused (EDEADLK)")
        return copy(src, dest, budget, **kwargs)

    monkeypatch.setattr(al, "materialise", refused)
    (rep,) = run(config).sources
    assert rep.counts.get(Verdict.DEFERRED) == 1 and Verdict.CREATED not in rep.counts, rep.counts
    assert _files(rep.counts) == before + 1 and rep.deferred == 1 == rep.deferred_online_only, rep


def test_every_m66_site_names_a_page_read_that_says_neither() -> None:
    """B13 round 12 N59: round 11 M79 found the report uses its OCR probe for a stub page read that says
    neither withheld nor ``no converter``, as for one it cannot read, and corrected the ``_Mirror`` comment;
    the M66 sites still said only "cannot read". Each says both now, and the recorded M66 text has a dated
    line at §16.71 H56 and §16.96 M66."""
    from agentsync import setup_report  # noqa: PLC0415
    from agentsync.convert import registry  # noqa: PLC0415

    for doc in (
        registry.label_withheld_suffixes.__doc__,
        setup_report.quarantine_class.__doc__,
        setup_report._Mirror.withheld_for.__doc__,
    ):
        assert "says neither" in " ".join((doc or "").split()), doc
    text = (Path(__file__).parents[1] / "docs" / "design" / "CONTRACTS.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    line = (
        "Amended 2026-10-16, §16.102 N59: so does a stub whose page was read but says neither withheld nor "
        "`no converter for` (§16.97 M79)"
    )
    for head in ("**The no-converter docstrings (H56).**", "**The registry docstring says the TSV classes"):
        para = " ".join(text.split(head, 1)[1].split("\n\n", 1)[0].split())
        assert line in para, head
    assert flat.count(line) == 2


def test_the_rescreen_lines_take_their_noun_from_the_count() -> None:
    """B13 round 15 S26: STATE.md read "[policy] changed: 1 label-capable file(s) not yet re-screened ...
    their mirror pages" though the count is known."""

    class _Manifest:
        def __init__(self, left: int) -> None:
            self.left = left

        def get_meta(self, _key: str) -> str:
            return "x"

        def pending_named(self, _suffixes: object) -> int:
            return self.left

    for left, said in ((1, "1 label-capable file not yet"), (3, "3 label-capable files not yet")):
        fake = type("C", (), {"manifest": _Manifest(left)})()
        [line] = [ln for ln in cycle_mod._Cycle._rescreen_lines(fake) if ln.startswith("- [policy]")]  # type: ignore[arg-type]
        assert said in line and "(s)" not in line, line
        assert ("its mirror page reflects" if left == 1 else "their mirror pages reflect") in line, line


def test_the_run_tallys_words_on_a_later_run_name_the_wait_its_converter_leaves() -> None:
    """B13 round 19 W53: ``_run_tally``'s docstring kept "a later run with none converted the file or gave it
    up", which V75 corrected everywhere else: while the converter still cannot start, the run left the file
    unread, a wait it counts in ``converter_waiting`` since W2."""
    doc = " ".join((cycle_mod._Cycle._run_tally.__doc__ or "").split())
    assert "converted the file or gave it up;" not in doc
    assert (
        "gave it up or, while its converter still cannot start, left it unread, a wait that run counts" in doc
    )


def test_the_re_read_record_drops_the_ids_of_files_that_are_gone(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 19 W75: the re-read record's failed and tried ids left only on a read that worked, new
    bytes or a change of capabilities, and the second record kept them through one more, so a file deleted
    upstream kept its count. A file deleted upstream keeps its row as a tombstone, so the prune keys on the
    row's state: an id whose row is a tombstone or gone (a purge) leaves both records; a file still there,
    a page or a quarantined stub, keeps its count."""
    from agentsync.convert.markdown import MarkdownConverter  # noqa: PLC0415

    real = MarkdownConverter.convert

    def failing(self: Any, src: Path, *, name: str) -> Any:
        if name.startswith("Contoso stub"):
            raise RuntimeError("no such heading")
        return real(self, src, name=name)

    monkeypatch.setattr(MarkdownConverter, "convert", failing)
    names = (
        "Contoso once.md",
        "Contoso given up.md",
        "Contoso old record.md",
        "Contoso kept.md",
        "Contoso stub.md",
    )
    for name in names:
        (local_source_dir / "projects" / name).write_text(f"# {name}\n\nA page.\n", encoding="utf-8")
    for _ in range(cycle_mod._CONVERT_RETRIES + 1):  # the stub's retries done: they would forget its count
        run(sample_config)
    with Manifest(sample_config.state_paths.db) as m:
        rows = {name: m.item_by_path(SID, f"projects/{name}") for name in names}
        ids = {name: row.stable_id for name, row in rows.items() if row is not None}
        mine = json.loads(m.get_meta(cycle_mod._REREAD_META + SID) or "[]")[0]["for"]
        once, given, old, kept, stub = (ids[name] for name in names)
        m.set_meta(
            cycle_mod._REREAD_META + SID,
            cycle_mod._reread_value(
                [
                    (mine, True, {once: 1, given: cycle_mod._REREAD_ATTEMPTS, kept: 1, stub: 1}, None),
                    (
                        "an older build",
                        True,
                        {old: 1, "id-purged": cycle_mod._REREAD_ATTEMPTS, kept: 2},
                        None,
                    ),
                ]
            ),
        )
    for name in names[:3]:
        (local_source_dir / "projects" / name).unlink()
    for _ in range(4):
        run(sample_config)
    with Manifest(sample_config.state_paths.db) as m:
        states = {name: m.get_item(SID, ids[name]) for name in names}
        stored = cycle_mod._reread_records(m.get_meta(cycle_mod._REREAD_META + SID))
    assert all(states[n] is None or states[n].state is RowState.TOMBSTONE for n in names[:3]), states
    assert states["Contoso stub.md"] is not None and states["Contoso stub.md"].state is RowState.QUARANTINED
    failed = [failed for _for, _done, failed, _reading in stored]
    assert failed == [{kept: 1, stub: 1}, {kept: 2}], stored


def test_a_blank_diagram_is_a_page_and_no_quarantine_row(
    sample_config: Config, local_source_dir: Path
) -> None:
    """B13 round 19 W27: what draw.io saves for a new file (one page, no text) was the empty-output stub,
    "could not convert this source", and a QUARANTINE row; it is a current page that says it has no text."""
    rel = "projects/Contoso blank.drawio"
    (local_source_dir / rel).write_text(
        '<mxfile host="app.diagrams.net"><diagram name="Page-1" id="p1"><mxGraphModel><root>'
        '<mxCell id="0"/><mxCell id="1" parent="0"/></root></mxGraphModel></diagram></mxfile>',
        encoding="utf-8",
    )
    assert run(sample_config).exit_code == 0
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
    assert row is not None and row.state is RowState.LIVE, row
    assert rel not in (sample_config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")
    _meta, body = _mirror_page(sample_config, rel)
    assert "[no text on this page]" in body and "could not convert" not in body


def test_a_blank_diagrams_stub_an_older_build_left_is_read_again_into_a_page(
    sample_config: Config, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 19 W27, the review: an unchanged file is never converted again, so the empty-output stub an
    emitter before 1.3.0 left of a blank diagram stayed a quarantined stub. ``DiagramConverter.outdated``
    names it, and the re-read pass makes the page once."""
    from agentsync.convert import diagram  # noqa: PLC0415
    from agentsync.errors import UnreadableSourceError  # noqa: PLC0415

    rel = "projects/Contoso blank.drawio"
    (local_source_dir / rel).write_text(
        '<mxfile host="app.diagrams.net"><diagram name="Page-1" id="p1"><mxGraphModel><root>'
        '<mxCell id="0"/><mxCell id="1" parent="0"/></root></mxGraphModel></diagram></mxfile>',
        encoding="utf-8",
    )

    def older(self: Any, src: Path, *, name: str) -> Any:
        raise UnreadableSourceError(content_policy.EMPTY_OUTPUT_REASON)

    with monkeypatch.context() as m:  # what emitter 1.2.0 made of it
        m.setattr(diagram, "_EMITTER_VERSION", "1.2.0")
        m.setattr(diagram.DiagramConverter, "convert", older)
        run(sample_config)
    assert rel in (sample_config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")
    assert diagram.DiagramConverter(sample_config.convert).outdated(
        "1.2.0+python-3", content_policy.EMPTY_OUTPUT_REASON
    )
    assert not diagram.DiagramConverter(sample_config.convert).outdated(
        "1.3.0+python-3", content_policy.EMPTY_OUTPUT_REASON
    )
    assert run(sample_config).exit_code == 0
    with Manifest(sample_config.state_paths.db) as m:
        row = m.item_by_path(SID, rel)
    assert row is not None and row.state is RowState.LIVE, row
    assert rel not in (sample_config.docs_repo / "_sync" / "QUARANTINE.tsv").read_text(encoding="utf-8")
    _meta, body = _mirror_page(sample_config, rel)
    assert "[no text on this page]" in body


def test_a_page_the_secret_scan_stubs_is_counted_unreadable_once_and_named_by_its_page(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 29 C145: a file converted OK whose page the secret scan then made a credential stub was left
    out of the sync line's unreadable count, and a raw WARNING named it by its volume and inode id alone. It
    joins U once, with its own clause after the others, and an alarm names its mirror page."""
    monkeypatch.setattr(lints, "_gitleaks", lambda: None)  # the builtin rules, whatever this Mac has
    keys = "projects/Contoso keys.txt"
    (local_source_dir / keys).write_text(f"deploy key {AWS_KEY}\n", encoding="utf-8")
    with caplog.at_level(logging.DEBUG, logger="agentsync.cycle"):
        report = run(sample_config)
    (src,) = [s for s in report.sources if s.source_id == SID]
    assert (src.unreadable, src.credential_stubbed) == (1, 1), src
    at = str(slug.mirror_rel_path(SID, keys))
    assert any(at in a and "contains a credential" in a for a in src.alarms), src.alarms
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert not [w for w in warned if "quarantined: the converted page" in w], warned
    capsys.readouterr()
    cli._print_report(report)
    out = capsys.readouterr().out
    assert (
        "1 unreadable, 0 failed, 0 refused; 1 of the unreadable held back: its page contained a credential)"
        in out
    )
    assert run(sample_config).exit_code == 0


def test_two_pages_the_secret_scan_stubs_are_said_as_their_pages(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 30 C353: the sync line's credential clause said "its page" whatever the count, so two stubs
    read "2 of the unreadable held back: its page contained a credential"."""
    monkeypatch.setattr(lints, "_gitleaks", lambda: None)  # the builtin rules, whatever this Mac has
    for name in ("Contoso keys.txt", "Contoso more keys.txt"):
        (local_source_dir / "projects" / name).write_text(f"deploy key {AWS_KEY}\n", encoding="utf-8")
    report = run(sample_config)
    assert sum(s.credential_stubbed for s in report.sources) == 2, report.sources
    capsys.readouterr()
    cli._print_report(report)
    out = capsys.readouterr().out
    assert "; 2 of the unreadable held back: their pages contained a credential)" in out, out
    assert "its page contained" not in out, out


def _alarm_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, cycle_mod.ECHOED_WHEN, None) == "alarm"]


def test_a_page_the_secret_scan_stubs_is_announced_once_by_its_alarm_with_its_rule(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 30 ruling 37 (C328): a stubbed page printed its alarm and then a `warning SECRET` line
    pointing at a line the committed stub no longer has, and the alarm repeated the source id it is printed
    under. It is one alarm now, ending with the rule that hit it and no line number, logged with the very
    words the sync prints, so an interactive sync hides the held WARNING."""
    monkeypatch.setattr(lints, "_gitleaks", lambda: None)
    keys = "projects/Contoso keys.txt"
    (local_source_dir / keys).write_text(f"deploy key {AWS_KEY}\n", encoding="utf-8")
    with caplog.at_level(logging.DEBUG, logger="agentsync.cycle"):
        report = run(sample_config)
    at = str(slug.mirror_rel_path(SID, keys))
    (src,) = [s for s in report.sources if s.source_id == SID]
    capsys.readouterr()
    cli._print_report(report)
    out = capsys.readouterr().out
    assert "warning SECRET" not in out and " at line " not in out, out
    assert not [f for f in report.lint_findings if f.code == "SECRET"], report.lint_findings
    state = (sample_config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    assert "SECRET" not in state
    assert list(src.alarms) == [
        f"{at} is a `contains a credential` stub now: its converted text held one (aws-access-key)"
    ]
    assert [line for line in out.splitlines() if at in line] == [f"    alarm: {src.alarms[0]}"], out
    (record,) = _alarm_records(caplog)
    assert record.getMessage() == src.alarms[0] and cli._printed(record, report)


def test_a_key_in_a_files_name_reaches_no_output_through_its_secret_findings(
    sample_config: Config,
    local_source_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ruling 37 (C328): a file whose name and text both carry a key is stubbed and redacted, its alarm naming
    the hashed page (round 29 C145), but the first scan's findings still named the page by its key-bearing
    path, on stdout and in STATE.md. None of stdout, STATE.md or the log (err.log) holds that path now."""
    monkeypatch.setattr(lints, "_gitleaks", lambda: None)
    rel = f"projects/{AWS_KEY}.txt"
    (local_source_dir / rel).write_text(f"deploy key {AWS_KEY}\n", encoding="utf-8")
    with caplog.at_level(logging.DEBUG, logger="agentsync.cycle"):
        report = run(sample_config)
    keyed = str(slug.mirror_rel_path(SID, rel))
    (src,) = [s for s in report.sources if s.source_id == SID]
    capsys.readouterr()
    cli._print_report(report)
    out = capsys.readouterr().out
    state = (sample_config.docs_repo / "_sync" / "STATE.md").read_text(encoding="utf-8")
    logged = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)
    for said in (out, state, logged):
        assert keyed not in said and AWS_KEY.lower() not in said.lower(), said
    assert any("redacted-" in a and a.endswith("(aws-access-key)") for a in src.alarms), src.alarms


def test_a_sidecars_secret_hit_is_said_by_its_pages_alarm(
    tmp_path: Path, meetings: Path, rec: Rec, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling 37 (C328): a hit in a page's text sidecar maps to its page, so the page's alarm names the rule
    and no SECRET finding names the sidecar."""
    monkeypatch.setattr(lints, "_gitleaks", lambda: None)
    config = config_with(tmp_path, meetings)
    stub_recording(meetings / MEETING, 10, sidecars={"full-text.txt": f"aws key {AWS_KEY}\n"})
    report = run(config)
    assert report.exit_code == 0
    fm, _body = _recording_page(config, MEETING)
    assert fm["reason"] == "contains a credential"
    alarms = [a for s in report.sources for a in s.alarms]
    assert [a for a in alarms if a.endswith("its converted text held one (aws-access-key)")], alarms
    assert not [f for f in report.lint_findings if f.code == "SECRET"], report.lint_findings


def test_a_source_folder_never_enters_the_docs_repos_commit_history(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 35 C934 (ruling 103): an alarm names a source's absolute path (an empty cloud project's
    `source root <path> has zero children`, a missing sentinel's `missing under <path>`), and _commit wrote it
    into every commit body while the alarm lasted, the login and the organisation with it. The body names the
    source folder by a fixed word; the terminal's alarms and STATE.md keep the full path. A home-only pin is
    too weak (`~/Library/CloudStorage/OneDrive-Contoso/...` would pass it), so the provider folder's name is
    checked too."""
    monkeypatch.setattr(al, "file_provider_marker", lambda _p: "contoso-domain")
    provider = Path.home() / "Library" / "CloudStorage" / "OneDrive-Contoso"
    empty = provider / "Empty  Project"  # two spaces: the cut runs before commit_body collapses whitespace
    empty.mkdir(parents=True)
    sentinel_less = tmp_path / "Contoso Notes"
    sentinel_less.mkdir()
    (sentinel_less / "a.md").write_text("# A\n\nfirst\n", encoding="utf-8")
    extra = (
        f'\n[[source]]\nid = "empty-project"\nkind = "local"\npath = "{empty}"\n'
        f'\n[[source]]\nid = "notes"\nkind = "local"\npath = "{sentinel_less}"\nsentinel = "MISSING.txt"\n'
    )
    config = config_with(tmp_path, local_source_dir, extra)
    first = run(config)
    alarms = [a for s in first.sources for a in s.alarms]
    assert any("zero children" in a and str(empty) in a for a in alarms), alarms
    assert any("MISSING.txt" in a and str(sentinel_less) in a for a in alarms), alarms
    (sentinel_less / "b.md").write_text("# B\n\nsecond\n", encoding="utf-8")  # a source that changes
    run(config)
    bodies = subprocess.run(
        ["git", "-C", str(config.docs_repo), "log", "--format=%B"], capture_output=True, text=True, check=True
    ).stdout
    assert bodies.count("zero children") >= 2 and bodies.count("MISSING.txt") >= 2, bodies
    kept_out_words = (
        str(Path.home()),
        str(Path.home().resolve()),
        "OneDrive-Contoso",
        "Empty  Project",
        "Empty Project",
        str(sentinel_less),
        "Contoso Notes",
    )
    for kept_out in kept_out_words:
        assert kept_out not in bodies, (kept_out, bodies)
    assert "empty-project: source root <source folder> has zero children" in bodies, bodies
    state_md = config.layout.state_md.read_text(encoding="utf-8")
    assert f"missing under {sentinel_less.resolve()}" in state_md, state_md  # STATE.md keeps the full path


def test_the_commit_bodys_source_spellings_read_nothing_inside_the_cloud_tree_c1025(
    tmp_path: Path, local_source_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 36 C1025 (ruling 119): the C934 cut resolved each source path and its provider folder at
    every commit, alarm or not, an unguarded lstat inside the File Provider tree, where a held privacy prompt
    can hold it, under the cycle's lock. The spellings are lexical (with the other ~/Library/CloudStorage
    prefix), built only when an alarm needs them, and an alarm still commits as `<source folder>`."""
    provider = Path.home() / "Library" / "CloudStorage" / "OneDrive-Contoso"
    work = provider / "Work"
    work.mkdir(parents=True)
    src = SourceConfig(id="work", kind=SourceKind.LOCAL, path=work)
    read: list[str] = []
    real_lstat = os.lstat

    def spy(path: Any, *a: Any, **kw: Any) -> os.stat_result:
        read.append(os.fsdecode(path))
        return real_lstat(path, *a, **kw)

    monkeypatch.setattr(os, "lstat", spy)
    cut = cycle_mod._source_folder_spellings([src])
    monkeypatch.setattr(os, "lstat", real_lstat)
    inside = [r for r in read if r == str(provider) or r.startswith(f"{provider}/")]
    assert inside == [], inside
    assert str(work) in cut and str(provider) in cut, cut
    said = cycle_mod._committed_alarm(f"source root {work} has zero children", cut)
    assert said == "source root <source folder> has zero children", said
    # a commit with no alarm builds no cut at all
    config = config_with(tmp_path, local_source_dir)

    def refused(_sources: object) -> NoReturn:
        raise AssertionError("a commit with no alarm built the source spellings")

    monkeypatch.setattr(cycle_mod, "_source_folder_spellings", refused)
    report = run(config)
    assert not [a for s in report.sources for a in s.alarms], report.sources
    assert gitops.head_sha(config.docs_repo) is not None


def _ocr_state(engine: Any) -> Any:
    """``ocr.engine_state``'s answer for a cycle that finds ``engine`` (None: none, as switched off), since
    the cycle looks once through it (B13 round 36 C1101)."""
    return ocr.EngineState("ready" if engine is not None else "off", "", engine)
