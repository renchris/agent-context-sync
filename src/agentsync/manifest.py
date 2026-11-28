"""SQLite manifest: items keyed on stable identity, outputs, tombstones, cursors, runs (owner: manifest).

Contract: docs/design/CONTRACTS.md section "manifest.py".  The schema below IS the contract; change it only
together with MANIFEST_SCHEMA_VERSION and a migration (``_MIGRATIONS``, applied on open after a
``<db>.pre-v<N>`` copy, or by ``Manifest.migrate``).

Durability: the database runs in WAL mode with ``synchronous=FULL``; every public write is atomic on its own
(one statement, or an internal transaction/savepoint for multi-statement writes), and ``Manifest.transaction``
groups the per-pass snapshot (item upserts, safe-save rekeys, the pending cursor) into ONE commit.
Secrets: cursor values (delta links) are never logged; ``cursor_fingerprint`` is the only derived form shown.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import functools
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
import time
import unicodedata
import urllib.parse
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Any, NamedTuple

from agentsync import tm_exclude
from agentsync.config import SourceConfig, always_excluded
from agentsync.errors import (
    ConfigError,
    ManifestLostError,
    ManifestOpenError,
    ManifestPathError,
    ManifestSchemaError,
)
from agentsync.model import (
    PRESENT_STATES,
    ChangeOp,
    CycleMode,
    ExtraValue,
    MirrorChange,
    OutputStatus,
    PassKind,
    RowState,
    SourceItem,
    SourceKind,
    SourceState,
    TreeLookup,
    Verdict,
)
from agentsync.ops.lock import read_regular_text

_log = logging.getLogger(__name__)

MANIFEST_SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,           -- manifest_schema_version | key_schema_version | tree_sha | written_at_ns
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
  source_id            TEXT PRIMARY KEY,
  kind                 TEXT NOT NULL,                  -- SourceKind value; immutable for an id
  config_state         TEXT NOT NULL,                  -- SourceState value as last configured
  config_fingerprint   TEXT NOT NULL,                  -- sha256 of scope keys (path/drive/folder/...)
  enumeration_complete INTEGER NOT NULL DEFAULT 0,     -- set only by a finished FULL pass of the scope
  baseline_complete    INTEGER NOT NULL DEFAULT 0,     -- first full enumeration done (bootstrap over)
  last_full_run_id     INTEGER,
  last_success_run_id  INTEGER,
  breaker_tripped_at   TEXT,                           -- UTC ISO-8601, NULL = not tripped
  breaker_until        TEXT,                           -- UTC ISO-8601
  breaker_candidates   INTEGER,
  auth_state           TEXT NOT NULL DEFAULT 'ok'      -- ok | REAUTH_REQUIRED
);

CREATE TABLE IF NOT EXISTS items (
  source_id          TEXT NOT NULL REFERENCES sources(source_id),
  stable_id          TEXT NOT NULL,                    -- NEVER the path
  parent_id          TEXT,
  name               TEXT NOT NULL,
  rel_path           TEXT NOT NULL,                    -- derived, NFC, POSIX, relative to the source root
  prev_path          TEXT,                             -- previous rel_path when the last change was a rename
  is_dir             INTEGER NOT NULL DEFAULT 0,
  size               INTEGER,
  mtime_ns           INTEGER,
  ctime_ns           INTEGER,
  created_ns         INTEGER,
  ino                INTEGER,
  mode               INTEGER,
  gen_count          INTEGER,
  dataless           INTEGER NOT NULL DEFAULT 0,
  quickxor           TEXT,                             -- provider hashes: comparable only to themselves
  sha1_remote        TEXT,
  sha256_remote      TEXT,
  etag               TEXT,
  ctag               TEXT,
  content_type       TEXT,
  content_sha256     TEXT,                             -- sha256 of fetched bytes; NULL = never materialised
  canonical_sha256   TEXT,                             -- H1
  canonical_method   TEXT,
  canonical_parts    TEXT,                             -- JSON [[part, sha256], ...] sorted, OOXML only
  state              TEXT NOT NULL CHECK (state IN ('live','dataless','tombstone','quarantined','refused')),
  state_reason       TEXT,
  last_verdict       TEXT,                             -- Verdict value; DEFERRED/ERROR rows are pending work
  first_seen_run     INTEGER NOT NULL,
  last_seen_run      INTEGER NOT NULL,
  principal          TEXT,
  sensitivity_label  TEXT,
  extra_json         TEXT NOT NULL DEFAULT '{}',       -- json.dumps(extra, sort_keys=True)
  PRIMARY KEY (source_id, stable_id)
);
CREATE INDEX IF NOT EXISTS items_by_path ON items(source_id, rel_path);
CREATE INDEX IF NOT EXISTS items_by_parent ON items(source_id, parent_id);
CREATE INDEX IF NOT EXISTS items_by_canonical ON items(canonical_sha256);
CREATE INDEX IF NOT EXISTS items_by_verdict ON items(source_id, last_verdict);

CREATE TABLE IF NOT EXISTS cursors (                   -- SECRET: never exported, never in docs/
  source_id       TEXT PRIMARY KEY REFERENCES sources(source_id),
  current         TEXT,                                -- last cursor whose change set is committed in git
  current_set_at  TEXT,                                -- UTC ISO-8601
  pending         TEXT,                                -- cursor from the running cycle; promoted after commit
  pending_run_id  INTEGER,
  page_link       TEXT                                 -- @odata.nextLink of an interrupted enumeration
);

CREATE TABLE IF NOT EXISTS cache (                     -- index of the on-disk write-once converter cache
  action_key        TEXT PRIMARY KEY,
  converter_id      TEXT NOT NULL,
  converter_version TEXT NOT NULL,
  options_hash      TEXT NOT NULL,
  canonical_sha256  TEXT NOT NULL,
  status            TEXT NOT NULL,                     -- ConversionStatus value
  unit_count        INTEGER NOT NULL,
  bytes             INTEGER NOT NULL,
  created_run       INTEGER NOT NULL,
  last_used_run     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS outputs (
  output_path       TEXT PRIMARY KEY,                  -- docs-repo-relative, e.g. mirror/<source>/a/b.docx.md
  source_id         TEXT NOT NULL,
  stable_id         TEXT NOT NULL,
  unit_id           TEXT NOT NULL,                     -- whole | index | sheet:<n> | summary
  action_key        TEXT,
  rendered_sha256   TEXT,                              -- H2 (body only)
  page_sha256       TEXT,                              -- sha256 of the whole file (frontmatter + body)
  converter_id      TEXT,
  converter_version TEXT,
  options_hash      TEXT,
  status            TEXT NOT NULL
                    CHECK (status IN ('ok','failed','skipped-dataless','quarantined','refused','tombstone')),
  built_run         INTEGER NOT NULL,
  UNIQUE (source_id, stable_id, unit_id)
);
CREATE INDEX IF NOT EXISTS outputs_by_item ON outputs(source_id, stable_id);
CREATE INDEX IF NOT EXISTS outputs_by_key ON outputs(action_key);

CREATE TABLE IF NOT EXISTS tombstones (
  output_path          TEXT PRIMARY KEY,
  source_id            TEXT NOT NULL,
  stable_id            TEXT NOT NULL,
  unit_id              TEXT NOT NULL,
  deleted_at           TEXT NOT NULL,                  -- UTC date YYYY-MM-DD of the tombstoning run
  deleted_run          INTEGER NOT NULL,
  last_rendered_sha256 TEXT,
  last_commit          TEXT,                           -- git sha whose tree holds the last live content
  reap_after           TEXT NOT NULL,                  -- UTC date; reaped (file removed) on/after this
  reason               TEXT NOT NULL                   -- deleted-upstream|unit-removed|moved|retired:<why>
);

CREATE TABLE IF NOT EXISTS runs (
  run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
  mode         TEXT NOT NULL,                          -- CycleMode value
  started_at   TEXT NOT NULL,                          -- UTC ISO-8601 (run metadata, never in docs content)
  finished_at  TEXT,
  status       TEXT NOT NULL DEFAULT 'running',        -- running | ok | partial | failed | aborted
  commit_sha   TEXT,
  host         TEXT NOT NULL,
  pid          INTEGER NOT NULL,
  counts_json  TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS run_sources (
  run_id               INTEGER NOT NULL REFERENCES runs(run_id),
  source_id            TEXT NOT NULL,
  pass_kind            TEXT,                           -- PassKind value; NULL = skipped
  enumeration_complete INTEGER NOT NULL DEFAULT 0,
  cursor_reset         INTEGER NOT NULL DEFAULT 0,
  counts_json          TEXT NOT NULL DEFAULT '{}',
  skipped_reason       TEXT,
  error                TEXT,
  PRIMARY KEY (run_id, source_id)
);

CREATE TABLE IF NOT EXISTS depends (                   -- mirror of docs/DEPENDS.tsv for reverse lookups
  page       TEXT NOT NULL,                            -- docs-repo-relative topics/... path
  source     TEXT NOT NULL,                            -- docs-repo-relative mirror/... path
  pinned_sha TEXT NOT NULL,
  role       TEXT NOT NULL,
  PRIMARY KEY (page, source)
);
CREATE INDEX IF NOT EXISTS depends_by_source ON depends(source);
"""


@dataclass(frozen=True, slots=True)
class SourceRow:
    """One ``sources`` row."""

    source_id: str
    kind: SourceKind
    config_state: SourceState
    config_fingerprint: str
    enumeration_complete: bool
    baseline_complete: bool
    last_full_run_id: int | None
    last_success_run_id: int | None
    breaker_tripped_at: str | None
    breaker_until: str | None
    breaker_candidates: int | None
    auth_state: str


@dataclass(frozen=True, slots=True)
class ItemRow:
    """One ``items`` row."""

    source_id: str
    stable_id: str
    parent_id: str | None
    name: str
    rel_path: str
    prev_path: str | None
    is_dir: bool
    size: int | None
    mtime_ns: int | None
    ctime_ns: int | None
    created_ns: int | None
    ino: int | None
    mode: int | None
    gen_count: int | None
    dataless: bool
    quickxor: str | None
    sha1_remote: str | None
    sha256_remote: str | None
    etag: str | None
    ctag: str | None
    content_type: str | None
    content_sha256: str | None
    canonical_sha256: str | None
    canonical_method: str | None
    canonical_parts: tuple[tuple[str, str], ...]
    state: RowState
    state_reason: str | None
    last_verdict: Verdict | None
    first_seen_run: int
    last_seen_run: int
    principal: str | None
    sensitivity_label: str | None
    extra: Mapping[str, ExtraValue] = field(default_factory=dict, hash=False, compare=False)


@dataclass(frozen=True, slots=True)
class OutputRow:
    """One ``outputs`` row."""

    output_path: str
    source_id: str
    stable_id: str
    unit_id: str
    action_key: str | None
    rendered_sha256: str | None
    page_sha256: str | None
    converter_id: str | None
    converter_version: str | None
    options_hash: str | None
    status: OutputStatus
    built_run: int


@dataclass(frozen=True, slots=True)
class TombstoneRow:
    """One ``tombstones`` row."""

    output_path: str
    source_id: str
    stable_id: str
    unit_id: str
    deleted_at: str
    deleted_run: int
    last_rendered_sha256: str | None
    last_commit: str | None
    reap_after: str
    reason: str


@dataclass(frozen=True, slots=True)
class CursorRow:
    """One ``cursors`` row (secret: never logged, never exported; see ``cursor_fingerprint``)."""

    source_id: str
    current: str | None
    current_set_at: str | None
    pending: str | None
    pending_run_id: int | None
    page_link: str | None


@dataclass(frozen=True, slots=True)
class DependsRow:
    """One DEPENDS.tsv / ``depends`` row; paths are docs-repo-relative."""

    page: str
    source: str
    pinned_sha: str
    role: str


REDACTED_PREFIX = "[redacted: credential in name] "


def redacted_path(rel_path: str) -> str:
    """The form an item path that carries a credential takes in every committed file (a 12-hex digest)."""
    return REDACTED_PREFIX + hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:12]


def cursor_fingerprint(cursor: str | None) -> str:
    """Return the 12-hex sha256 prefix of a cursor for STATE.md (never the token itself); "-" for None."""
    if cursor is None:
        return "-"
    return hashlib.sha256(cursor.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------------------------------------
# private helpers and constants
# ---------------------------------------------------------------------------------------------------------

ALIASES_SQL = """
CREATE TABLE IF NOT EXISTS item_aliases (              -- retired stable ids (safe-save / re-identification)
  source_id  TEXT NOT NULL,
  alias_id   TEXT NOT NULL,                            -- an id the item carried before a rekey
  stable_id  TEXT NOT NULL,                            -- the item's current id
  origin     INTEGER NOT NULL DEFAULT 0,               -- 1 = the item's first id: its durable key
  PRIMARY KEY (source_id, alias_id)
);
CREATE INDEX IF NOT EXISTS item_aliases_by_item ON item_aliases(source_id, stable_id);
CREATE TABLE IF NOT EXISTS redacted_items (            -- items whose NAME/path carries a credential
  source_id  TEXT NOT NULL,
  stable_id  TEXT NOT NULL,
  PRIMARY KEY (source_id, stable_id)
);
CREATE TABLE IF NOT EXISTS run_changes (               -- a run's mirror changes, durable as they happen
  run_id     INTEGER NOT NULL,
  seq        INTEGER NOT NULL,
  op         TEXT NOT NULL,
  path       TEXT NOT NULL,
  source_id  TEXT NOT NULL,
  stable_id  TEXT NOT NULL,
  prev_path  TEXT,
  PRIMARY KEY (run_id, seq)
);
CREATE TABLE IF NOT EXISTS run_restores (              -- the mirror pages a run put back after a hand delete
  run_id     INTEGER NOT NULL,
  source_id  TEXT NOT NULL,
  path       TEXT NOT NULL,
  PRIMARY KEY (run_id, path)
);
"""
"""Additive table (created on open, no schema-version bump; an older build ignores it).

``Manifest.rekey`` records every retired id here, so a purge by any id the item ever carried reaches every
version in history, and the durable key (``origin`` = 1, else the current id) is what pages and shards name:
a same-content safe-save or a volume-UUID change moves no committed byte (design 4.1 #2, contract 5.1)."""

_MIGRATIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
  version     INTEGER PRIMARY KEY,
  description TEXT NOT NULL,
  applied_at  TEXT NOT NULL                          -- UTC ISO-8601 (state metadata, never in docs/)
);
"""


@dataclass(frozen=True, slots=True)
class _Migration:
    """One forward-only schema step; version N brings the schema from N-1 to N."""

    version: int
    description: str
    sql: str


_MIGRATIONS: tuple[_Migration, ...] = (_Migration(1, "initial schema (CONTRACTS.md section 5)", SCHEMA_SQL),)
"""Every schema step ever shipped, in order.  Append (never edit) and bump MANIFEST_SCHEMA_VERSION."""

_PENDING_VERDICTS: tuple[Verdict, ...] = (
    Verdict.CREATED,
    Verdict.MAYBE_CHANGED,
    Verdict.CHANGED,
    Verdict.DEFERRED,
    Verdict.ERROR,
)
"""Row verdicts that mean "observed but not yet published" (CONTRACTS.md section 5, pending work)."""

_PRESENT_STATES = PRESENT_STATES
"""Row states of an object that exists upstream (everything except a tombstone)."""


def present_counts_on(conn: sqlite3.Connection) -> dict[str, int]:
    """:meth:`Manifest.present_counts` over any connection to a manifest: the one copy of its query, which the
    setup report runs on its own read-only connection (a :class:`Manifest` opens read-write and may migrate;
    B13 round 16 T52, T87)."""
    states = [st.value for st in _PRESENT_STATES]
    return {
        str(r[0]): int(r[1])
        for r in conn.execute(
            "SELECT source_id, COUNT(*) FROM items WHERE is_dir = 0 "
            f"AND state IN ({', '.join('?' for _ in states)}) GROUP BY source_id ORDER BY source_id",
            states,
        ).fetchall()
    }


_EXPORT_STATES: tuple[RowState, ...] = (*_PRESENT_STATES, RowState.TOMBSTONE)

_AUTH_STATES = frozenset({"ok", "REAUTH_REQUIRED"})
_REMOVAL_KEYS = ("removed", "removed_reason")
_RUN_FINAL_STATUSES = frozenset({"ok", "partial", "failed", "aborted"})

_ITEM_COLUMNS = (
    "source_id, stable_id, parent_id, name, rel_path, prev_path, is_dir, size, mtime_ns, ctime_ns, "
    "created_ns, "
    "ino, mode, gen_count, dataless, quickxor, sha1_remote, sha256_remote, etag, ctag, content_type, "
    "content_sha256, canonical_sha256, canonical_method, canonical_parts, state, state_reason, last_verdict, "
    "first_seen_run, last_seen_run, principal, sensitivity_label, extra_json"
)
_OUTPUT_COLUMNS = (
    "output_path, source_id, stable_id, unit_id, action_key, rendered_sha256, page_sha256, converter_id, "
    "converter_version, options_hash, status, built_run"
)
_TOMBSTONE_COLUMNS = (
    "output_path, source_id, stable_id, unit_id, deleted_at, deleted_run, last_rendered_sha256, last_commit, "
    "reap_after, reason"
)
_SOURCE_COLUMNS = (
    "source_id, kind, config_state, config_fingerprint, enumeration_complete, baseline_complete, "
    "last_full_run_id, last_success_run_id, breaker_tripped_at, breaker_until, breaker_candidates, auth_state"
)

_FOLD_SQL_FUNCTION = "agentsync_fold"
UNIT_REMOVED_REASON = "unit-removed"
"""A tombstone's reason for a unit of a still-live item the run removed (publish's ``_UNIT_REMOVED``)."""
_RESET_HASHES_SQL = (
    "UPDATE items SET content_sha256 = NULL, canonical_sha256 = NULL, canonical_method = NULL, "
    "canonical_parts = NULL WHERE source_id = ? AND stable_id = ?"
)
_UPDATE_ITEM_SQL = (
    "UPDATE items SET parent_id = ?, name = ?, rel_path = ?, prev_path = ?, is_dir = ?, size = ?, "
    "mtime_ns = ?, ctime_ns = ?, ino = ?, mode = ?, gen_count = ?, created_ns = ?, dataless = ?, "
    "quickxor = ?, sha1_remote = ?, sha256_remote = ?, etag = ?, ctag = ?, content_type = ?, "
    "state = ?, state_reason = {reason}, last_verdict = ?, last_seen_run = ?, extra_json = ? "
    "WHERE source_id = ? AND stable_id = ?"
)
_REREAD_TARGETS = 200  # targets per statement: four bound values each, under SQLite's oldest limit of 999
OPTIONS_DRIFT_VERSION = "*options*"
"""The version of a re-read target that names pages built under other converter options (``cycle``'s
options-drift target, B13 round 41 C2021): its reason is ``<run>:,<hash>,<hash>,``, the run ``[convert]`` last
changed in and the options hashes a page may have; a page converted before that run (the run that made its
cache row, else its ``outputs`` row's ``built_run``) with any other hash (the cache row's, else the
``outputs`` row's) makes the file one to read again. The cache row dates it because a rename or a repair from
cache restamps ``built_run`` (``rewrite_frontmatter`` keeps it for the setup report) with the old options kept
(B13 round 42 C2243 with C2291); a page whose cache row is gone falls back to ``built_run``."""
_REREAD_SQL = (
    "WITH t(cid, ver, why, ext) AS (VALUES {values}) SELECT {columns} FROM items i "
    "WHERE i.source_id = ? AND i.is_dir = 0 AND i.dataless = 0 "
    "AND i.stable_id NOT IN (SELECT value FROM json_each(?)) AND EXISTS ("
    "SELECT 1 FROM outputs o LEFT JOIN cache c ON c.action_key = o.action_key "
    "JOIN t ON t.cid = COALESCE(c.converter_id, o.converter_id) "
    "AND (t.ver = COALESCE(c.converter_version, o.converter_version) OR t.ver = '"
    + OPTIONS_DRIFT_VERSION
    + "') "
    "WHERE o.source_id = i.source_id AND o.stable_id = i.stable_id "
    "AND length(i.name) > length(t.ext) AND substr(lower(i.name), -length(t.ext)) = t.ext "
    "AND ((t.ver = '" + OPTIONS_DRIFT_VERSION + "' AND o.status = 'ok' AND i.state = 'live' "
    "AND COALESCE(c.created_run, o.built_run) < CAST(substr(t.why, 1, instr(t.why, ':') - 1) AS INTEGER) "
    "AND instr(t.why, ',' || COALESCE(c.options_hash, o.options_hash, '') || ',') = 0) "
    "OR (t.ver != '"
    + OPTIONS_DRIFT_VERSION
    + "' AND t.why IS NULL AND o.status = 'ok' AND i.state = 'live') "
    "OR (t.why = i.state_reason AND o.status = i.state AND i.state IN ('quarantined', 'refused')) "
    "OR (t.why = i.state_reason AND t.ver = 'unavailable' AND o.status = 'failed' "
    "AND i.state = 'quarantined')))"
)
"""The files ``Manifest.reread_candidates`` and ``reread_left`` look for; the caller adds the rest of the
WHERE clause.  The cache row is joined LEFT: a page whose row is gone is judged by its ``outputs`` columns,
which costs at most one more read of the file (that read writes the row).  An options-drift target (its
version :data:`OPTIONS_DRIFT_VERSION`) names the live OK pages of its converter, at any version, converted
before the run its reason starts with (``<run>:``; ``COALESCE(c.created_run, o.built_run)``, B13 round 42
C2243) and whose options hash is none of the ``,``-delimited hashes after it (B13 round 41 C2021)."""
_INSERT_ITEM_SQL = (
    "INSERT INTO items (source_id, stable_id, parent_id, name, rel_path, prev_path, is_dir, "
    "size, mtime_ns, ctime_ns, created_ns, ino, mode, gen_count, dataless, quickxor, "
    "sha1_remote, sha256_remote, etag, ctag, content_type, state, last_verdict, first_seen_run, "
    "last_seen_run, extra_json) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
    "?, ?, ?, ?, ?, ?, ?, ?)"
)


def _key_schema_version() -> int:
    """The converter cache's KEY_SCHEMA_VERSION (imported lazily: a constant, not a call into convert)."""
    from agentsync.convert.cache import KEY_SCHEMA_VERSION  # noqa: PLC0415 - lazy: keep manifest import light

    return KEY_SCHEMA_VERSION


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _fold(text: str | None) -> str | None:
    """NFC + casefold key, the same notion of 'same path' APFS (case-insensitive) applies."""
    if text is None:
        return None
    return _nfc(_nfc(text).casefold())


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp; naive values are taken as UTC."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _check_date(value: str, what: str) -> None:
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{what} must be a UTC date YYYY-MM-DD, got {value!r}") from None
    if len(value) != 10:
        raise ValueError(f"{what} must be a UTC date YYYY-MM-DD, got {value!r}")


def _check_sha256(value: str, what: str) -> None:
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError(f"{what} must be 64 lowercase hex chars")


@functools.cache
def _encoder() -> json.JSONEncoder:
    """One deterministic encoder: ``json.dumps`` with non-default options builds a new one per call."""
    return json.JSONEncoder(sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _json_dumps(obj: object) -> str:
    return _encoder().encode(obj)


def _opt_bool(value: Any) -> bool:
    return bool(value)


_VERDICT_BY_VALUE: Mapping[str, Verdict] = MappingProxyType({v.value: v for v in Verdict})
_STATE_BY_VALUE: Mapping[str, RowState] = MappingProxyType({s.value: s for s in RowState})
_EMPTY_JSON = frozenset({"", "{}", "[]"})
_ID_CHUNK = (
    900  # stable ids per ``IN (...)`` query (SQLite's default host-parameter limit is 999 on old builds)
)


def _extra_from_json(raw: str | None) -> dict[str, ExtraValue]:
    if raw is None or raw in _EMPTY_JSON:
        return {}
    value: dict[str, ExtraValue] = json.loads(raw)
    return value


class SourcePass(NamedTuple):
    """A source's newest ``run_sources`` row (``Manifest.last_source_pass``)."""

    pass_kind: PassKind | None  # None: the source was skipped (``skipped_reason``) or failed before a scan
    enumeration_complete: bool
    skipped_reason: str | None
    error: str | None
    # its ``counts_json`` ``error``: files that run could not open, each with its ``error:`` line (C3721)
    unopened: int = 0


class _ObservedRow(NamedTuple):
    """The columns phase 1 compares an observation against (``Manifest.observation_index``).

    Field names match ``ItemRow`` so the classifier reads either; building one costs a fraction of an
    ``ItemRow`` (no JSON parts, no enum construction beyond two dict lookups), which is what lets a no-op
    pass over 100k rows skip the full row decode.
    """

    stable_id: str
    parent_id: str | None
    name: str
    rel_path: str
    is_dir: bool
    size: int | None
    mtime_ns: int | None
    ctime_ns: int | None
    created_ns: int | None
    ino: int | None
    mode: int | None
    gen_count: int | None
    dataless: bool
    quickxor: str | None
    sha1_remote: str | None
    sha256_remote: str | None
    etag: str | None
    ctag: str | None
    content_type: str | None
    content_sha256: str | None
    state: RowState
    last_verdict: Verdict | None
    extra: Mapping[str, ExtraValue]


def _scope_fingerprint(src: SourceConfig) -> str:
    """sha256 over every key that defines WHAT a source enumerates; a change invalidates cursor and listing.

    Beyond path/drive/folder/mailbox/team/channel this includes include/exclude globs (a widened scope must be
    re-enumerated or a delta cursor would never report the newly included items), the globs a local arm
    drops whatever ``exclude`` says (when they grow, the files they now hide retire as a scope change rather
    than tombstone as deleted upstream with a purge queued) and the principal (a delegated view is per
    principal; another principal's cursor is not ours).
    """
    scope: dict[str, object] = {
        "kind": src.kind.value,
        "path": str(src.path) if src.path is not None else None,
        "drive_id": src.drive_id,
        "site": src.site,
        "folder": src.folder,
        "mailbox": src.mailbox,
        "team_id": src.team_id,
        "channel_id": src.channel_id,
        "include": list(src.include),
        "exclude": list(src.exclude),
        "principal": src.principal,
    }
    if always := always_excluded(src.kind):
        scope["always_excluded"] = list(always)
    return hashlib.sha256(_json_dumps(scope).encode("utf-8")).hexdigest()


def _item_from_row(r: sqlite3.Row) -> ItemRow:
    """Decode one ``SELECT {_ITEM_COLUMNS}`` row (positional: name lookups on sqlite3.Row are O(columns))."""
    (
        source_id,
        stable_id,
        parent_id,
        name,
        rel_path,
        prev_path,
        is_dir,
        size,
        mtime_ns,
        ctime_ns,
        created_ns,
        ino,
        mode,
        gen_count,
        dataless,
        quickxor,
        sha1_remote,
        sha256_remote,
        etag,
        ctag,
        content_type,
        content_sha256,
        canonical_sha256,
        canonical_method,
        canonical_parts,
        state,
        state_reason,
        last_verdict,
        first_seen_run,
        last_seen_run,
        principal,
        sensitivity_label,
        extra_json,
    ) = tuple(r)
    if canonical_parts is None or canonical_parts in _EMPTY_JSON:
        parts: tuple[tuple[str, str], ...] = ()
    else:
        parts = tuple((str(p[0]), str(p[1])) for p in json.loads(canonical_parts))
    return ItemRow(
        source_id,
        stable_id,
        parent_id,
        name,
        rel_path,
        prev_path,
        bool(is_dir),
        size,
        mtime_ns,
        ctime_ns,
        created_ns,
        ino,
        mode,
        gen_count,
        bool(dataless),
        quickxor,
        sha1_remote,
        sha256_remote,
        etag,
        ctag,
        content_type,
        content_sha256,
        canonical_sha256,
        canonical_method,
        parts,
        _STATE_BY_VALUE[state],
        state_reason,
        None if last_verdict is None else _VERDICT_BY_VALUE[last_verdict],
        first_seen_run,
        last_seen_run,
        principal,
        sensitivity_label,
        _extra_from_json(extra_json),
    )


_OBSERVED_COLUMNS = (
    "stable_id, parent_id, name, rel_path, is_dir, size, mtime_ns, ctime_ns, created_ns, ino, mode, "
    "gen_count, dataless, quickxor, sha1_remote, sha256_remote, etag, ctag, content_type, content_sha256, "
    "state, last_verdict, extra_json"
)


def _observed_from_tuple(t: tuple[Any, ...]) -> _ObservedRow:
    verdict = t[21]
    return _ObservedRow(
        t[0],
        t[1],
        t[2],
        t[3],
        bool(t[4]),
        t[5],
        t[6],
        t[7],
        t[8],
        t[9],
        t[10],
        t[11],
        bool(t[12]),
        t[13],
        t[14],
        t[15],
        t[16],
        t[17],
        t[18],
        t[19],
        _STATE_BY_VALUE[t[20]],
        None if verdict is None else _VERDICT_BY_VALUE[verdict],
        _extra_from_json(t[22]),
    )


def _output_from_row(r: sqlite3.Row) -> OutputRow:
    return OutputRow(
        output_path=r["output_path"],
        source_id=r["source_id"],
        stable_id=r["stable_id"],
        unit_id=r["unit_id"],
        action_key=r["action_key"],
        rendered_sha256=r["rendered_sha256"],
        page_sha256=r["page_sha256"],
        converter_id=r["converter_id"],
        converter_version=r["converter_version"],
        options_hash=r["options_hash"],
        status=OutputStatus(r["status"]),
        built_run=r["built_run"],
    )


def _tombstone_from_row(r: sqlite3.Row) -> TombstoneRow:
    return TombstoneRow(
        output_path=r["output_path"],
        source_id=r["source_id"],
        stable_id=r["stable_id"],
        unit_id=r["unit_id"],
        deleted_at=r["deleted_at"],
        deleted_run=r["deleted_run"],
        last_rendered_sha256=r["last_rendered_sha256"],
        last_commit=r["last_commit"],
        reap_after=r["reap_after"],
        reason=r["reason"],
    )


def _source_from_row(r: sqlite3.Row) -> SourceRow:
    return SourceRow(
        source_id=r["source_id"],
        kind=SourceKind(r["kind"]),
        config_state=SourceState(r["config_state"]),
        config_fingerprint=r["config_fingerprint"],
        enumeration_complete=_opt_bool(r["enumeration_complete"]),
        baseline_complete=_opt_bool(r["baseline_complete"]),
        last_full_run_id=r["last_full_run_id"],
        last_success_run_id=r["last_success_run_id"],
        breaker_tripped_at=r["breaker_tripped_at"],
        breaker_until=r["breaker_until"],
        breaker_candidates=r["breaker_candidates"],
        auth_state=r["auth_state"],
    )


ACCESS_ERRNOS = frozenset({errno.EACCES, errno.EPERM, errno.EROFS})
"""The errnos of a file or folder this account may not open or write: its owner, its mode, a read-only volume.
Only these get the access fix (:class:`ManifestOpenError`; B13 round 20 X49)."""


LOST_MANIFEST = "is missing, but heartbeat.json records earlier passes"
"""What doctor's state_dir.manifest FAIL and every refused open say of a lost manifest
(:func:`manifest_lost`)."""

LOST_MANIFEST_UNREAD = (
    "is missing, and heartbeat.json beside it cannot be read, so earlier passes cannot be ruled out"
)
""":data:`LOST_MANIFEST` when heartbeat.json is there but cannot be read (damaged JSON, a fifo, a folder, a
link that reaches no file, a mode): still lost, never a first start (B13 round 27 P111; ruling 17)."""

LOST_MANIFEST_EMPTY = "is empty or too short to be a manifest, but heartbeat.json records earlier passes"
""":data:`LOST_MANIFEST` of a regular file shorter than SQLite's 100-byte header (0 or 1 byte, a cut-short
copy): SQLite opens 0 or 1 byte as a new empty database, so a sync started a new manifest over the history
with no word, and a queued purge ran blind and erased a current page (B13 round 28 I92). No manifest that went
through :func:`_connect` is that short: WAL mode writes page 1 (4096 bytes) at once. Its fix is the damaged
manifest's (``doctor.MANIFEST_FIX``: restore it, or move it aside and heartbeat.json with it), since a 2 to 99
byte file left in place stops the next sync on "file is not a database"."""

LOST_MANIFEST_EMPTY_UNREAD = (
    "is empty or too short to be a manifest, and heartbeat.json beside it cannot be read, so earlier passes "
    "cannot be ruled out"
)
""":data:`LOST_MANIFEST_EMPTY` beside a heartbeat.json that cannot be read (B13 round 28 I92, as P111)."""

LOST_MANIFEST_SHORT = (LOST_MANIFEST_EMPTY, LOST_MANIFEST_EMPTY_UNREAD)
"""The lost words of a manifest that is there but too short (:data:`LOST_MANIFEST_EMPTY`)."""

LOST_MANIFEST_WORDS = (LOST_MANIFEST, LOST_MANIFEST_UNREAD, *LOST_MANIFEST_SHORT)
"""Every ending of a lost manifest's line, for the readers that key on it."""

MANIFEST_MIN_BYTES = 100
"""SQLite's header size: a regular file shorter than this where the manifest belongs is no manifest that ever
synced (:data:`LOST_MANIFEST_EMPTY`)."""


def manifest_lost(db_path: Path) -> bool:
    """Whether the manifest is lost (:func:`lost_words`)."""
    return lost_words(db_path) is not None


def lost_words(db_path: Path) -> str | None:
    """:data:`LOST_MANIFEST` when the manifest is missing while ``heartbeat.json`` beside it records an
    earlier pass (a source with a ``last_success_at``, or a ``run_id`` of 1 or more): a manifest lost from a
    Mac that has synced, which a new one would quietly replace, converting every file again and forgetting the
    deletions, the breaker's suspended removals and the archive (B13 round 23 A29). Keyed on the state folder
    alone: a docs repo restored onto a new Mac, with no heartbeat, is a first sync. A heartbeat.json that is
    there but cannot be read (not a regular file, not JSON, not an object, refused) cannot rule earlier passes
    out: :data:`LOST_MANIFEST_UNREAD`, the same person's fix, never a new manifest started over it (B13 round
    27 P111: a damaged heartbeat read as no record, and the sync started one with no word to the person).
    None otherwise: a readable heartbeat with no pass, or none there, is a first start. A heartbeat.json that
    is a link to nothing is one that cannot be read, never none there: agentsync renames a regular file there,
    so a person made the link (B13 round 29 C118: step 2 started a new manifest unasked). A regular file, or a
    link to one, shorter than :data:`MANIFEST_MIN_BYTES` beside such a heartbeat is lost too,
    :data:`LOST_MANIFEST_EMPTY` (B13 round 28 I92): SQLite opens what the link reaches, so 0 bytes behind a
    link built a new manifest in the target (B13 round 29 C202). install.sh's inlined copies read it so."""
    short = False
    try:
        st = db_path.lstat()
        if stat.S_ISLNK(st.st_mode):
            # a symlink to a missing file is a missing manifest: a sync would start a new one through it, the
            # A29 hazard by a link (B13 round 24 B64); to a short regular file, as that file (C202)
            st = db_path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size >= MANIFEST_MIN_BYTES:
            return None
        short = True  # SQLite opens 0 or 1 byte as a new database: judged by the heartbeat below (I92)
    except (
        FileNotFoundError,
        NotADirectoryError,
    ):  # a link through a file is to nothing too (B13 round 26 E45)
        pass
    except OSError:
        return None
    if not os.access(db_path.parent, os.R_OK | os.W_OK | os.X_OK):
        return None  # a folder this account cannot use (a mode, a read-only volume): its refusal comes first
    heartbeat = db_path.parent / "heartbeat.json"
    try:
        heartbeat.lstat()
    except OSError:  # none there: a first start
        return None
    try:  # never a plain read: a fifo there hung status (B13 round 25 D46)
        text = read_regular_text(heartbeat)
        data = json.loads(text) if text is not None else None
    except (OSError, ValueError):  # there, but no read: earlier passes cannot be ruled out (P111)
        return LOST_MANIFEST_EMPTY_UNREAD if short else LOST_MANIFEST_UNREAD
    if text is None:  # a link to nothing (the lstat found the link): no read, never a first start (C118)
        return LOST_MANIFEST_EMPTY_UNREAD if short else LOST_MANIFEST_UNREAD
    if not isinstance(data, dict):
        return LOST_MANIFEST_EMPTY_UNREAD if short else LOST_MANIFEST_UNREAD
    passed = any(
        isinstance(entry, dict)
        and (
            bool(entry.get("last_success_at")) or (type(entry.get("run_id")) is int and entry["run_id"] >= 1)
        )
        for entry in data.values()
    )
    if not passed:
        return None
    return LOST_MANIFEST_EMPTY if short else LOST_MANIFEST


def lost_error(db_path: Path, lost: str) -> ManifestLostError:
    """The one :class:`ManifestLostError` of a lost manifest (``lost``, :func:`lost_words`): errno EINVAL for
    a file that is there but too short (:data:`LOST_MANIFEST_SHORT`), ENOENT for a missing one; every raise
    site builds it here, so they never drift (B13 round 29 C179, C192)."""
    code = errno.EINVAL if lost in LOST_MANIFEST_SHORT else errno.ENOENT
    return ManifestLostError(f"{db_path} {lost}", code, reason=lost)


class ManifestBusyError(Exception):
    """:func:`read_only_snapshot`'s manifest, -wal or -journal changed under every try (a sync writing it), so
    no read of one state was taken (B13 round 30 C394)."""


class ManifestNotCurrentError(Exception):
    """A manifest opened under :func:`read_only_reads` that only a sync's read-write open would bring to this
    build's schema: an older ``manifest_schema_version``, a table a ``Manifest`` adds on open missing, or no
    manifest tables (or file) yet. The reader says :data:`SCHEMA_READ_NOTE` in place of the migration (B13
    round 31 C560). A newer schema is still :class:`~agentsync.errors.ManifestSchemaError`."""


SCHEMA_READ_NOTE = (
    "not read yet: agentsync's state file is not yet at the schema this build reads (an upgrade the next "
    "sync finishes); it is read after the next sync"
)
"""What a read under :func:`read_only_reads` says in place of what :class:`ManifestNotCurrentError` kept it
from reading (C560)."""

BUSY_READ_NOTE = (
    "not read this time: agentsync's state file changed while it was read (a sync is writing it); it is read "
    "the next time"
)
"""... and in place of what :class:`ManifestBusyError` kept it from reading (C560)."""


def read_note(exc: ManifestNotCurrentError | ManifestBusyError) -> str:
    """:data:`BUSY_READ_NOTE` for a :class:`ManifestBusyError`, else :data:`SCHEMA_READ_NOTE`."""
    return BUSY_READ_NOTE if isinstance(exc, ManifestBusyError) else SCHEMA_READ_NOTE


_READ_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "agentsync_manifest_read_only", default=False
)


@contextlib.contextmanager
def read_only_reads() -> Iterator[None]:
    """Inside it, every ``Manifest(db)`` and :func:`_connect` in this context writes nothing beside the
    manifest: no chmod, no WAL switch, no migration, no cleared cache index and no ``.pre-v`` copy (B13 round
    30 ruling 36 for every read a report makes, round 31 ruling 52, C560). Each opens a
    :func:`read_only_snapshot` instead and raises :class:`ManifestNotCurrentError` for a manifest only a
    sync's open would migrate or create, :class:`ManifestBusyError` for one that changed under every read;
    a newer schema, a lost manifest and a file that cannot be opened raise what the read-write open raises.
    A context variable: a thread the reader starts runs inside it only through
    ``contextvars.copy_context``."""
    token = _READ_ONLY.set(True)
    try:
        yield
    finally:
        _READ_ONLY.reset(token)


def reads_only() -> bool:
    """Whether this context is inside :func:`read_only_reads`."""
    return _READ_ONLY.get()


RO_COPY_PREFIX = ".ro-copy-"
"""The name a :func:`read_only_snapshot` private copy's folder starts with, in the manifest's own folder:
never the system's temporary folder, where a killed run would leave a whole manifest behind (C394). No reader
of the state folder lists it (each opens its files by name), and the next read removes one an hour old."""

_RO_COPY_STALE = 3600.0
"""Seconds after which a :data:`RO_COPY_PREFIX` folder is one a killed read left, removed by the next read."""

_RO_TRIES = 3


def open_read_only(db_path: Path, timeout: float) -> sqlite3.Connection | None:
    """:func:`read_only_snapshot`, or None when the manifest changed under every try too."""
    try:
        return read_only_snapshot(db_path, timeout)
    except ManifestBusyError:
        return None


def read_only_snapshot(
    db_path: Path, timeout: float, *, failed: list[OSError] | None = None
) -> sqlite3.Connection | None:
    """An in-memory copy of the manifest at ``db_path``, taken without creating or changing any file beside
    it, or None when it is not there to read. With no -journal and no -wal, or an empty one, the file is the
    whole database, read ``immutable=1``, which creates nothing: a ``mode=ro`` open of a WAL database creates
    its -wal and -shm, 0400 when this account cannot write it (B13 round 20 X78, round 21 Y70) and 0600 when
    it can (measured, B13 round 30 ruling 36). A -wal that holds frames (a sync running, or one that died) or
    a -journal (an older build's rollback, which ``immutable=1`` ignores) is read from a private copy of the
    file and its side file in a :data:`RO_COPY_PREFIX` folder beside it: any open that reads a -wal's frames
    writes its read mark into the -shm, and ``immutable=1`` misses them (measured, ruling 36). Either read is
    backed up into memory, then the file and its side files are stat'ed again (size, mtime): a change (a
    checkpoint, or a writer that just opened it and may checkpoint mid-read), or a side file gone before its
    copy, reads again; :class:`ManifestBusyError` after three tries (C394). A lost manifest
    (:func:`lost_words`) or one this account cannot read is not opened. Raises what sqlite raises for a file
    that is no database, unchanged under the read. ``setup_report._open_manifest_ro`` keeps the older rule for
    the report's own fallbacks. ``failed``, when given, gets the OSError a None stands for (C560's review)."""
    if not db_path.is_file() or lost_words(db_path) is not None or not os.access(db_path, os.R_OK):
        return None
    _sweep_ro_copies(db_path.parent)
    for _try in range(_RO_TRIES):
        try:
            before = _stamps(db_path)
        except OSError as exc:
            if failed is not None:
                failed.append(exc)
            return None
        _db, wal, journal = before
        try:
            if journal is None and (wal is None or wal[0] == 0):
                mem = _immutable_read(db_path, timeout)
            else:
                mem = _copy_read(db_path, timeout, wal is not None, journal is not None)
        except FileNotFoundError:
            continue  # a side file went between the stat and its copy (a checkpoint): read again
        except sqlite3.DatabaseError:
            if _stamps_or_none(db_path) == before:
                raise
            continue  # a torn read: the file changed under it
        except OSError as exc:
            if failed is not None:
                failed.append(exc)
            return None
        if _stamps_or_none(db_path) == before:
            return mem
        mem.close()
    raise ManifestBusyError(f"{db_path} changed under every read")


_Stamp = tuple[int, int] | None


def _stamps(db_path: Path) -> tuple[_Stamp, _Stamp, _Stamp]:
    """(size, mtime_ns) of ``db_path``, its -wal and its -journal, None for a side file not there; raises the
    OSError of a manifest that is not."""

    def one(path: Path) -> _Stamp:
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        return st.st_size, st.st_mtime_ns

    st = db_path.stat()
    wal, journal = (one(db_path.with_name(db_path.name + s)) for s in ("-wal", "-journal"))
    return (st.st_size, st.st_mtime_ns), wal, journal


def _stamps_or_none(db_path: Path) -> tuple[_Stamp, _Stamp, _Stamp] | None:
    try:
        return _stamps(db_path)
    except OSError:
        return None


def _into_memory(src: sqlite3.Connection) -> sqlite3.Connection:
    """``src`` backed up into a new in-memory database, closed again when the backup raises."""
    mem = sqlite3.connect(":memory:")
    try:
        src.backup(mem)
    except BaseException:
        mem.close()
        raise
    return mem


def _immutable_read(db_path: Path, timeout: float) -> sqlite3.Connection:
    src = sqlite3.connect(
        f"file:{urllib.parse.quote(str(db_path))}?mode=ro&immutable=1", uri=True, timeout=timeout
    )
    try:
        return _into_memory(src)
    finally:
        src.close()


def _copy_read(db_path: Path, timeout: float, wal: bool, journal: bool) -> sqlite3.Connection:
    """The file and the side files it has, copied into a private :data:`RO_COPY_PREFIX` folder beside it (kept
    out of Time Machine), opened there (sqlite replays the -wal, or rolls the -journal back, in the copy) and
    backed up into memory; the folder is removed however that ends."""
    with tempfile.TemporaryDirectory(prefix=RO_COPY_PREFIX, dir=db_path.parent) as tmp:
        tm_exclude.exclude_new_file(Path(tmp))
        copy = Path(tmp) / db_path.name
        shutil.copyfile(db_path, copy)
        for suffix, there in (("-wal", wal), ("-journal", journal)):
            if there:
                shutil.copyfile(db_path.with_name(db_path.name + suffix), copy.with_name(copy.name + suffix))
        src = sqlite3.connect(copy, timeout=timeout)
        try:
            return _into_memory(src)
        finally:
            src.close()


def remove_ro_copy(path: Path) -> None:
    """Remove ``path``, a :data:`RO_COPY_PREFIX` folder, whole. The setup report's private copy makes a side
    that is a folder again with that folder's mode, and one with no read for this account (0000) cannot be
    listed, so a plain remove left it and the copy beside the manifest, one more each run (B13 round 31
    C541). Each direct child that is a folder, judged by its own lstat and never through a link, is made
    0700 first (a copy's side folders are empty and one level down). Nothing when ``path`` is not a folder
    itself (a link is never followed); never raises."""
    with contextlib.suppress(OSError):
        if not stat.S_ISDIR(path.lstat().st_mode):
            return
        with os.scandir(path) as entries:
            for entry in entries:
                with contextlib.suppress(OSError):
                    if entry.is_dir(follow_symlinks=False):
                        # never through a link, even one put there after the lstat above
                        os.chmod(entry.path, 0o700, follow_symlinks=False)  # noqa: PTH101 - the entry's own path
        shutil.rmtree(path, ignore_errors=True)


def _sweep_ro_copies(folder: Path) -> None:
    """Remove each :data:`RO_COPY_PREFIX` folder in ``folder`` older than an hour: one a killed read left
    (:func:`remove_ro_copy`, so one holding a 0000 side folder goes too: C541)."""
    cutoff = time.time() - _RO_COPY_STALE
    with contextlib.suppress(OSError):
        for path in folder.glob(RO_COPY_PREFIX + "*"):
            with contextlib.suppress(OSError):
                st = path.lstat()
                if stat.S_ISDIR(st.st_mode) and st.st_mtime < cutoff:
                    remove_ro_copy(path)


def _connect(db_path: Path) -> sqlite3.Connection:
    """Create the db file 0600 if needed, connect in autocommit mode and apply the connection pragmas. A file
    or folder this account cannot open raises :class:`ManifestOpenError`, never a raw PermissionError (B13
    round 19 W65); any other refusal (a folder where the file belongs, a file where its folder belongs, a full
    disk) :class:`ManifestPathError`, one line with no access fix (B13 round 20 X49). A manifest lost from a
    Mac that has synced (:func:`manifest_lost`) is never created anew: the person decides, by restoring it or
    moving heartbeat.json aside (``doctor.LOST_MANIFEST_FIX``; B13 round 23 A29)."""
    lost = lost_words(db_path)
    if lost is not None:
        raise lost_error(db_path, lost)
    if _READ_ONLY.get():
        return _connect_read_only(db_path)
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(db_path, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        db_path.chmod(0o600)
    except OSError as exc:
        said = f"{db_path} cannot be opened: {exc.strerror or exc}"
        error = ManifestOpenError if exc.errno in ACCESS_ERRNOS else ManifestPathError
        raise error(said, exc.errno, reason=exc.strerror) from exc
    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=30.0)
    conn.row_factory = sqlite3.Row
    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    if str(mode).lower() != "wal":
        conn.close()
        raise ManifestSchemaError(f"{db_path}: could not enable WAL journal mode (got {mode!r})")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    # A pass reads the whole items table twice (observation index, shard export) and stamps every row: a
    # 64 MiB page cache (default 2 MiB) keeps a 100k-file manifest resident (memory only; durable as before).
    conn.execute("PRAGMA cache_size=-65536")
    conn.create_function(_FOLD_SQL_FUNCTION, 1, _fold, deterministic=True)
    return conn


def _connect_read_only(db_path: Path) -> sqlite3.Connection:
    """:func:`_connect` under :func:`read_only_reads`: a :func:`read_only_snapshot` of the manifest, in
    autocommit mode with the same row factory and fold function, so a write lands in memory only. The refusals
    the read-write open raises for a file this account cannot open or a path that is no file are raised the
    same way, before any read, a side file's (-wal, -journal, -shm) too (:func:`_side_refusal`), so status
    and the loop word them as they do outside it; no file yet is :class:`ManifestNotCurrentError` (the next
    sync creates it). :class:`ManifestBusyError` only when the files changed under a read that took nothing;
    a read that failed on files that did not change is the read-write open's ``unable to open database
    file``, its cause the read's own error (B13 round 31 C560's review: a folder at the -wal or the -journal,
    a -wal this account cannot read, and a state folder it cannot write read as a sync writing it)."""
    try:
        st = db_path.stat()
        if stat.S_ISDIR(st.st_mode):
            raise OSError(errno.EISDIR, os.strerror(errno.EISDIR))
        if not os.access(db_path, os.R_OK | os.W_OK):  # the read-write open's O_RDWR refusal
            raise OSError(errno.EACCES, os.strerror(errno.EACCES))
    except FileNotFoundError:
        raise ManifestNotCurrentError(f"{db_path}: no manifest yet; the next sync creates it") from None
    except OSError as exc:
        said = f"{db_path} cannot be opened: {exc.strerror or exc}"
        error = ManifestOpenError if exc.errno in ACCESS_ERRNOS else ManifestPathError
        raise error(said, exc.errno, reason=exc.strerror) from exc
    refusal = _side_refusal(db_path)
    if refusal is not None:
        raise refusal
    before = _stamps_or_none(db_path)
    failed: list[OSError] = []
    conn = read_only_snapshot(db_path, 0.5, failed=failed)
    if conn is None:
        refusal = _side_refusal(db_path)  # a side changed kind between the check and the read
        if refusal is not None:
            raise refusal
        if _stamps_or_none(db_path) != before:  # gone or changed between the stat and the read
            raise ManifestBusyError(f"{db_path} changed under the read")
        raise _sqlite_refusal(_CANTOPEN, failed[-1] if failed else None)
    conn.isolation_level = None
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.create_function(_FOLD_SQL_FUNCTION, 1, _fold, deterministic=True)
    return conn


_CANTOPEN = ("unable to open database file", sqlite3.SQLITE_CANTOPEN, "SQLITE_CANTOPEN")
_IOERR_READ = ("disk I/O error", sqlite3.SQLITE_IOERR_READ, "SQLITE_IOERR_READ")
"""The read-write open's errors for a side file it cannot use (measured on macOS's sqlite, C560's review):
a -wal that is not a regular file or this account cannot read, a -shm it cannot read and a -journal with
bytes it cannot read are ``unable to open database file``; a folder at the -journal is ``disk I/O error``."""


def _sqlite_refusal(kind: tuple[str, int, str], cause: OSError | None) -> sqlite3.OperationalError:
    """``sqlite3.OperationalError`` as the read-write open raises it, its code and name set, ``cause`` its
    ``__cause__``."""
    words, code, name = kind
    error = sqlite3.OperationalError(words)
    error.sqlite_errorcode = code
    error.sqlite_errorname = name
    error.__cause__ = cause
    return error


def _side_refusal(db_path: Path) -> sqlite3.OperationalError | None:
    """The read-write open's refusal of a side file beside ``db_path``, or None: a -wal that is not a regular
    file or that this account cannot read, a -shm it cannot read, a folder at the -journal, or a -journal with
    bytes it cannot read (:data:`_CANTOPEN`, :data:`_IOERR_READ`). A folder at the -shm and an empty -journal
    the read-write open passes, so this does too; a side gone between its checks is no refusal."""
    for suffix in ("-wal", "-journal", "-shm"):
        where = db_path.with_name(db_path.name + suffix)
        try:
            side = where.stat()
            if suffix == "-journal" and stat.S_ISDIR(side.st_mode):
                raise _sqlite_refusal(
                    _IOERR_READ, OSError(errno.EISDIR, os.strerror(errno.EISDIR), str(where))
                )
            if suffix == "-wal" and not stat.S_ISREG(side.st_mode):
                kind = errno.EISDIR if stat.S_ISDIR(side.st_mode) else errno.EINVAL
                raise _sqlite_refusal(_CANTOPEN, OSError(kind, os.strerror(kind), str(where)))
            if not stat.S_ISREG(side.st_mode) or (suffix == "-journal" and side.st_size == 0):
                continue
            if not os.access(where, os.R_OK):
                where.stat()  # gone since the stat: no refusal, never a false "Permission denied"
                raise _sqlite_refusal(_CANTOPEN, OSError(errno.EACCES, os.strerror(errno.EACCES), str(where)))
        except FileNotFoundError:
            continue
        except sqlite3.OperationalError as refused:
            return refused
        except OSError:  # the side cannot even be stat'ed: the snapshot's read says what it says
            continue
    return None


def _user_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _read_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """Whether ``table`` has ``column`` (PRAGMA table_info)."""
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})").fetchall())


def _write_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


_HEX_DIGITS = frozenset("0123456789abcdef")
_RUN_ID_DIGITS = 18
"""The most ASCII digits a ``convert_options`` run id may hold: int() of it never meets Python's 4300-digit
limit and the value stays inside SQLite's int64."""


def parse_convert_options(value: str | None) -> tuple[str, int] | None:
    """The ``convert_options`` manifest meta as the cycle writes it, ``"<fingerprint> <run id>"``, read one
    way by every reader (cycle._Cycle._drift_since and setup_report._convert_changed_run; B13 round 44 C2714,
    completing ruling 169): ``(fingerprint, run)``, or None unless the value splits into exactly two fields,
    the fingerprint is 1 to 64 lowercase hex digits (its shape only, so a later build's longer digest still
    reads as a fingerprint) and the run id is 1 to 18 ASCII digits (never int()'s 4300-digit ValueError, never
    past int64).  None is unrecorded: the cycle writes its own record again, and the report names no run."""
    fields = (value or "").split()
    if len(fields) != 2:
        return None
    fingerprint, run = fields
    if not 1 <= len(fingerprint) <= 64 or not set(fingerprint) <= _HEX_DIGITS:
        return None
    if not 1 <= len(run) <= _RUN_ID_DIGITS or not (run.isascii() and run.isdigit()):
        return None
    return fingerprint, int(run)


def _stored_version(conn: sqlite3.Connection, key: str, db_path: Path) -> int:
    raw = _read_meta(conn, key)
    if raw is None:
        raise ManifestSchemaError(f"{db_path}: meta.{key} is missing; not a usable agentsync manifest")
    try:
        return int(raw)
    except ValueError:
        raise ManifestSchemaError(f"{db_path}: meta.{key} is not an integer: {raw!r}") from None


def check_not_newer(conn: sqlite3.Connection, db_path: Path) -> tuple[int, int]:
    """Stored (schema, key schema) versions of the manifest open on ``conn``; ManifestSchemaError when either
    is missing, not an integer or newer than this build. The one schema check: :class:`Manifest` refuses by
    it, and the read-only queue judge (``governance._schema_note``) leaves unjudged what it refuses, where
    it judged a newer, missing or damaged key schema as current (B13 round 32 C668; ruling 70)."""
    stored = _stored_version(conn, "manifest_schema_version", db_path)
    if stored > MANIFEST_SCHEMA_VERSION:
        raise ManifestSchemaError(
            f"{db_path}: manifest schema version {stored}, this build needs "
            f"{MANIFEST_SCHEMA_VERSION}; it was written by a newer agentsync; upgrade this install"
        )
    key_stored = _stored_version(conn, "key_schema_version", db_path)
    key_build = _key_schema_version()
    if key_stored > key_build:
        raise ManifestSchemaError(
            f"{db_path}: converter key schema version {key_stored}, this build uses {key_build}; "
            "it was written by a newer agentsync; upgrade this install"
        )
    return stored, key_stored


def _apply_migrations(
    conn: sqlite3.Connection, migrations: Sequence[_Migration], from_version: int, to_version: int
) -> list[int]:
    """Apply steps (from_version, to_version] in the caller's transaction; record each; return versions."""
    conn.execute(_MIGRATIONS_TABLE_SQL.strip())
    by_version = {m.version: m for m in migrations}
    applied: list[int] = []
    for version in range(from_version + 1, to_version + 1):
        step = by_version.get(version)
        if step is None:
            raise ManifestSchemaError(f"no migration step to schema version {version}")
        for statement in _split_sql(step.sql):
            conn.execute(statement)
        conn.execute(
            "INSERT OR REPLACE INTO schema_migrations (version, description, applied_at) VALUES (?, ?, ?)",
            (version, step.description, _utc_now_iso()),
        )
        applied.append(version)
    return applied


def _split_sql(script: str) -> list[str]:
    """Split a DDL script into complete statements (``executescript`` would COMMIT our transaction)."""
    out: list[str] = []
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        raise ManifestSchemaError(f"incomplete SQL statement in migration: {buf.strip()[:60]!r}")
    return out


def _migrate_in_tx(conn: sqlite3.Connection, stored: int) -> list[int]:
    """Apply the schema steps after ``stored`` and re-index the converter cache when ``key_schema_version``
    moved, in the caller's transaction; return the schema versions applied."""
    applied = _apply_migrations(conn, _MIGRATIONS, stored, MANIFEST_SCHEMA_VERSION)
    _write_meta(conn, "manifest_schema_version", str(MANIFEST_SCHEMA_VERSION))
    key_build = _key_schema_version()
    key_raw = _read_meta(conn, "key_schema_version")
    if key_raw != str(key_build):
        conn.execute("DELETE FROM cache")
        _write_meta(conn, "key_schema_version", str(key_build))
        _log.warning("converter key schema %s -> %s: cache index cleared", key_raw, key_build)
    return applied


def _migration_backup_path(db_path: Path) -> Path:
    """``<db>.pre-v<N>``: the copy an automatic migration to this build's schema N takes first."""
    return db_path.with_name(f"{db_path.name}.pre-v{MANIFEST_SCHEMA_VERSION}")


def migration_backups(db_path: Path) -> list[Path]:
    """Every ``<db>.pre-v*`` file next to the manifest (a successful cycle and ``purge`` delete them)."""
    if not db_path.parent.is_dir():
        return []
    return sorted(p for p in db_path.parent.glob(f"{db_path.name}.pre-v*") if p.is_file())


def _backup_db(conn: sqlite3.Connection, dest: Path) -> None:
    """Copy the live database (WAL included) to ``dest`` (mode 0600) with the sqlite3 backup API.

    The copy holds the same rows and secret cursors as the manifest, so it carries the sticky Time Machine
    exclusion before any byte is written (a purge cannot reach a backup; C15 req 42).  It is built under a
    ``.partial`` name and renamed into place, so a process killed mid-copy (setup-report's abandoned status
    thread) never leaves a truncated ``<db>.pre-v<N>`` for the next migration to trip over; a leftover
    ``.partial`` still matches ``migration_backups`` and is deleted with the copies."""
    tmp = dest.with_name(dest.name + ".partial")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        tmp.chmod(0o600)
        tm_exclude.exclude_new_file(tmp)
        target = sqlite3.connect(str(tmp))
        try:
            conn.backup(target)
        finally:
            target.close()
        tmp.replace(dest)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def _needs_migration(stored: int, key_raw: str | None) -> bool:
    """Whether the stored schema or converter key schema differs from this build's (caller refused newer)."""
    return stored < MANIFEST_SCHEMA_VERSION or key_raw != str(_key_schema_version())


# ---------------------------------------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------------------------------------


class Manifest:
    """The SQLite working store.  One instance per cycle; not thread-safe; single writer by the ops lock."""

    def __init__(self, db_path: Path) -> None:
        """Open (creating with mode 0600, WAL, synchronous=FULL, foreign_keys=ON) and migrate the db forward.

        An older ``meta.manifest_schema_version`` or converter ``key_schema_version`` is migrated inside
        BEGIN IMMEDIATE after a copy to ``<db>.pre-v<N>`` (``migration_backup``).  Raises
        ManifestSchemaError when either version is newer than this build; never silently re-derives.
        """
        self._path = db_path
        self.migration_backup: Path | None = None  # set when this open migrated (the pre-v<N> copy)
        self._in_tx = False
        self._savepoint_seq = 0
        # fold(output_path) -> output paths: output_by_path's case/NFC-insensitive lookup without a full-table
        # scan per miss (every new page misses).  Built lazily, updated by replace_outputs, dropped on any
        # rollback; hits are re-read from the table, so a superset is harmless.
        self._fold_paths: dict[str, set[str]] | None = None
        read_only = _READ_ONLY.get()
        self._conn: sqlite3.Connection | None = _connect(db_path)
        try:
            if read_only:
                self._check_current()
            else:
                self._initialise_or_check()
        except BaseException:
            self._conn.close()
            self._conn = None
            raise

    # ---- lifecycle --------------------------------------------------------------------------------------
    @property
    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise sqlite3.ProgrammingError("manifest is closed")
        return self._conn

    def _initialise_or_check(self) -> None:
        conn = self._db
        tables = _user_tables(conn)
        if not tables:
            conn.execute("BEGIN IMMEDIATE")
            try:
                applied = _apply_migrations(conn, _MIGRATIONS, 0, MANIFEST_SCHEMA_VERSION)
                _write_meta(conn, "manifest_schema_version", str(MANIFEST_SCHEMA_VERSION))
                _write_meta(conn, "key_schema_version", str(_key_schema_version()))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            self._ensure_aliases()
            self._ensure_run_changes_flag()
            _log.info("created manifest %s at schema version %s", self._path, applied[-1] if applied else 0)
            return
        if "meta" not in tables:
            raise ManifestSchemaError(
                f"{self._path}: has tables but no meta table; not an agentsync manifest"
            )
        stored, key_stored = self._check_not_newer()
        if stored < MANIFEST_SCHEMA_VERSION or key_stored != _key_schema_version():
            self._auto_migrate()
            tables = _user_tables(conn)
        if not {"item_aliases", "redacted_items", "run_changes", "run_restores"} <= tables:
            self._ensure_aliases()
        self._ensure_run_changes_flag()
        if "schema_migrations" not in tables:
            # A version-1 manifest created before the migrations ledger existed: record its baseline.
            conn.execute(_MIGRATIONS_TABLE_SQL.strip())
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, description, applied_at) VALUES (?, ?, ?)",
                (stored, "baseline (ledger backfilled)", _utc_now_iso()),
            )

    def _check_current(self) -> None:
        """:meth:`_initialise_or_check` under :func:`read_only_reads`, which neither creates nor migrates:
        :class:`ManifestNotCurrentError` where that open would, ManifestSchemaError where it refuses. An older
        converter ``key_schema_version`` is read as it is: its open only clears the cache index (C560)."""
        tables = _user_tables(self._db)
        if not tables:
            raise ManifestNotCurrentError(f"{self._path}: no manifest tables yet; the next sync creates them")
        if "meta" not in tables:
            raise ManifestSchemaError(
                f"{self._path}: has tables but no meta table; not an agentsync manifest"
            )
        stored, _key_stored = self._check_not_newer()
        added = {"item_aliases", "redacted_items", "run_changes"}  # the tables that open adds
        if stored < MANIFEST_SCHEMA_VERSION or not added <= tables:
            raise ManifestNotCurrentError(
                f"{self._path}: manifest schema version {stored}, this build reads "
                f"{MANIFEST_SCHEMA_VERSION}; the next sync migrates it"
            )

    def _check_not_newer(self) -> tuple[int, int]:
        """:func:`check_not_newer` of this manifest."""
        return check_not_newer(self._db, self._path)

    def _auto_migrate(self) -> None:
        """Copy the db to ``<db>.pre-v<N>``, then migrate it forward in ONE BEGIN IMMEDIATE transaction.

        The copy is taken just before the transaction (the backup API cannot read through this connection's
        own write lock); the versions are re-read under the write lock, and when a concurrent opener migrated
        first nothing is applied (the file, shared with that opener, is left for the next cycle to delete).  A
        failed step rolls everything back and removes the copy."""
        conn = self._db
        backup = _migration_backup_path(self._path)
        _backup_db(conn, backup)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                stored, key_stored = self._check_not_newer()
                if stored == MANIFEST_SCHEMA_VERSION and key_stored == _key_schema_version():
                    conn.execute("COMMIT")
                    applied = None
                else:
                    applied = _migrate_in_tx(conn, stored)
                    conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        except BaseException:
            with contextlib.suppress(OSError):
                backup.unlink(missing_ok=True)
            raise
        if applied is None:
            return
        self.migration_backup = backup
        _log.warning(
            "migrated manifest %s to schema %s (applied %s); the old database is kept as %s until the next "
            "successful sync",
            self._path,
            MANIFEST_SCHEMA_VERSION,
            applied or "converter key re-index only",
            backup.name,
        )

    def _ensure_aliases(self) -> None:
        for statement in _split_sql(ALIASES_SQL):
            self._db.execute(statement)

    def _ensure_run_changes_flag(self) -> None:
        """Add ``run_changes.unit_removed`` (a nullable INTEGER) when it is missing, on the additive path with
        no schema-version bump: an older build names its columns in both its INSERT and its SELECT, so it
        keeps working and its rows read NULL (B13 round 44 C2704 with C2648, ruling 182). The check takes no
        lock, so two first opens can both see it missing: the loser's ALTER fails with a duplicate column,
        which is a lost race only when the column then exists; any other failure is raised (B13 round 45
        C2852). No BEGIN IMMEDIATE around the check: status and doctor would take the write lock on every
        open."""
        if _has_column(self._db, "run_changes", "unit_removed"):
            return
        try:
            self._db.execute("ALTER TABLE run_changes ADD COLUMN unit_removed INTEGER")
        except sqlite3.OperationalError:
            if not _has_column(self._db, "run_changes", "unit_removed"):
                raise  # not the race: a real failure

    @classmethod
    def migrate(cls, db_path: Path) -> list[int]:
        """Bring an older manifest to this build's schema in ONE transaction; return the versions applied.

        Opening a Manifest does the same automatically; this explicit form also re-indexes a converter cache
        whose key schema is newer than this build.  Both take the ``<db>.pre-v<N>`` copy first whenever a step
        or a re-index will run (install.sh's upgrade calls this before anything else opens the manifest), and
        a failed step removes it; the next committed cycle deletes it (KISS K12).

        Also re-indexes the converter cache when ``key_schema_version`` changed (the ``cache`` table is
        cleared: every old action key is unreachable under the new composition).  Raises ManifestSchemaError
        for a manifest newer than this build.  A missing/empty db is created at the current version.
        """
        if _READ_ONLY.get():
            raise RuntimeError("Manifest.migrate writes the manifest: never under read_only_reads()")
        conn = _connect(db_path)
        try:
            tables = _user_tables(conn)
            if not tables:
                conn.close()
                cls(db_path).close()
                return list(range(1, MANIFEST_SCHEMA_VERSION + 1))
            if "meta" not in tables:
                raise ManifestSchemaError(f"{db_path}: not an agentsync manifest (no meta table)")
            stored = _stored_version(conn, "manifest_schema_version", db_path)
            if stored > MANIFEST_SCHEMA_VERSION:
                raise ManifestSchemaError(
                    f"{db_path}: schema version {stored} is newer than this build ({MANIFEST_SCHEMA_VERSION})"
                )
            backup: Path | None = None
            if _needs_migration(stored, _read_meta(conn, "key_schema_version")):
                backup = _migration_backup_path(db_path)
                _backup_db(conn, backup)
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    applied = _migrate_in_tx(conn, stored)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            except BaseException:
                if backup is not None:
                    with contextlib.suppress(OSError):
                        backup.unlink(missing_ok=True)
                raise
            if applied:
                _log.info("migrated manifest %s: applied schema versions %s", db_path, applied)
            if backup is not None:
                _log.warning("the old database is kept as %s until the next successful sync", backup.name)
            return applied
        finally:
            with contextlib.suppress(sqlite3.ProgrammingError):
                conn.close()

    def close(self) -> None:
        """Close the connection (idempotent)."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            self._in_tx = False

    def __enter__(self) -> Manifest:
        """Return self."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close."""
        self.close()

    def transaction(self) -> AbstractContextManager[None]:
        """BEGIN IMMEDIATE ... COMMIT (ROLLBACK on exception).  Not re-entrant: nesting raises
        RuntimeError."""
        return self._transaction()

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[None]:
        conn = self._db
        if self._in_tx or conn.in_transaction:
            raise RuntimeError("Manifest.transaction is not re-entrant")
        conn.execute("BEGIN IMMEDIATE")
        self._in_tx = True
        try:
            yield
        except BaseException:
            self._in_tx = False
            self._fold_paths = None
            with contextlib.suppress(sqlite3.OperationalError):  # already rolled back by sqlite itself
                conn.execute("ROLLBACK")
            raise
        self._in_tx = False
        conn.execute("COMMIT")

    def savepoint(self) -> AbstractContextManager[None]:
        """A savepoint inside the caller's transaction (its own transaction outside one): the writes made in
        it roll back alone when it raises, the rest of the transaction kept (B13 round 42 C2249)."""
        return self._atomic()

    @contextlib.contextmanager
    def _atomic(self) -> Iterator[None]:
        """Group a multi-statement write: a savepoint inside a caller transaction, else its own one."""
        conn = self._db
        if conn.in_transaction:
            self._savepoint_seq += 1
            name = f"agentsync_sp_{self._savepoint_seq}"
            conn.execute(f"SAVEPOINT {name}")
            try:
                yield
            except BaseException:
                self._fold_paths = None
                conn.execute(f"ROLLBACK TO {name}")
                conn.execute(f"RELEASE {name}")
                raise
            conn.execute(f"RELEASE {name}")
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._fold_paths = None
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    # ---- meta -------------------------------------------------------------------------------------------
    def get_meta(self, key: str) -> str | None:
        """Return a meta value or None."""
        return _read_meta(self._db, key)

    def set_meta(self, key: str, value: str) -> None:
        """Upsert a meta value."""
        _write_meta(self._db, key, value)

    def delete_meta(self, key: str) -> None:
        """Delete one meta value (nothing when it is not set)."""
        self._db.execute("DELETE FROM meta WHERE key = ?", (key,))

    def delete_meta_prefix(self, prefix: str) -> None:
        """Delete every meta value whose key starts with ``prefix`` (a non-empty one)."""
        if not prefix:
            raise ValueError("delete_meta_prefix needs a non-empty prefix")
        self._db.execute("DELETE FROM meta WHERE substr(key, 1, ?) = ?", (len(prefix), prefix))

    def written_at_ns(self) -> int:
        """Return meta.written_at_ns (0 if unset): the racily-clean guard's reference time."""
        raw = self.get_meta("written_at_ns")
        if raw is None:
            return 0
        try:
            return int(raw)
        except ValueError:
            _log.warning("meta.written_at_ns is not an integer; treating as unset (every stat is racy)")
            return 0

    def applied_migrations(self) -> list[tuple[int, str]]:
        """Return (version, description) of every schema step recorded in ``schema_migrations``."""
        rows = self._db.execute(
            "SELECT version, description FROM schema_migrations ORDER BY version"
        ).fetchall()
        return [(int(r[0]), str(r[1])) for r in rows]

    # ---- runs -------------------------------------------------------------------------------------------
    def begin_run(self, mode: CycleMode, *, host: str, pid: int) -> int:
        """Insert a ``runs`` row with status 'running' and return its run_id (monotonic)."""
        cur = self._db.execute(
            "INSERT INTO runs (mode, started_at, status, host, pid) VALUES (?, ?, 'running', ?, ?)",
            (CycleMode(mode).value, _utc_now_iso(), host, pid),
        )
        run_id = cur.lastrowid
        if run_id is None:  # pragma: no cover - sqlite always sets it for an INSERT
            raise RuntimeError("runs insert returned no rowid")
        return int(run_id)

    def record_source_pass(
        self,
        run_id: int,
        source_id: str,
        *,
        pass_kind: PassKind | None,
        enumeration_complete: bool,
        cursor_reset: bool,
        counts: Mapping[str, int],
        skipped_reason: str | None = None,
        error: str | None = None,
    ) -> None:
        """Upsert the ``run_sources`` row for one source in one run."""
        self._db.execute(
            "INSERT INTO run_sources (run_id, source_id, pass_kind, enumeration_complete, cursor_reset, "
            "counts_json, skipped_reason, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, source_id) DO UPDATE SET pass_kind = excluded.pass_kind, "
            "enumeration_complete = excluded.enumeration_complete, cursor_reset = excluded.cursor_reset, "
            "counts_json = excluded.counts_json, skipped_reason = excluded.skipped_reason, "
            "error = excluded.error",
            (
                run_id,
                source_id,
                None if pass_kind is None else PassKind(pass_kind).value,
                int(enumeration_complete),
                int(cursor_reset),
                _json_dumps({str(k): int(v) for k, v in counts.items()}),
                skipped_reason,
                error,
            ),
        )

    def record_source_errors(self, run_id: int, source_id: str, errors: int) -> None:
        """Put ``errors``, the files of ``source_id`` this run could not open (each with its ``error:`` line),
        into its ``run_sources`` row's ``counts_json`` as ``error``, once its items are done: the row is
        written at the scan, before any file is fetched (B13 round 49 C3721). No row, nothing to write; 0 is
        written only over an ``error`` the row already holds."""
        r = self._db.execute(
            "SELECT counts_json FROM run_sources WHERE run_id = ? AND source_id = ?", (run_id, source_id)
        ).fetchone()
        if r is None:
            return
        try:
            counts = json.loads(r["counts_json"] or "{}")
        except ValueError:
            counts = {}
        if not isinstance(counts, dict) or (not errors and "error" not in counts):
            return
        counts["error"] = int(errors)
        self._db.execute(
            "UPDATE run_sources SET counts_json = ? WHERE run_id = ? AND source_id = ?",
            (_json_dumps(counts), run_id, source_id),
        )

    def last_source_pass(self, source_id: str) -> SourcePass | None:
        """The newest ``run_sources`` row for ``source_id``; None when no run has recorded it."""
        r = self._db.execute(
            "SELECT pass_kind, enumeration_complete, skipped_reason, error, counts_json FROM run_sources "
            "WHERE source_id = ? ORDER BY run_id DESC LIMIT 1",
            (source_id,),
        ).fetchone()
        if r is None:
            return None
        kind = r["pass_kind"]
        try:
            counts = json.loads(r["counts_json"] or "{}")
        except ValueError:
            counts = {}
        unopened = counts.get("error", 0) if isinstance(counts, dict) else 0
        return SourcePass(
            None if kind is None else PassKind(kind),
            bool(r["enumeration_complete"]),
            r["skipped_reason"],
            r["error"],
            unopened if isinstance(unopened, int) and not isinstance(unopened, bool) else 0,
        )

    def finish_run(
        self, run_id: int, *, status: str, commit_sha: str | None, counts: Mapping[str, int]
    ) -> None:
        """Close a run row; also sets meta.written_at_ns to the current time_ns."""
        if status not in _RUN_FINAL_STATUSES:
            raise ValueError(f"run status must be one of {sorted(_RUN_FINAL_STATUSES)}, got {status!r}")
        with self._atomic():
            cur = self._db.execute(
                "UPDATE runs SET status = ?, finished_at = ?, commit_sha = ?, counts_json = ? "
                "WHERE run_id = ?",
                (
                    status,
                    _utc_now_iso(),
                    commit_sha,
                    _json_dumps({str(k): int(v) for k, v in counts.items()}),
                    run_id,
                ),
            )
            if cur.rowcount != 1:
                raise KeyError(f"no run {run_id}")
            _write_meta(self._db, "written_at_ns", str(time.time_ns()))

    def last_reread_counts(self) -> list[dict[str, int]]:
        """The ``counts_json`` of the two newest runs that say what their re-read looked for
        (``reread_for``: the run brought a source's re-read record up to date, CONTRACTS.md 16.28), the
        newest first; fewer when fewer runs do.  ``loop.next_step`` reads how many files the newest left
        to read again, whether it read any, and whether it left more than the one before."""
        rows = self._db.execute(
            "SELECT counts_json FROM runs WHERE counts_json LIKE '%\"reread_for\"%' "
            "ORDER BY run_id DESC LIMIT 2"
        ).fetchall()
        out: list[dict[str, int]] = []
        for row in rows:
            try:
                doc = json.loads(row[0])
            except ValueError:
                break
            if not isinstance(doc, dict):
                break
            out.append({str(k): v for k, v in doc.items() if isinstance(v, int) and not isinstance(v, bool)})
        return out

    def last_run_counts(self) -> dict[str, int]:
        """The ``counts_json`` of the newest finished run, its int values only; {} when none finished.  A run
        still going holds ``{}`` until :meth:`finish_run`, and so does a run crash recovery closed
        (``cycle.recover`` finishes it ``aborted`` with ``counts={}``, B13 round 41 C2041): both are passed
        over.  ``loop.next_step`` reads whether that run found the OCR helper not working
        (``ocr_helper_failed``, B13 round 40 C1841)."""
        row = self._db.execute(
            "SELECT counts_json FROM runs WHERE finished_at IS NOT NULL AND status != 'aborted' "
            "ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        try:
            doc = json.loads(row[0]) if row is not None else {}
        except ValueError:
            return {}
        if not isinstance(doc, dict):
            return {}
        return {str(k): v for k, v in doc.items() if isinstance(v, int) and not isinstance(v, bool)}

    def last_runs(self, limit: int = 10) -> list[tuple[int, str, str, str | None]]:
        """Return (run_id, mode, status, commit_sha) newest first."""
        rows = self._db.execute(
            "SELECT run_id, mode, status, commit_sha FROM runs ORDER BY run_id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [(int(r[0]), str(r[1]), str(r[2]), r[3]) for r in rows]

    def seed_run_sequence(self, after: int) -> None:
        """Make the next :meth:`begin_run` return at least ``after + 1``: a new manifest over a docs repo
        whose commits and CHANGELOG already name runs continues their numbering, never restarting at run 1,
        whose CHANGELOG section the marker check then skipped as already written, and whose
        ``Agentsync-Run`` trailer recovery read as the new run's (B13 round 26 E9). Never lowers the
        sequence."""
        if after <= 0:
            return
        row = self._db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'runs'").fetchone()
        if row is not None and int(row[0]) >= after:
            return
        with self.transaction():
            self._db.execute("DELETE FROM sqlite_sequence WHERE name = 'runs'")
            self._db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('runs', ?)", (after,))

    def last_run_started(self) -> str | None:
        """``started_at`` of the newest run, whatever its mode or status; None when no run is recorded."""
        row = self._db.execute("SELECT started_at FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
        return None if row is None else str(row[0])

    def last_full_run_started(self) -> str | None:
        """``started_at`` of the newest ok/partial RECONCILE run; else of the first run ever (a first pass is
        full); None when no run is recorded."""
        row = self._db.execute(
            "SELECT started_at FROM runs WHERE mode = ? AND status IN ('ok', 'partial') "
            "ORDER BY run_id DESC LIMIT 1",
            (CycleMode.RECONCILE.value,),
        ).fetchone()
        if row is None:
            row = self._db.execute("SELECT started_at FROM runs ORDER BY run_id LIMIT 1").fetchone()
        return None if row is None else str(row[0])

    # ---- sources ----------------------------------------------------------------------------------------
    def sync_sources(self, configured: Sequence[SourceConfig]) -> list[str]:
        """Upsert one ``sources`` row per configured source; return ids whose scope fingerprint changed.

        A changed fingerprint (path/drive/folder/mailbox/team/channel) clears ``enumeration_complete``
        and drops the cursor.  A kind change for an existing id raises ConfigError.
        """
        seen: set[str] = set()
        for src in configured:
            if src.id in seen:
                raise ConfigError(f"duplicate source id {src.id!r}")
            seen.add(src.id)
        changed: list[str] = []
        with self._atomic():
            for src in configured:
                fingerprint = _scope_fingerprint(src)
                existing = self.get_source(src.id)
                if existing is None:
                    self._db.execute(
                        "INSERT INTO sources (source_id, kind, config_state, config_fingerprint) "
                        "VALUES (?, ?, ?, ?)",
                        (src.id, src.kind.value, src.state.value, fingerprint),
                    )
                    continue
                if existing.kind is not src.kind:
                    raise ConfigError(
                        f"source {src.id!r} was {existing.kind.value!r} and is now {src.kind.value!r}; a "
                        "source's kind is immutable (retire it and add a new id)"
                    )
                if existing.config_fingerprint != fingerprint:
                    self._db.execute(
                        "UPDATE sources SET config_state = ?, config_fingerprint = ?, "
                        "enumeration_complete = 0, baseline_complete = 0 WHERE source_id = ?",
                        (src.state.value, fingerprint, src.id),
                    )
                    self._db.execute("DELETE FROM cursors WHERE source_id = ?", (src.id,))
                    _log.info("source %s: scope changed; cursor dropped, full enumeration required", src.id)
                    changed.append(src.id)
                elif existing.config_state is not src.state:
                    self._db.execute(
                        "UPDATE sources SET config_state = ? WHERE source_id = ?", (src.state.value, src.id)
                    )
        return sorted(changed)

    def get_source(self, source_id: str) -> SourceRow | None:
        """Return the ``sources`` row or None."""
        r = self._db.execute(
            f"SELECT {_SOURCE_COLUMNS} FROM sources WHERE source_id = ?", (source_id,)
        ).fetchone()
        return None if r is None else _source_from_row(r)

    def _update_source(self, sql: str, params: Sequence[object], source_id: str) -> None:
        cur = self._db.execute(sql, (*params, source_id))
        if cur.rowcount != 1:
            raise KeyError(f"no source {source_id!r}")

    def set_enumeration_complete(self, source_id: str, complete: bool, run_id: int) -> None:
        """Set the flag; True also sets baseline_complete and last_full_run_id."""
        if complete:
            self._update_source(
                "UPDATE sources SET enumeration_complete = 1, baseline_complete = 1, last_full_run_id = ? "
                "WHERE source_id = ?",
                (run_id,),
                source_id,
            )
        else:
            self._update_source(
                "UPDATE sources SET enumeration_complete = 0 WHERE source_id = ?", (), source_id
            )

    def set_last_success(self, source_id: str, run_id: int) -> None:
        """Record the last run in which this source's pass completed without error."""
        self._update_source(
            "UPDATE sources SET last_success_run_id = ? WHERE source_id = ?", (run_id,), source_id
        )

    def trip_breaker(self, source_id: str, *, candidates: int, tripped_at: str, until: str) -> None:
        """Record a tripped deletion breaker for the scope (removals suspended until ``until``)."""
        _parse_iso(tripped_at)
        _parse_iso(until)
        self._update_source(
            "UPDATE sources SET breaker_tripped_at = ?, breaker_until = ?, breaker_candidates = ? "
            "WHERE source_id = ?",
            (tripped_at, until, candidates),
            source_id,
        )
        _log.warning(
            "source %s: deletion breaker tripped (%d candidates) until %s", source_id, candidates, until
        )

    def clear_breaker(self, source_id: str) -> None:
        """Clear the breaker (operator action, or ``until`` passed with candidates under threshold)."""
        self._update_source(
            "UPDATE sources SET breaker_tripped_at = NULL, breaker_until = NULL, breaker_candidates = NULL "
            "WHERE source_id = ?",
            (),
            source_id,
        )

    def breaker_active(self, source_id: str, now_iso: str) -> bool:
        """True when the breaker is tripped and ``now_iso`` < breaker_until."""
        src = self.get_source(source_id)
        if src is None or src.breaker_tripped_at is None:
            return False
        if src.breaker_until is None:
            return True  # tripped without an expiry: held until an operator clears it
        return _parse_iso(now_iso) < _parse_iso(src.breaker_until)

    def set_auth_state(self, state: str, source_ids: Iterable[str]) -> None:
        """Set auth_state (``ok`` | ``REAUTH_REQUIRED``) on the given sources."""
        if state not in _AUTH_STATES:
            raise ValueError(f"auth_state must be one of {sorted(_AUTH_STATES)}, got {state!r}")
        ids = sorted(set(source_ids))
        with self._atomic():
            for sid in ids:
                self._update_source("UPDATE sources SET auth_state = ? WHERE source_id = ?", (state,), sid)

    # ---- items ------------------------------------------------------------------------------------------
    def get_item(self, source_id: str, stable_id: str) -> ItemRow | None:
        """Return the row or None."""
        r = self._db.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ? AND stable_id = ?", (source_id, stable_id)
        ).fetchone()
        return None if r is None else _item_from_row(r)

    def item_by_path(self, source_id: str, rel_path: str) -> ItemRow | None:
        """Return the non-tombstone row currently at ``rel_path`` (NFC, case-sensitive) or None."""
        r = self._db.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ? AND rel_path = ? "
            "AND state != 'tombstone' ORDER BY last_seen_run DESC, stable_id ASC LIMIT 1",
            (source_id, _nfc(rel_path)),
        ).fetchone()
        return None if r is None else _item_from_row(r)

    def iter_items(self, source_id: str, *, states: Iterable[RowState] | None = None) -> Iterator[ItemRow]:
        """Yield rows of one source ordered by stable_id, optionally filtered by state."""
        sql = f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ?"
        params: list[object] = [source_id]
        if states is not None:
            wanted = sorted({RowState(s).value for s in states})
            if not wanted:
                return
            sql += f" AND state IN ({', '.join('?' for _ in wanted)})"
            params.extend(wanted)
        sql += " ORDER BY stable_id"
        rows = self._db.execute(sql, params).fetchall()
        for r in rows:
            yield _item_from_row(r)

    def get_items(self, source_id: str, stable_ids: Iterable[str]) -> dict[str, ItemRow]:
        """Rows of one source for the given ids (absent ids are simply missing), in batched queries."""
        ids = sorted(set(stable_ids))
        out: dict[str, ItemRow] = {}
        for start in range(0, len(ids), _ID_CHUNK):
            chunk = ids[start : start + _ID_CHUNK]
            rows = self._db.execute(
                f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ? "
                f"AND stable_id IN ({', '.join('?' for _ in chunk)})",
                (source_id, *chunk),
            ).fetchall()
            for r in rows:
                row = _item_from_row(r)
                out[row.stable_id] = row
        return out

    def observation_index(self, source_id: str) -> dict[str, _ObservedRow]:
        """Every row of one source (tombstones and directories included) as the light tuple phase 1 compares.

        One query and no per-row JSON/enum decoding beyond two dict lookups: the H0 fast path of a pass
        (``ClassifyContext.h0_unchanged``, the local walk's getattrlist skip) reads this instead of decoding
        a full ``ItemRow`` per file.  Also the source of "which known ids were not observed" for a pass.
        """
        cur = self._db.cursor()
        cur.row_factory = None  # plain tuples: no sqlite3.Row wrapper per row
        rows = cur.execute(
            f"SELECT {_OBSERVED_COLUMNS} FROM items WHERE source_id = ?", (source_id,)
        ).fetchall()
        return {str(t[0]): _observed_from_tuple(t) for t in rows}

    def state_counts(self, source_id: str) -> tuple[dict[RowState, int], int]:
        """(file rows per state, file rows whose last_verdict is DEFERRED) of one source (STATE.md)."""
        by_state: dict[RowState, int] = {}
        deferred = 0
        for state, count, n_deferred in self._db.execute(
            "SELECT state, COUNT(*), SUM(last_verdict = ?) FROM items WHERE source_id = ? AND is_dir = 0 "
            "GROUP BY state ORDER BY state",
            (Verdict.DEFERRED.value, source_id),
        ).fetchall():
            by_state[_STATE_BY_VALUE[state]] = int(count)
            deferred += int(n_deferred or 0)
        return by_state, deferred

    def find_by_size(self, size: int) -> list[ItemRow]:
        """Live/dataless file rows (any source) of exactly ``size`` bytes: the inbox (name, size) dedup."""
        rows = self._db.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE size = ? AND is_dir = 0 "
            "AND state IN ('live', 'dataless') ORDER BY source_id, stable_id",
            (size,),
        ).fetchall()
        return [_item_from_row(r) for r in rows]

    def live_count(self, source_id: str) -> int:
        """Count rows in state live|dataless (the breaker denominator), files only."""
        r = self._db.execute(
            "SELECT COUNT(*) FROM items WHERE source_id = ? AND is_dir = 0 AND state IN ('live', 'dataless')",
            (source_id,),
        ).fetchone()
        return int(r[0])

    def tree_lookup(self, source_id: str) -> TreeLookup:
        """Return a callable ``stable_id -> (parent_id, name)`` over this source's rows (None if unknown)."""

        def lookup(stable_id: str) -> tuple[str | None, str] | None:
            r = self._db.execute(
                "SELECT parent_id, name FROM items WHERE source_id = ? AND stable_id = ?",
                (source_id, stable_id),
            ).fetchone()
            return None if r is None else (r[0], str(r[1]))

        return lookup

    def upsert_observed(self, item: SourceItem, *, run_id: int, verdict: Verdict, state: RowState) -> None:
        """Insert or update a row from an observation: all H0/provider fields, last_verdict, last_seen_run.

        Content hashes are NOT touched here (see ``set_content``).  A rel_path change stores prev_path.
        Two refinements keep the phase-1 signals honest: an explicit provider tombstone (``item.deleted``)
        updates only verdict/state/last_seen_run (a deleted record carries no trustworthy path or stat), and a
        DATALESS observation of an existing row keeps the H0 stat fields of the last materialised
        observation, so a change that arrived while the file was a placeholder is still seen at hydration.
        One exception to "content hashes untouched": a tombstoned row observed live again (reappearance)
        forgets its content/canonical hashes, so phase 2 says CHANGED and its pages are rebuilt instead of
        staying tombstone stubs (the conversion itself is still a converter-cache hit).
        """
        self._apply_upsert(
            self._upsert_plan(item, run_id, verdict, state, self.get_item(item.source_id, item.stable_id))
        )

    def upsert_observed_many(
        self,
        observations: Sequence[tuple[SourceItem, Verdict, RowState]],
        *,
        run_id: int,
        existing: Mapping[str, ItemRow] | None = None,
    ) -> None:
        """``upsert_observed`` for a whole pass, batched: one ``executemany`` per statement shape.

        ``existing`` maps stable_id -> the row as read before this call (ids of one source); ids absent from
        it are looked up in one batched query.  Same result as calling ``upsert_observed`` in order: an id
        observed twice is applied record by record.
        """
        if not observations:
            return
        by_source: dict[str, set[str]] = {}
        for item, _v, _s in observations:
            by_source.setdefault(item.source_id, set()).add(item.stable_id)
        rows: dict[tuple[str, str], ItemRow] = {}
        for sid, ids in by_source.items():
            known = {} if existing is None else existing
            missing = sorted(i for i in ids if i not in known)
            for stable_id, row in self.get_items(sid, missing).items():
                rows[(sid, stable_id)] = row
            for stable_id in ids:
                if stable_id in known:
                    rows[(sid, stable_id)] = known[stable_id]
        with self._atomic():
            batches: dict[str, list[tuple[object, ...]]] = {}
            done: set[tuple[str, str]] = set()
            for item, verdict, state in observations:
                key = (item.source_id, item.stable_id)
                if key in done:  # observed twice: apply what is batched so far, then re-read the row
                    self._flush(batches)
                    fresh = self.get_item(*key)
                    self._apply_upsert(self._upsert_plan(item, run_id, verdict, state, fresh))
                    continue
                done.add(key)
                for sql, params in self._upsert_plan(item, run_id, verdict, state, rows.get(key)):
                    batches.setdefault(sql, []).append(params)
            self._flush(batches)

    def _flush(self, batches: dict[str, list[tuple[object, ...]]]) -> None:
        # Statement shapes are independent (one row each), but the reappearance reset must precede the
        # UPDATE of the same row: sort so the hash-reset statement runs first.
        for sql in sorted(batches, key=lambda q: (not q.startswith(_RESET_HASHES_SQL), q)):
            self._db.executemany(sql, batches[sql])
        batches.clear()

    def _apply_upsert(self, plan: Sequence[tuple[str, tuple[object, ...]]]) -> None:
        for sql, params in plan:
            self._db.execute(sql, params)

    @staticmethod
    def _upsert_plan(
        item: SourceItem, run_id: int, verdict: Verdict, state: RowState, existing: ItemRow | None
    ) -> list[tuple[str, tuple[object, ...]]]:
        """The statements ``upsert_observed`` runs for one observation (pure: no I/O)."""
        verdict = Verdict(verdict)
        state = RowState(state)
        rel_path = _nfc(item.rel_path)
        name = _nfc(item.name)
        extra_json = _json_dumps(dict(item.extra))
        if existing is None:
            return [
                (
                    _INSERT_ITEM_SQL,
                    (
                        item.source_id,
                        item.stable_id,
                        item.parent_id,
                        name,
                        rel_path,
                        int(item.is_dir),
                        item.size,
                        item.mtime_ns,
                        item.ctime_ns,
                        item.created_ns,
                        item.ino,
                        item.mode,
                        item.gen_count,
                        int(item.dataless),
                        item.remote_hashes.quickxor,
                        item.remote_hashes.sha1,
                        item.remote_hashes.sha256,
                        item.etag,
                        item.ctag,
                        item.content_type,
                        state.value,
                        verdict.value,
                        run_id,
                        run_id,
                        extra_json,
                    ),
                )
            ]
        reason_sql = "state_reason" if existing.state is state else "NULL"
        if item.deleted:
            # A provider tombstone carries no trustworthy path or stat, but it does carry WHY the item left
            # the scope (extra "removed" / "removed_reason": deleted, moved:<folder>, moved-out-of-scope,
            # excluded).  Keep that on the row: the cycle's removal step tells a move (tombstone "moved", no
            # purge) from a real upstream deletion (review correctness-removal-reason-dropped).
            why = {k: item.extra[k] for k in _REMOVAL_KEYS if k in item.extra}
            if why:
                merged = _json_dumps({**dict(existing.extra), **why})
                return [
                    (
                        f"UPDATE items SET state = ?, state_reason = {reason_sql}, last_verdict = ?, "
                        "last_seen_run = ?, extra_json = ? WHERE source_id = ? AND stable_id = ?",
                        (state.value, verdict.value, run_id, merged, item.source_id, item.stable_id),
                    )
                ]
            return [
                (
                    f"UPDATE items SET state = ?, state_reason = {reason_sql}, last_verdict = ?, "
                    "last_seen_run = ? WHERE source_id = ? AND stable_id = ?",
                    (state.value, verdict.value, run_id, item.source_id, item.stable_id),
                )
            ]
        plan: list[tuple[str, tuple[object, ...]]] = []
        prev_path = existing.rel_path if rel_path != existing.rel_path else existing.prev_path
        keep_h0 = verdict is Verdict.DATALESS
        h0: tuple[int | None, ...] = (
            (
                existing.size,
                existing.mtime_ns,
                existing.ctime_ns,
                existing.ino,
                existing.mode,
                existing.gen_count,
            )
            if keep_h0
            else (item.size, item.mtime_ns, item.ctime_ns, item.ino, item.mode, item.gen_count)
        )
        created_ns = existing.created_ns if keep_h0 and item.created_ns is None else item.created_ns
        if existing.state is RowState.TOMBSTONE and state is not RowState.TOMBSTONE:
            plan.append((_RESET_HASHES_SQL, (item.source_id, item.stable_id)))
        plan.append(
            (
                _UPDATE_ITEM_SQL.format(reason=reason_sql),
                (
                    item.parent_id,
                    name,
                    rel_path,
                    prev_path,
                    int(item.is_dir),
                    *h0,
                    created_ns,
                    int(item.dataless),
                    item.remote_hashes.quickxor,
                    item.remote_hashes.sha1,
                    item.remote_hashes.sha256,
                    item.etag,
                    item.ctag,
                    item.content_type,
                    state.value,
                    verdict.value,
                    run_id,
                    extra_json,
                    item.source_id,
                    item.stable_id,
                ),
            )
        )
        return plan

    def touch_observed(
        self,
        source_id: str,
        stable_ids: Iterable[str],
        *,
        run_id: int,
        verdict_changed: Iterable[str] | None = None,
    ) -> int:
        """H0 fast path: stamp rows seen unchanged this pass (last_seen_run, last_verdict=unchanged).

        For observations the classifier proved identical to their row (``ClassifyContext.h0_unchanged``):
        ``upsert_observed`` would rewrite every column with the value it already holds, so only the two
        per-pass columns change.  One statement for the whole pass; returns the number of rows stamped.
        ``verdict_changed`` (optional) names the subset whose stored last_verdict is not already UNCHANGED:
        only those get the verdict written (last_verdict is indexed, so skipping it for the rest saves index
        writes); None writes it for every row.
        """
        ids = sorted(set(stable_ids))
        if not ids:
            return 0
        if verdict_changed is None:
            cur = self._db.execute(
                "UPDATE items SET last_seen_run = ?, last_verdict = ? WHERE source_id = ? "
                "AND stable_id IN (SELECT value FROM json_each(?))",
                (run_id, Verdict.UNCHANGED.value, source_id, _json_dumps(ids)),
            )
            return int(cur.rowcount)
        with self._atomic():
            cur = self._db.execute(
                "UPDATE items SET last_seen_run = ? WHERE source_id = ? "
                "AND stable_id IN (SELECT value FROM json_each(?))",
                (run_id, source_id, _json_dumps(ids)),
            )
            restamp = sorted(set(verdict_changed) & set(ids))
            if restamp:
                self._db.execute(
                    "UPDATE items SET last_verdict = ? WHERE source_id = ? "
                    "AND stable_id IN (SELECT value FROM json_each(?))",
                    (Verdict.UNCHANGED.value, source_id, _json_dumps(restamp)),
                )
        return int(cur.rowcount)

    def touch_withheld(self, source_id: str, stable_ids: Iterable[str], *, run_id: int) -> int:
        """Stamp ``last_seen_run`` (and only that) on the present file rows of files a walk listed but held
        back (``ScanResult.withheld``): the file is there, so :meth:`unlisted_count` does not count it and
        :meth:`unseen_live` never offers it as a deletion candidate. A held-back file with no row (a new
        file still being written) stamps nothing. Returns the number of rows stamped."""
        ids = sorted(set(stable_ids))
        if not ids:
            return 0
        states = [s.value for s in _PRESENT_STATES]
        cur = self._db.execute(
            "UPDATE items SET last_seen_run = ? WHERE source_id = ? AND is_dir = 0 "
            f"AND state IN ({', '.join('?' for _ in states)}) "
            "AND stable_id IN (SELECT value FROM json_each(?))",
            (run_id, source_id, *states, _json_dumps(ids)),
        )
        return int(cur.rowcount)

    def _update_item(self, sql: str, params: Sequence[object], source_id: str, stable_id: str) -> None:
        cur = self._db.execute(sql, (*params, source_id, stable_id))
        if cur.rowcount != 1:
            raise KeyError(f"no item {source_id}/{stable_id}")

    def set_content(
        self,
        source_id: str,
        stable_id: str,
        *,
        content_sha256: str,
        canonical_sha256: str,
        canonical_method: str,
        canonical_parts: Sequence[tuple[str, str]],
    ) -> None:
        """Record H1 inputs after a successful fetch."""
        _check_sha256(content_sha256, "content_sha256")
        _check_sha256(canonical_sha256, "canonical_sha256")
        parts = sorted((str(p), str(h)) for p, h in canonical_parts)
        self._update_item(
            "UPDATE items SET content_sha256 = ?, canonical_sha256 = ?, canonical_method = ?, "
            "canonical_parts = ? WHERE source_id = ? AND stable_id = ?",
            (content_sha256, canonical_sha256, canonical_method, _json_dumps([list(p) for p in parts])),
            source_id,
            stable_id,
        )

    def set_verdict(self, source_id: str, stable_id: str, verdict: Verdict) -> None:
        """Update last_verdict only (phase 2/3 outcomes, DEFERRED, ERROR)."""
        self._update_item(
            "UPDATE items SET last_verdict = ? WHERE source_id = ? AND stable_id = ?",
            (Verdict(verdict).value,),
            source_id,
            stable_id,
        )

    def retry_settled_failure_rows(
        self, reason_prefix: str, *, retried_meta: str, done_key: str
    ) -> list[tuple[str, str]]:
        """Once per manifest (meta ``done_key``): give every failed conversion's stub that a build before the
        retry settled the ERROR verdict again, so the classifier carries it as pending and the cycle's early
        cutoff tries it again, as it tries a failure of this build (B13 round 18 V65). Such a build left
        ERROR for one cycle and then settled the stub as unchanged for good. A quarantined file whose
        ``state_reason`` starts ``reason_prefix`` and not already ERROR, but not a local online-only one
        (``dataless``), which waits for new bytes; a Graph file is fetched again within the run's download
        budget, as the retry fetches a failure of this build; not one whose stable id is in its source's
        ``retried_meta`` record, which a build with the retry has tried already. The flag is written in the
        same transaction. Returns the (source id, stable id) of each row moved, so the cycle can tell which
        this run then converted (B13 round 21 Y28)."""
        moved: list[tuple[str, str]] = []
        with self._atomic():
            if self.get_meta(done_key) is not None:
                return []
            rows = self._db.execute(
                "SELECT source_id, stable_id FROM items WHERE state = ? AND is_dir = 0 AND dataless = 0 "
                "AND substr(state_reason, 1, ?) = ? AND (last_verdict IS NULL OR last_verdict != ?)",
                (RowState.QUARANTINED.value, len(reason_prefix), reason_prefix, Verdict.ERROR.value),
            ).fetchall()
            tried: dict[str, set[str]] = {}
            for source_id, stable_id in rows:
                if source_id not in tried:
                    try:
                        held = json.loads(self.get_meta(retried_meta + source_id) or "{}")
                    except ValueError:
                        held = {}
                    tried[source_id] = {str(k) for k in held} if isinstance(held, dict) else set()
                if stable_id in tried[source_id]:
                    continue
                self._db.execute(
                    "UPDATE items SET last_verdict = ? WHERE source_id = ? AND stable_id = ?",
                    (Verdict.ERROR.value, source_id, stable_id),
                )
                moved.append((str(source_id), str(stable_id)))
            self.set_meta(done_key, "1")
        return moved

    def set_state(self, source_id: str, stable_id: str, state: RowState, reason: str | None) -> None:
        """Set a row's state (quarantine, refuse, tombstone, restore to live)."""
        self._update_item(
            "UPDATE items SET state = ?, state_reason = ? WHERE source_id = ? AND stable_id = ?",
            (RowState(state).value, reason),
            source_id,
            stable_id,
        )

    def pending_work(self, source_id: str) -> list[ItemRow]:
        """Rows whose last_verdict is CREATED/MAYBE_CHANGED/CHANGED/DEFERRED/ERROR (not yet published).

        This is what lets a delta cursor advance safely when a budget deferred work: the work is durable here.
        Also returned: DATALESS rows that were never materialised (``content_sha256`` NULL), the contract's
        "DATALESS with no content yet -> fetch within budget".  Tombstones and directories never are.
        """
        verdicts = [v.value for v in _PENDING_VERDICTS]
        rows = self._db.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ? AND is_dir = 0 AND state != 'tombstone' "
            f"AND (last_verdict IN ({', '.join('?' for _ in verdicts)}) "
            "OR (last_verdict = 'dataless' AND content_sha256 IS NULL)) ORDER BY stable_id",
            (source_id, *verdicts),
        ).fetchall()
        return [_item_from_row(r) for r in rows]

    def unseen_live(self, source_id: str, run_id: int) -> list[ItemRow]:
        """Live/dataless file rows whose last_seen_run < run_id, ordered by stable_id (deletion
        candidates).

        Quarantined and refused rows are included too: they exist upstream exactly like live rows (their
        page is a stub), so their absence from a complete listing is the same evidence of deletion.
        """
        states = [s.value for s in _PRESENT_STATES]
        rows = self._db.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ? AND is_dir = 0 AND last_seen_run < ? "
            f"AND state IN ({', '.join('?' for _ in states)}) ORDER BY stable_id",
            (source_id, run_id, *states),
        ).fetchall()
        return [_item_from_row(r) for r in rows]

    def unlisted_count(self, source_id: str, *, since: int = 0) -> int:
        """How many of the source's present file rows its newest FULL pass did not list (``last_seen_run``
        below that pass's run), of those last listed at or after run ``since``: the deletion candidates a
        first complete listing checks (:meth:`unseen_live` then). A count, never a path.

        0 when no FULL pass is recorded, and when the newest one recorded an error: a pass that failed
        after its walk but before its transaction committed has a ``run_sources`` row and stamped no row,
        so every file would count as not listed."""
        return len(self.unlisted_paths(source_id, since=since))

    def unlisted_paths(self, source_id: str, *, since: int = 0) -> list[str]:
        """The relative paths of the rows :meth:`unlisted_count` counts, by the same rule, for a caller that
        says where they are (the loop's "in all" clause: which of them lie under the gone empty folders, B13
        round 15 S44). Read only for a wait that names them, never shown."""
        walk = self._db.execute(
            "SELECT run_id, error FROM run_sources WHERE source_id = ? AND pass_kind = ? "
            "ORDER BY run_id DESC LIMIT 1",
            (source_id, PassKind.FULL.value),
        ).fetchone()
        if walk is None or walk[1] is not None:
            return []
        states = [s.value for s in _PRESENT_STATES]
        rows = self._db.execute(
            "SELECT rel_path FROM items WHERE source_id = ? AND is_dir = 0 "
            f"AND state IN ({', '.join('?' for _ in states)}) AND last_seen_run >= ? AND last_seen_run < ?",
            (source_id, *states, since, int(walk[0])),
        ).fetchall()
        return [str(r[0]) for r in rows]

    def rekey(self, source_id: str, old_id: str, new_id: str) -> None:
        """Safe-save continuity: move the old row's content hashes and outputs to the new stable id, drop
        old.

        Works whether or not the new id's row was already upserted.  The old row's first_seen_run, principal,
        sensitivity label and a quarantined/refused state (with its reason) carry over; the observation fields
        of the new row win.  Tombstone rows follow the id too.
        """
        if old_id == new_id:
            return
        with self._atomic():
            old = self.get_item(source_id, old_id)
            if old is None:
                raise KeyError(f"no item {source_id}/{old_id} to rekey")
            self._record_alias(source_id, old_id, new_id)
            self._db.execute(
                "UPDATE OR IGNORE redacted_items SET stable_id = ? WHERE source_id = ? AND stable_id = ?",
                (new_id, source_id, old_id),
            )
            new = self.get_item(source_id, new_id)
            if new is None:
                self._db.execute(
                    "UPDATE items SET stable_id = ? WHERE source_id = ? AND stable_id = ?",
                    (new_id, source_id, old_id),
                )
            else:
                carried_state = (
                    old.state if old.state in (RowState.QUARANTINED, RowState.REFUSED) else new.state
                )
                carried_reason = old.state_reason if carried_state is old.state else new.state_reason
                prev_path = old.rel_path if old.rel_path != new.rel_path else new.prev_path
                self._db.execute(
                    "UPDATE items SET content_sha256 = ?, canonical_sha256 = ?, canonical_method = ?, "
                    "canonical_parts = ?, first_seen_run = ?, principal = COALESCE(principal, ?), "
                    "sensitivity_label = COALESCE(sensitivity_label, ?), state = ?, state_reason = ?, "
                    "prev_path = ? WHERE source_id = ? AND stable_id = ?",
                    (
                        old.content_sha256,
                        old.canonical_sha256,
                        old.canonical_method,
                        _json_dumps([list(p) for p in old.canonical_parts]),
                        min(old.first_seen_run, new.first_seen_run),
                        old.principal,
                        old.sensitivity_label,
                        carried_state.value,
                        carried_reason,
                        prev_path,
                        source_id,
                        new_id,
                    ),
                )
                stray = self._db.execute(
                    "DELETE FROM outputs WHERE source_id = ? AND stable_id = ?", (source_id, new_id)
                ).rowcount
                if stray:
                    _log.warning("rekey %s: dropped %d output rows of the new id", source_id, stray)
                self._db.execute(
                    "DELETE FROM items WHERE source_id = ? AND stable_id = ?", (source_id, old_id)
                )
            self._db.execute(
                "UPDATE outputs SET stable_id = ? WHERE source_id = ? AND stable_id = ?",
                (new_id, source_id, old_id),
            )
            self._db.execute(
                "UPDATE tombstones SET stable_id = ? WHERE source_id = ? AND stable_id = ?",
                (new_id, source_id, old_id),
            )
            self._db.execute(
                "UPDATE items SET parent_id = ? WHERE source_id = ? AND parent_id = ?",
                (new_id, source_id, old_id),
            )

    def _record_alias(self, source_id: str, old_id: str, new_id: str) -> None:
        """Retire ``old_id`` into ``item_aliases`` (the chain follows the item; the first id stays origin)."""
        origin = self._db.execute(
            "SELECT 1 FROM item_aliases WHERE source_id = ? AND stable_id = ? AND origin = 1",
            (source_id, old_id),
        ).fetchone()
        self._db.execute(
            "UPDATE item_aliases SET stable_id = ? WHERE source_id = ? AND stable_id = ?",
            (new_id, source_id, old_id),
        )
        self._db.execute(
            "INSERT OR REPLACE INTO item_aliases (source_id, alias_id, stable_id, origin) "
            "VALUES (?, ?, ?, ?)",
            (source_id, old_id, new_id, 0 if origin is not None else 1),
        )

    def durable_id(self, source_id: str, stable_id: str) -> str:
        """The item's durable key: its first stable id (kept across safe-save rekeys), else ``stable_id``.

        Pages (frontmatter ``stable_id``) and shards name items by this key, so a rekey moves no committed
        byte; ``aliases_of`` / ``resolve_alias`` map between it and the current id."""
        r = self._db.execute(
            "SELECT alias_id FROM item_aliases WHERE source_id = ? AND stable_id = ? AND origin = 1",
            (source_id, stable_id),
        ).fetchone()
        return str(r[0]) if r is not None else stable_id

    def aliases_of(self, source_id: str, stable_id: str) -> list[str]:
        """Every retired id of the item whose current id is ``stable_id`` (sorted; empty = never rekeyed)."""
        return sorted(
            str(r[0])
            for r in self._db.execute(
                "SELECT alias_id FROM item_aliases WHERE source_id = ? AND stable_id = ?",
                (source_id, stable_id),
            ).fetchall()
        )

    def resolve_alias(self, source_id: str, any_id: str) -> str | None:
        """The current id of the item that once carried ``any_id`` (None when it is no retired id)."""
        r = self._db.execute(
            "SELECT stable_id FROM item_aliases WHERE source_id = ? AND alias_id = ?", (source_id, any_id)
        ).fetchone()
        return str(r[0]) if r is not None else None

    def mark_for_rescreen(
        self,
        suffixes: Sequence[str],
        withheld_suffixes: Sequence[str] = (),
        *,
        unread_only: bool = False,
        queued: set[tuple[str, str]] | None = None,
        marked: set[tuple[str, str]] | None = None,
    ) -> int:
        """Queue every published or policy-refused file named with one of ``suffixes`` for a re-screen.

        A ``[policy]`` change must re-decide label-capable files already in the mirror: their content
        hashes are forgotten (phase 2 then says CHANGED, so the converter runs again under the new policy
        and the label screen decides) and their verdict becomes MAYBE_CHANGED.  Returns the row count.

        ``withheld_suffixes``: a refused row whose reason is ``no converter for <suffix>`` with one of them
        is a file a label rule may have withheld by its name, with no byte read (a Graph or online-only
        ``.msg``, an image): it is decided again too, or it kept the stub after the rule was lifted, since
        an unchanged Graph row is never pending work and no re-read downloads (B13 round 6 G52).

        ``unread_only``: mark only such a row with no byte read (no content hash).  Set while the new policy
        still has a label rule on: a binary ``.msg`` read on this Mac stays withheld under it, so re-reading
        it on every ``[policy]`` tweak only counted it as newly converted and refused (B13 round 7 H47).  Once
        the rule is lifted every such row is marked, a read one that has gone online-only included.

        ``queued``: when given, the (source_id, stable_id) of every row the ``withheld_suffixes`` arm marks
        are added to it, so the sync that converts one, this one or a later one, counts it as re-screened
        (B13 round 21 Y73).

        ``marked``: when given, the (source_id, stable_id) of every row marked are added to it, so the cycle
        can count the mail label reader's re-screen as its own, row by row (B13 round 31 C518)."""
        from agentsync.convert import NO_CONVERTER_PREFIX  # noqa: PLC0415 - the manifest imports no converter

        like = " OR ".join("lower(name) LIKE ?" for _ in suffixes) or "0"
        withheld = [NO_CONVERTER_PREFIX + s.lower() for s in withheld_suffixes]
        unread = " AND content_sha256 IS NULL" if unread_only else ""
        named = f" OR (state_reason IN ({', '.join('?' for _ in withheld)}){unread})" if withheld else ""
        if queued is not None and withheld:  # before the update, which forgets the hash ``unread`` reads
            queued.update(
                (str(r[0]), str(r[1]))
                for r in self._db.execute(
                    "SELECT source_id, stable_id FROM items WHERE is_dir = 0 AND state = 'refused' "
                    f"AND state_reason IN ({', '.join('?' for _ in withheld)}){unread} AND ({like})",
                    (*withheld, *(f"%{s.lower()}" for s in suffixes)),
                )
            )
        where = (
            "WHERE is_dir = 0 AND (state IN ('live', 'dataless') "
            f"OR (state = 'refused' AND (state_reason LIKE 'refused: %'{named}))) AND ({like})"
        )
        args = (*withheld, *(f"%{s.lower()}" for s in suffixes))
        if marked is not None:
            marked.update(
                (str(r[0]), str(r[1]))
                for r in self._db.execute(f"SELECT source_id, stable_id FROM items {where}", args)
            )
        cur = self._db.execute(
            "UPDATE items SET content_sha256 = NULL, canonical_sha256 = NULL, canonical_method = NULL, "
            f"canonical_parts = NULL, last_verdict = ? {where}",
            (Verdict.MAYBE_CHANGED.value, *args),
        )
        return int(cur.rowcount)

    def mark_quarantined_rescreen(
        self, reason: str, source_ids: Sequence[str], *, only: Iterable[tuple[str, str]] | None = None
    ) -> tuple[int, list[tuple[str, str]]]:
        """Queue the file rows of ``source_ids`` quarantined with ``reason`` (and in ``only``, when given)
        for a re-screen, as ``mark_for_rescreen`` does: hashes forgotten, verdict MAYBE_CHANGED.  Only a row
        on this Mac is marked; returns the count marked and the (source_id, stable_id) of the online-only
        rows left as they were (a re-screen never downloads)."""
        if not source_ids:
            return 0, []
        wanted = None if only is None else set(only)
        rows = self._db.execute(
            "SELECT source_id, stable_id, dataless FROM items WHERE is_dir = 0 AND state = 'quarantined' "
            f"AND state_reason = ? AND source_id IN ({', '.join('?' for _ in source_ids)}) "
            "ORDER BY source_id, stable_id",
            (reason, *source_ids),
        ).fetchall()
        picked = [r for r in rows if wanted is None or (str(r[0]), str(r[1])) in wanted]
        local = [(str(r[0]), str(r[1])) for r in picked if not r[2]]
        for sid, stable in local:
            self._db.execute(
                "UPDATE items SET content_sha256 = NULL, canonical_sha256 = NULL, canonical_method = NULL, "
                "canonical_parts = NULL, last_verdict = ? WHERE source_id = ? AND stable_id = ?",
                (Verdict.MAYBE_CHANGED.value, sid, stable),
            )
        return len(local), [(str(r[0]), str(r[1])) for r in picked if r[2]]

    def pending_named(self, suffixes: Sequence[str]) -> int:
        """How many rows named with one of ``suffixes`` are pending work (the re-screen backlog)."""
        like = " OR ".join("lower(name) LIKE ?" for _ in suffixes) or "0"
        pending = [v.value for v in _PENDING_VERDICTS]
        r = self._db.execute(
            f"SELECT COUNT(*) FROM items WHERE is_dir = 0 AND state != 'tombstone' AND ({like}) "
            f"AND last_verdict IN ({', '.join('?' for _ in pending)})",
            (*(f"%{s.lower()}" for s in suffixes), *pending),
        ).fetchone()
        return int(r[0])

    def produced_by(self, source_id: str) -> list[tuple[str, str, str | None]]:
        """What made the pages of ``source_id``'s files that are on this Mac: each distinct (converter id,
        converter version, stub reason), the reason None for a file with pages.

        The cycle asks this before it reads anything again, so that a source with nothing outdated costs
        one query and decodes no row.  The id and version are those of the cache row of the page's action
        key: the H2 early cutoff moves that key (and, since B13 round 41 C2021, the options hash) and leaves
        the ``outputs`` converter columns as they were (B13 round 42 C2248), so the cache row is the one that
        says which version last converted the file.  Where it is gone the ``outputs`` columns stand in.
        Online-only files, directories and tombstones are left out, and so is a stub that is not its item's
        own state (a ``duplicate-of`` stub, a failed conversion), but for the stub of a
        conversion whose converter could not start (version ``unavailable``), which read no byte of the
        file: the cycle reads it again once that converter starts (B13 round 17 U3)."""
        rows = self._db.execute(
            "SELECT DISTINCT COALESCE(c.converter_id, o.converter_id), "
            "COALESCE(c.converter_version, o.converter_version), "
            "CASE WHEN o.status = 'ok' THEN NULL ELSE i.state_reason END "
            "FROM items i JOIN outputs o ON o.source_id = i.source_id AND o.stable_id = i.stable_id "
            "LEFT JOIN cache c ON c.action_key = o.action_key "
            "WHERE i.source_id = ? AND i.is_dir = 0 AND i.dataless = 0 "
            "AND COALESCE(c.converter_id, o.converter_id) IS NOT NULL "
            "AND COALESCE(c.converter_version, o.converter_version) IS NOT NULL "
            "AND ((o.status = 'ok' AND i.state = 'live') OR (o.status = i.state "
            "AND i.state IN ('quarantined', 'refused') AND i.state_reason IS NOT NULL) "
            "OR (o.status = 'failed' AND i.state = 'quarantined' AND i.state_reason IS NOT NULL "
            "AND COALESCE(c.converter_version, o.converter_version) = 'unavailable')) ORDER BY 1, 2, 3",
            (source_id,),
        ).fetchall()
        return [(str(r[0]), str(r[1]), None if r[2] is None else str(r[2])) for r in rows]

    def _reread_rows(
        self,
        columns: str,
        source_id: str,
        targets: Sequence[tuple[str, str, str | None, str]],
        skip: Iterable[str],
        *,
        tail: str,
        params: Sequence[object] = (),
    ) -> list[sqlite3.Row]:
        """``columns`` of the rows of ``source_id`` that ``targets`` name (see ``reread_candidates``).
        ``tail`` is the rest of the statement, more of the WHERE clause included, with ``params``.  The
        targets go in as bound values, a few hundred a statement, so a row can come back more than once."""
        skipped = _json_dumps(sorted(set(skip)))
        rows: list[sqlite3.Row] = []
        for start in range(0, len(targets), _REREAD_TARGETS):
            chunk = targets[start : start + _REREAD_TARGETS]
            sql = _REREAD_SQL.format(values=", ".join("(?, ?, ?, ?)" for _ in chunk), columns=columns)
            flat = [value for target in chunk for value in target]
            rows += self._db.execute(sql + tail, (*flat, source_id, skipped, *params)).fetchall()
        return rows

    def reread_candidates(
        self,
        source_id: str,
        targets: Sequence[tuple[str, str, str | None, str]],
        *,
        seen_run: int,
        skip: Iterable[str] = (),
        after: str = "",
        limit: int,
    ) -> list[ItemRow]:
        """Up to ``limit`` files of ``source_id`` to read again, in stable-id order from past ``after``.

        A target is (converter id, converter version, stub reason or None, suffix): what ``produced_by``
        returns, for a name that ends in the lower-case suffix.  A file is a candidate when a target names
        what made its pages (reason None: a live file with OK pages) or its stub (the reason is the row's
        ``state_reason``; a quarantined or refused file).

        Only a file the pass of run ``seen_run`` listed and left ``unchanged`` is one, and only while it is
        on this Mac: a file that is pending, was just classified deleted, is absent from the listing or is
        online-only is never read again.  ``skip`` names stable ids to leave out."""
        found: dict[str, ItemRow] = {}
        tail = (
            " AND i.stable_id > ? AND i.last_verdict = ? AND i.last_seen_run = ? ORDER BY i.stable_id LIMIT ?"
        )
        params = (after, Verdict.UNCHANGED.value, seen_run, limit)
        for r in self._reread_rows(_ITEM_COLUMNS, source_id, targets, skip, tail=tail, params=params):
            row = _item_from_row(r)
            found[row.stable_id] = row
        return [found[stable_id] for stable_id in sorted(found)][:limit]

    def reread_left(
        self,
        source_id: str,
        targets: Sequence[tuple[str, str, str | None, str]],
        *,
        skip: Iterable[str] = (),
        only: str | None = None,
    ) -> bool:
        """True while a file of ``source_id`` that ``targets`` name is on this Mac and not in ``skip``,
        whatever its verdict and whether or not the last pass listed it (``reread_candidates`` may not
        return it yet: it is pending, or the pass stopped before it).  With ``only`` the question is about
        that one stable id: the work queue asks it of a file it has in hand."""
        if only is None:
            return bool(self._reread_rows("1", source_id, targets, skip, tail=" LIMIT 1"))
        tail = " AND i.stable_id = ? LIMIT 1"
        return bool(self._reread_rows("1", source_id, targets, skip, tail=tail, params=(only,)))

    def reread_count(
        self,
        source_id: str,
        targets: Sequence[tuple[str, str, str | None, str]],
        *,
        skip: Iterable[str] = (),
    ) -> int:
        """How many files ``reread_left`` is True for: the files of ``source_id`` still to read again.
        The cycle asks once per source it looked at, for its run record.  A file that two statements name
        is counted once."""
        return len({str(r[0]) for r in self._reread_rows("i.stable_id", source_id, targets, skip, tail="")})

    def set_redacted(self, source_id: str, stable_id: str) -> None:
        """Record that the item's name/path carries a credential: pages, shards and QUARANTINE.tsv show a
        redacted, hashed form of its path from now on (``redacted_path``)."""
        self._db.execute(
            "INSERT OR IGNORE INTO redacted_items (source_id, stable_id) VALUES (?, ?)",
            (source_id, stable_id),
        )

    def is_redacted(self, source_id: str, stable_id: str) -> bool:
        """True when the item's path must never be written in clear (see ``set_redacted``)."""
        r = self._db.execute(
            "SELECT 1 FROM redacted_items WHERE source_id = ? AND stable_id = ?", (source_id, stable_id)
        ).fetchone()
        return r is not None

    def redacted_ids(self, source_id: str) -> set[str]:
        """Stable ids of one source whose paths are redacted."""
        return {
            str(r[0])
            for r in self._db.execute(
                "SELECT stable_id FROM redacted_items WHERE source_id = ?", (source_id,)
            ).fetchall()
        }

    def record_run_changes(
        self, run_id: int, changes: Sequence[MirrorChange], *, replace: bool = False
    ) -> None:
        """Append (or with ``replace``, rewrite) the mirror changes of ``run_id``, durably and in the
        caller's transaction: a crash before the commit leaves them for the next cycle to describe (its
        subject, body and CHANGELOG), instead of a bare ``sync: 0a 0m 0r 0d`` (design 4.7)."""
        with self._atomic():
            if replace:
                self._db.execute("DELETE FROM run_changes WHERE run_id = ?", (run_id,))
            r = self._db.execute(
                "SELECT COALESCE(MAX(seq), -1) FROM run_changes WHERE run_id = ?", (run_id,)
            ).fetchone()
            start = int(r[0]) + 1
            self._db.executemany(
                "INSERT INTO run_changes "
                "(run_id, seq, op, path, source_id, stable_id, prev_path, unit_removed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        run_id,
                        start + n,
                        c.op.value,
                        c.path,
                        c.source_id,
                        c.stable_id,
                        c.prev_path,
                        int(c.unit_removed),
                    )
                    for n, c in enumerate(changes)
                ],
            )

    def failed_runs_with_changes(self, before: int) -> list[int]:
        """The runs before ``before`` that ended ``failed`` (the land gate blocked it, or the cycle failed)
        and still have recorded mirror changes, oldest first: no commit has landed since, which clears them
        (B13 round 47 C3228; round 48 C3444: failed is not only blocked)."""
        return [run for run, _cause in self.failed_runs_by_cause(before)]

    def failed_runs_by_cause(self, before: int) -> list[tuple[int, str]]:
        """:meth:`failed_runs_with_changes` with each run's cause: ``blocked`` when its counts hold
        ``land_gate_blocked: 1`` (the land gate held its commit), else ``failed``, a run recorded before that
        key too (B13 round 48 C3444, ruling 222: a key in the counts, no column, for the older installed build
        that reads the same manifest)."""
        rows = self._db.execute(
            "SELECT DISTINCT rc.run_id, r.counts_json FROM run_changes rc "
            "JOIN runs r ON r.run_id = rc.run_id "
            "WHERE r.status = 'failed' AND rc.run_id < ? ORDER BY rc.run_id",
            (before,),
        ).fetchall()
        out: list[tuple[int, str]] = []
        for run_id, raw in rows:
            try:
                doc = json.loads(raw or "{}")
            except ValueError:
                doc = {}
            blocked = isinstance(doc, dict) and doc.get("land_gate_blocked") == 1
            out.append((int(run_id), "blocked" if blocked else "failed"))
        return out

    def run_changes(self, run_id: int) -> list[MirrorChange]:
        """The mirror changes recorded for ``run_id``, in production order.

        ``unit_removed`` is the stored flag (``run_changes.unit_removed``, written by
        :meth:`record_run_changes`), so a unit-removed change carried through two crashed runs still reads m
        (B13 round 44 C2704 with C2648, ruling 182).  A row an older build wrote holds NULL there and is
        derived as before: a D change whose path's tombstone was written by the same run with reason
        ``unit-removed``, which add_tombstone writes in the transaction that records the change (B13 round 43
        C2507 with C2444, ruling 164); that join is kept, never loosened."""
        flag = "rc.unit_removed" if _has_column(self._db, "run_changes", "unit_removed") else "NULL"
        return [
            MirrorChange(
                ChangeOp(r[0]),
                str(r[1]),
                str(r[2]),
                str(r[3]),
                r[4],
                unit_removed=(
                    bool(r[6])
                    if r[6] is not None
                    else r[0] == ChangeOp.DELETED.value and r[5] == UNIT_REMOVED_REASON
                ),
            )
            for r in self._db.execute(
                f"SELECT rc.op, rc.path, rc.source_id, rc.stable_id, rc.prev_path, t.reason, {flag} "
                "FROM run_changes rc LEFT JOIN tombstones t "
                "ON t.output_path = rc.path AND t.deleted_run = rc.run_id "
                "WHERE rc.run_id = ? ORDER BY rc.seq",
                (run_id,),
            ).fetchall()
        ]

    def clear_run_changes(self, up_to_run: int) -> None:
        """Forget the recorded changes and restores of ``up_to_run`` and every earlier run (their commit
        landed, or this run made none and ended unblocked; C3714)."""
        self._db.execute("DELETE FROM run_changes WHERE run_id <= ?", (up_to_run,))
        self._db.execute("DELETE FROM run_restores WHERE run_id <= ?", (up_to_run,))

    def clear_run_changes_of(self, run_id: int) -> None:
        """Forget the recorded changes of ``run_id`` alone: a crashed run's, once the next run carried them.
        An earlier run the land gate blocked keeps its rows until a commit lands (B13 round 48 C3411, ruling
        224)."""
        self._db.execute("DELETE FROM run_changes WHERE run_id = ?", (run_id,))
        self._db.execute("DELETE FROM run_restores WHERE run_id = ?", (run_id,))

    def record_run_restores(self, run_id: int, restores: Iterable[tuple[str, str]]) -> None:
        """Record each ``(source_id, path)`` of a mirror page ``run_id`` put back after a hand delete, so the
        commit that later lands a blocked or failed run's changes names its restores too: the in-memory note
        died with the run (B13 round 49 C3714, ruling 236). An additive table, created on open with no
        schema-version bump (an older build ignores it), apart from ``run_changes``, whose op letters an
        older build parses; cleared with ``run_changes``."""
        with self._atomic():
            self._db.executemany(
                "INSERT OR IGNORE INTO run_restores (run_id, source_id, path) VALUES (?, ?, ?)",
                [(run_id, sid, path) for sid, path in restores],
            )

    def run_restores(self, run_id: int) -> list[tuple[str, str]]:
        """The ``(source_id, path)`` pages :meth:`record_run_restores` recorded for ``run_id``, by path."""
        return [
            (str(r[0]), str(r[1]))
            for r in self._db.execute(
                "SELECT source_id, path FROM run_restores WHERE run_id = ? ORDER BY path", (run_id,)
            ).fetchall()
        ]

    def mark_absent(self, source_id: str, stable_ids: Iterable[str], run_id: int) -> None:
        """Record the first complete pass that did not list these rows (``extra.absent_since_run``).

        The next observation of a row rewrites ``extra_json`` and so clears the mark; a row still absent in
        a later complete pass is a real deletion candidate (local/inbox two-pass rule, see the cycle)."""
        ids = sorted(set(stable_ids))
        for start in range(0, len(ids), _ID_CHUNK):
            chunk = ids[start : start + _ID_CHUNK]
            self._db.execute(
                "UPDATE items SET extra_json = json_set(extra_json, '$.absent_since_run', ?) "
                f"WHERE source_id = ? AND stable_id IN ({', '.join('?' for _ in chunk)}) "
                "AND json_extract(extra_json, '$.absent_since_run') IS NULL",
                (run_id, source_id, *chunk),
            )

    def present_counts(self) -> dict[str, int]:
        """source_id -> number of non-directory rows that exist upstream (every source the manifest knows)."""
        return present_counts_on(self._db)

    def absent_counts(self) -> dict[str, int]:
        """source_id -> present rows a complete pass did not list (``extra.absent_since_run``), removed by a
        later complete pass if still missing. A tombstone keeps its mark, so only present states count."""
        states = [st.value for st in _PRESENT_STATES]
        return {
            str(r[0]): int(r[1])
            for r in self._db.execute(
                "SELECT source_id, COUNT(*) FROM items WHERE is_dir = 0 "
                "AND extra_json LIKE '%absent_since_run%' "
                "AND json_extract(extra_json, '$.absent_since_run') IS NOT NULL "
                f"AND state IN ({', '.join('?' for _ in states)}) GROUP BY source_id ORDER BY source_id",
                states,
            ).fetchall()
        }

    def clear_absent_marks(self, source_id: str, run_id: int) -> int:
        """Drop ``extra.absent_since_run`` from rows observed in ``run_id`` (the H0 fast path does not
        rewrite ``extra_json``, so a file that came back unchanged would otherwise keep its old mark)."""
        probe = self._db.execute(
            "SELECT 1 FROM items WHERE source_id = ? AND extra_json LIKE '%absent_since_run%' LIMIT 1",
            (source_id,),
        ).fetchone()
        if probe is None:
            return 0
        cur = self._db.execute(
            "UPDATE items SET extra_json = json_remove(extra_json, '$.absent_since_run') "
            "WHERE source_id = ? AND last_seen_run = ? "
            "AND json_extract(extra_json, '$.absent_since_run') IS NOT NULL",
            (source_id, run_id),
        )
        return int(cur.rowcount)

    def descendants(self, source_id: str, dir_id: str) -> list[ItemRow]:
        """Every row below the directory ``dir_id`` (by parent_id, breadth-first; tombstones included)."""
        out: list[ItemRow] = []
        queue = [dir_id]
        seen = {dir_id}
        while queue:
            parent = queue.pop(0)
            rows = self._db.execute(
                f"SELECT {_ITEM_COLUMNS} FROM items WHERE source_id = ? AND parent_id = ? ORDER BY stable_id",
                (source_id, parent),
            ).fetchall()
            for r in rows:
                row = _item_from_row(r)
                if row.stable_id in seen:
                    continue
                seen.add(row.stable_id)
                out.append(row)
                if row.is_dir:
                    queue.append(row.stable_id)
        return out

    def forget_item(self, source_id: str, stable_id: str) -> None:
        """Delete every manifest trace of one item (row, outputs, tombstones, aliases); pages are the
        caller's."""
        with self._atomic():
            self._db.execute(
                "DELETE FROM redacted_items WHERE source_id = ? AND stable_id = ?", (source_id, stable_id)
            )
            for table in ("outputs", "tombstones"):
                self._db.execute(
                    f"DELETE FROM {table} WHERE source_id = ? AND stable_id = ?", (source_id, stable_id)
                )
            self._db.execute(
                "DELETE FROM item_aliases WHERE source_id = ? AND stable_id = ?", (source_id, stable_id)
            )
            self._db.execute(
                "DELETE FROM items WHERE source_id = ? AND stable_id = ?", (source_id, stable_id)
            )
            self._fold_paths = None

    def rederive_paths(self, source_id: str, root_id: str | None) -> list[tuple[str, str, str]]:
        """Recompute rel_path from the id->(parent, name) tree; return (stable_id, old, new) that changed.

        ``root_id`` is the scope root (drive folder id) or None for the drive root.  O(changed subtree).

        Rules: the scope root itself (``root_id``, or with ``root_id`` None a directory row with no parent and
        rel_path "") is "" and keeps its row; a row whose parent is the scope root or None sits at the top
        level (path = name).  Rows whose chain reaches an unknown id, or a cycle, are left untouched (logged).
        One read of the source's (id, parent, name, path) columns, writes only for rows whose path moved; a
        changed row gets prev_path = its old path.  Tombstone rows are used for the tree but never rewritten.
        """
        rows = self._db.execute(
            "SELECT stable_id, parent_id, name, rel_path, is_dir, state FROM items WHERE source_id = ?",
            (source_id,),
        ).fetchall()
        node: dict[str, tuple[str | None, str, str, bool, str]] = {
            str(r[0]): (r[1], _nfc(str(r[2])), str(r[3]), bool(r[4]), str(r[5])) for r in rows
        }

        def is_root(sid: str) -> bool:
            if root_id is not None:
                return sid == root_id
            parent, _name, rel, is_dir, _state = node[sid]
            return parent is None and is_dir and rel == ""

        memo: dict[str, str | None] = {}

        def derive(sid: str) -> str | None:
            chain: list[str] = []
            cur = sid
            base: str | None
            while True:
                if cur in memo:
                    base = memo[cur]
                    break
                if is_root(cur):
                    memo[cur] = ""
                    base = ""
                    break
                chain.append(cur)
                parent = node[cur][0]
                if parent is None:
                    base = "" if root_id is None else None  # outside a sub-folder scope: not ours to derive
                    break
                if root_id is not None and parent == root_id:
                    base = ""
                    break
                if parent not in node:
                    base = None
                    break
                if parent in chain:
                    _log.warning(
                        "rederive_paths %s: parent cycle at %s; paths left untouched", source_id, parent
                    )
                    base = None
                    break
                cur = parent
            for member in reversed(chain):
                if base is not None:
                    name = node[member][1]
                    base = name if base == "" else f"{base}/{name}"
                memo[member] = base
            return memo[sid]

        changes: list[tuple[str, str, str]] = []
        for sid in sorted(node):
            if is_root(sid):
                continue
            new_path = derive(sid)
            _parent, _name, old_path, _is_dir, state = node[sid]
            if new_path is None:
                continue
            if new_path != old_path and state != RowState.TOMBSTONE.value:
                changes.append((sid, old_path, new_path))
        if changes:
            with self._atomic():
                for sid, old_path, new_path in changes:
                    self._db.execute(
                        "UPDATE items SET rel_path = ?, prev_path = ? WHERE source_id = ? AND stable_id = ?",
                        (new_path, old_path, source_id, sid),
                    )
        return changes

    def find_by_canonical(self, canonical_sha256: str) -> list[ItemRow]:
        """Rows (any source, live) with this canonical hash — inbox duplicate / alias-of detection."""
        rows = self._db.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE canonical_sha256 = ? AND is_dir = 0 "
            "AND state IN ('live', 'dataless') ORDER BY source_id, stable_id",
            (canonical_sha256,),
        ).fetchall()
        return [_item_from_row(r) for r in rows]

    def shared_canonical_counts(self, source_ids: Iterable[str]) -> list[tuple[str, str, int]]:
        """Per pair of ``source_ids``, ``(a, b, n)`` with ``a < b``: ``n`` live files of ``a`` whose canonical
        hash a live file of ``b`` also has, in one query (doctor's advisory, §16.45 R144); pairs with none
        are left out."""
        ids = sorted(set(source_ids))
        if len(ids) < 2:
            return []
        marks = ", ".join("?" * len(ids))
        # Each file of a meets each other source once per hash, never once per copy there: a join with the
        # copies themselves grows as copies x copies (1,000 identical files a source: seconds, per status).
        rows = self._db.execute(
            "SELECT a.source_id, b.source_id, COUNT(*) FROM items a JOIN "
            "(SELECT DISTINCT source_id, canonical_sha256 FROM items "
            f"WHERE source_id IN ({marks}) AND is_dir = 0 AND state IN ('live', 'dataless') "
            "AND canonical_sha256 IS NOT NULL) b "
            "ON b.canonical_sha256 = a.canonical_sha256 AND b.source_id > a.source_id "
            f"WHERE a.source_id IN ({marks}) AND a.is_dir = 0 AND a.state IN ('live', 'dataless') "
            "GROUP BY a.source_id, b.source_id ORDER BY a.source_id, b.source_id",
            (*ids, *ids),
        ).fetchall()
        return [(str(a), str(b), int(n)) for a, b, n in rows]

    # ---- outputs ----------------------------------------------------------------------------------------
    def outputs_for(self, source_id: str, stable_id: str) -> list[OutputRow]:
        """Output rows of one item ordered by unit_id."""
        rows = self._db.execute(
            f"SELECT {_OUTPUT_COLUMNS} FROM outputs WHERE source_id = ? AND stable_id = ? ORDER BY unit_id",
            (source_id, stable_id),
        ).fetchall()
        return [_output_from_row(r) for r in rows]

    def output_by_path(self, output_path: str) -> OutputRow | None:
        """Return the output row owning ``output_path`` (case-insensitive + NFC match) or None."""
        exact = self._db.execute(
            f"SELECT {_OUTPUT_COLUMNS} FROM outputs WHERE output_path = ?", (output_path,)
        ).fetchone()
        if exact is not None:
            return _output_from_row(exact)
        for path in sorted(self._fold_index().get(_fold(output_path) or "", ())):
            r = self._db.execute(
                f"SELECT {_OUTPUT_COLUMNS} FROM outputs WHERE output_path = ?", (path,)
            ).fetchone()
            if r is not None:
                return _output_from_row(r)
        return None

    def _fold_index(self) -> dict[str, set[str]]:
        if self._fold_paths is None:
            index: dict[str, set[str]] = {}
            for (path,) in self._db.execute("SELECT output_path FROM outputs").fetchall():
                index.setdefault(_fold(str(path)) or "", set()).add(str(path))
            self._fold_paths = index
        return self._fold_paths

    def replace_outputs(self, source_id: str, stable_id: str, rows: Sequence[OutputRow]) -> list[OutputRow]:
        """Replace an item's output rows; return the previous rows whose unit_id is no longer present."""
        units: set[str] = set()
        for row in rows:
            if row.source_id != source_id or row.stable_id != stable_id:
                raise ValueError(f"output {row.output_path} belongs to {row.source_id}/{row.stable_id}")
            if row.unit_id in units:
                raise ValueError(f"duplicate unit_id {row.unit_id!r} for {source_id}/{stable_id}")
            units.add(row.unit_id)
        with self._atomic():
            previous = self.outputs_for(source_id, stable_id)
            self._db.execute(
                "DELETE FROM outputs WHERE source_id = ? AND stable_id = ?", (source_id, stable_id)
            )
            for row in sorted(rows, key=lambda o: o.unit_id):
                self._db.execute(
                    f"INSERT INTO outputs ({_OUTPUT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row.output_path,
                        row.source_id,
                        row.stable_id,
                        row.unit_id,
                        row.action_key,
                        row.rendered_sha256,
                        row.page_sha256,
                        row.converter_id,
                        row.converter_version,
                        row.options_hash,
                        OutputStatus(row.status).value,
                        row.built_run,
                    ),
                )
        if self._fold_paths is not None:
            for p in previous:
                paths = self._fold_paths.get(_fold(p.output_path) or "")
                if paths is not None:
                    paths.discard(p.output_path)
            for row in rows:
                self._fold_paths.setdefault(_fold(row.output_path) or "", set()).add(row.output_path)
        return [p for p in previous if p.unit_id not in units]

    def live_action_keys(self) -> set[str]:
        """Every action_key referenced by a non-tombstone output (converter-cache GC roots)."""
        rows = self._db.execute(
            "SELECT DISTINCT action_key FROM outputs WHERE action_key IS NOT NULL AND status != 'tombstone'"
        ).fetchall()
        return {str(r[0]) for r in rows}

    def iter_outputs(self, *, source_id: str | None = None) -> Iterator[OutputRow]:
        """Yield output rows ordered by output_path."""
        if source_id is None:
            rows = self._db.execute(f"SELECT {_OUTPUT_COLUMNS} FROM outputs ORDER BY output_path").fetchall()
        else:
            rows = self._db.execute(
                f"SELECT {_OUTPUT_COLUMNS} FROM outputs WHERE source_id = ? ORDER BY output_path",
                (source_id,),
            ).fetchall()
        for r in rows:
            yield _output_from_row(r)

    # ---- converter cache index --------------------------------------------------------------------------
    def record_cache(
        self,
        action_key: str,
        *,
        converter_id: str,
        converter_version: str,
        options_hash: str,
        canonical_sha256: str,
        status: str,
        unit_count: int,
        size: int,
        run_id: int,
        served: bool = False,
        stored: bool = False,
    ) -> bool:
        """Insert or touch (last_used_run) a cache index row, for every keyed OK or UNREADABLE conversion:
        the conversion history ``cache_last_used`` reads (B13 round 40 C1821). Return whether the call is a
        converter-cache serve by a later run than the one that made the row: ``served`` (the caller's word: a
        serve of an entry no earlier conversion in this run stored, B13 round 49 C3649) and the row made by an
        earlier run, or none there (an entry an earlier build stored). ``stored``: the call's conversion is
        the one the cache now holds, so its status, unit count and bytes replace the row's, which an uncached
        answer under the same key (an Office container rejection, a zero-byte file) may have made; an
        uncached answer never replaces them (B13 round 48 C3450, lead call 12)."""
        made = None
        if served:
            row = self._db.execute(
                "SELECT created_run FROM cache WHERE action_key = ?", (action_key,)
            ).fetchone()
            made = None if row is None else int(row[0])
        stored_set = (
            ", status = excluded.status, unit_count = excluded.unit_count, bytes = excluded.bytes"
            if stored
            else ""
        )
        self._db.execute(
            "INSERT INTO cache (action_key, converter_id, converter_version, options_hash, canonical_sha256, "
            "status, unit_count, bytes, created_run, last_used_run) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(action_key) DO UPDATE SET "
            "last_used_run = MAX(last_used_run, excluded.last_used_run)" + stored_set,
            (
                action_key,
                converter_id,
                converter_version,
                options_hash,
                canonical_sha256,
                status,
                unit_count,
                size,
                run_id,
                run_id,
            ),
        )
        return served and (made is None or made < run_id)

    def cache_last_used(self, action_key: str) -> int | None:
        """The run that last used the cache index row of ``action_key`` (``record_cache``); None when it has
        no row.  The cycle asks before it records a conversion, for a file whose own pages carry the key:
        a row last used by the run just before is then a file converted in two runs running from the same
        bytes (CONTRACTS.md 16.28).  The row is of the bytes and the converter, not of the file."""
        row = self._db.execute(
            "SELECT last_used_run FROM cache WHERE action_key = ?", (action_key,)
        ).fetchone()
        return None if row is None else int(row[0])

    # ---- tombstones -------------------------------------------------------------------------------------
    def add_tombstone(self, row: TombstoneRow) -> None:
        """Insert or replace a tombstone row."""
        _check_date(row.deleted_at, "deleted_at")
        _check_date(row.reap_after, "reap_after")
        self._db.execute(
            f"INSERT OR REPLACE INTO tombstones ({_TOMBSTONE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.output_path,
                row.source_id,
                row.stable_id,
                row.unit_id,
                row.deleted_at,
                row.deleted_run,
                row.last_rendered_sha256,
                row.last_commit,
                row.reap_after,
                row.reason,
            ),
        )

    def get_tombstone(self, output_path: str) -> TombstoneRow | None:
        """Return the tombstone at ``output_path`` or None."""
        r = self._db.execute(
            f"SELECT {_TOMBSTONE_COLUMNS} FROM tombstones WHERE output_path = ?", (output_path,)
        ).fetchone()
        return None if r is None else _tombstone_from_row(r)

    def remove_tombstone(self, output_path: str) -> None:
        """Delete a tombstone row (restore on reappearance, or after reaping)."""
        self._db.execute("DELETE FROM tombstones WHERE output_path = ?", (output_path,))

    def tombstones_due(self, today: str) -> list[TombstoneRow]:
        """Tombstones whose reap_after <= today (UTC date), ordered by output_path."""
        _check_date(today, "today")
        rows = self._db.execute(
            f"SELECT {_TOMBSTONE_COLUMNS} FROM tombstones WHERE reap_after <= ? ORDER BY output_path",
            (today,),
        ).fetchall()
        return [_tombstone_from_row(r) for r in rows]

    def iter_tombstones(self) -> Iterator[TombstoneRow]:
        """Yield all tombstones ordered by output_path."""
        rows = self._db.execute(
            f"SELECT {_TOMBSTONE_COLUMNS} FROM tombstones ORDER BY output_path"
        ).fetchall()
        for r in rows:
            yield _tombstone_from_row(r)

    # ---- cursors ----------------------------------------------------------------------------------------
    def get_cursor(self, source_id: str) -> CursorRow | None:
        """Return the cursor row or None."""
        r = self._db.execute(
            "SELECT source_id, current, current_set_at, pending, pending_run_id, page_link FROM cursors "
            "WHERE source_id = ?",
            (source_id,),
        ).fetchone()
        if r is None:
            return None
        return CursorRow(
            source_id=r["source_id"],
            current=r["current"],
            current_set_at=r["current_set_at"],
            pending=r["pending"],
            pending_run_id=r["pending_run_id"],
            page_link=r["page_link"],
        )

    def stage_cursor(self, source_id: str, pending: str | None, run_id: int) -> None:
        """Store a pending cursor (same transaction as the item snapshot).  ``current`` is untouched.

        ``pending`` None (an arm without cursors, e.g. the local walk) clears any pending value instead, so
        promotion can never overwrite ``current`` with nothing.
        """
        pending_run = None if pending is None else run_id
        self._db.execute(
            "INSERT INTO cursors (source_id, pending, pending_run_id) VALUES (?, ?, ?) "
            "ON CONFLICT(source_id) DO UPDATE SET pending = excluded.pending, "
            "pending_run_id = excluded.pending_run_id",
            (source_id, pending, pending_run),
        )

    def promote_cursors(self, run_id: int, now_iso: str) -> list[str]:
        """After the git commit: pending -> current for every cursor staged by ``run_id``; return source
        ids."""
        _parse_iso(now_iso)
        with self._atomic():
            rows = self._db.execute(
                "SELECT source_id FROM cursors WHERE pending_run_id = ? AND pending IS NOT NULL "
                "ORDER BY source_id",
                (run_id,),
            ).fetchall()
            ids = [str(r[0]) for r in rows]
            self._db.execute(
                "UPDATE cursors SET current = pending, current_set_at = ?, pending = NULL, "
                "pending_run_id = NULL WHERE pending_run_id = ? AND pending IS NOT NULL",
                (now_iso, run_id),
            )
        return ids

    def discard_pending(self, run_id: int) -> None:
        """Forget pending cursors of a failed run (the next cycle re-reads from ``current``)."""
        self._db.execute(
            "UPDATE cursors SET pending = NULL, pending_run_id = NULL WHERE pending_run_id = ?", (run_id,)
        )

    def drop_cursor(self, source_id: str) -> None:
        """Delete current+pending+page_link (400 bad cursor, scope change, retirement)."""
        self._db.execute("DELETE FROM cursors WHERE source_id = ?", (source_id,))

    def set_page_link(self, source_id: str, link: str | None) -> None:
        """Persist the in-progress enumeration's nextLink so a crash resumes instead of restarting."""
        self._db.execute(
            "INSERT INTO cursors (source_id, page_link) VALUES (?, ?) "
            "ON CONFLICT(source_id) DO UPDATE SET page_link = excluded.page_link",
            (source_id, link),
        )

    # ---- depends ----------------------------------------------------------------------------------------
    def replace_depends(self, rows: Sequence[DependsRow]) -> None:
        """Replace the whole depends table (it is regenerated from topics/ frontmatter every cycle).

        A duplicate (page, source) keeps the first row in (page, source, pinned_sha, role) order (logged).
        """
        unique: dict[tuple[str, str], DependsRow] = {}
        for row in sorted(rows, key=lambda d: (d.page, d.source, d.pinned_sha, d.role)):
            key = (row.page, row.source)
            if key in unique:
                _log.warning("depends: duplicate row for page %s source %s; keeping the first", *key)
                continue
            unique[key] = row
        with self._atomic():
            self._db.execute("DELETE FROM depends")
            self._db.executemany(
                "INSERT INTO depends (page, source, pinned_sha, role) VALUES (?, ?, ?, ?)",
                [(d.page, d.source, d.pinned_sha, d.role) for d in unique.values()],
            )

    def pages_citing(self, source_path: str) -> list[str]:
        """Curated pages (docs-repo-relative) that cite ``source_path``, sorted."""
        rows = self._db.execute(
            "SELECT DISTINCT page FROM depends WHERE source = ? ORDER BY page", (source_path,)
        ).fetchall()
        return [str(r[0]) for r in rows]

    # ---- export / recovery ------------------------------------------------------------------------------
    def export_shard(self, source_id: str) -> list[str]:
        """Return the deterministic NDJSON lines of ``_manifest/<source_id>.jsonl`` (see CONTRACTS.md).

        One JSON line (no trailing newline) per non-directory item in state live/dataless/quarantined/
        refused/tombstone, sorted by stable_id; the publisher joins them with LF plus a trailing LF.
        """
        states = [s.value for s in _EXPORT_STATES]
        # Each line is a fixed template of JSON-quoted fields: byte-for-byte ``json.dumps(obj, sort_keys=True,
        # ensure_ascii=False, separators=(",", ":"))`` (keys already in sorted order) without a dict per row.
        # SQLite's json_quote does the quoting (it escapes exactly as the stdlib encoder does, NULL -> null);
        # tests/test_manifest.py checks the equality against json.dumps, control characters included.
        # 'dataless' is this Mac's File Provider cache state (the OS evicts files under storage pressure), not
        # a fact about the source: exported as 'live' so an eviction commits nothing.
        cur = self._db.cursor()
        cur.row_factory = None
        # The exported stable_id is the durable key (the item's first id, kept across safe-save rekeys), so
        # a same-content safe-save or a volume-UUID change exports the same line (contract 5.1: no volatile
        # field); the page frontmatter names the same key.
        items = cur.execute(
            "SELECT i.stable_id, '],\"rel_path\":' || json_quote(i.rel_path) || ',\"source_id\":' "
            "|| json_quote(i.source_id) || ',\"stable_id\":' "
            "|| json_quote(COALESCE(a.alias_id, i.stable_id)) "
            "|| ',\"state\":' "
            "|| json_quote(CASE i.state WHEN 'dataless' THEN 'live' ELSE i.state END) "
            "|| ',\"state_reason\":' || json_quote(i.state_reason) || '}' "
            "FROM items i LEFT JOIN item_aliases a "
            "ON a.source_id = i.source_id AND a.stable_id = i.stable_id "
            "AND a.origin = 1 WHERE i.source_id = ? AND i.is_dir = 0 "
            f"AND i.state IN ({', '.join('?' for _ in states)}) "
            "ORDER BY COALESCE(a.alias_id, i.stable_id), i.stable_id",
            (source_id, *states),
        ).fetchall()
        outs: dict[str, list[str]] = {}
        for sid, obj in cur.execute(
            "SELECT stable_id, '{\"path\":' || json_quote(output_path) || ',\"rendered_sha256\":' "
            "|| json_quote(rendered_sha256) || ',\"unit_id\":' || json_quote(unit_id) || '}' "
            "FROM outputs WHERE source_id = ? ORDER BY stable_id, unit_id",
            (source_id,),
        ).fetchall():
            outs.setdefault(sid, []).append(obj)
        head = '{"outputs":['
        lines = [head + ",".join(outs.get(sid, ())) + tail for sid, tail in items]
        redacted = self.redacted_ids(source_id)
        if redacted:
            for n, (sid, _tail) in enumerate(items):
                if sid in redacted:
                    obj = json.loads(lines[n])
                    obj["rel_path"] = redacted_path(str(obj["rel_path"]))
                    lines[n] = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return lines

    def tree_sha(self) -> str | None:
        """Return meta.tree_sha: the git tree the manifest last published."""
        return self.get_meta("tree_sha")

    def set_tree_sha(self, tree_sha: str) -> None:
        """Record the git tree sha of the commit that published the current manifest state."""
        self.set_meta("tree_sha", tree_sha)
