"""Retention, purge, legal hold, history compaction, remote policy and offboarding (owner: governance).

C15 section 7 and requirements 36-42.  The docs repo is a plaintext copy of tenant data OUTSIDE Purview
retention, hold, eDiscovery and DLP, so this module owns every way that copy is bounded or destroyed:

* :func:`purge` removes the selected items' pages, sidecars, manifest rows, converter-cache entries, the
  piece store folder of a purged recording, tombstone data and log lines that name them, then rewrites
  docs-repo history with git plumbing only (``cat-file``, ``hash-object``, ``update-ref``), expires every
  reflog, runs ``gc --prune=now`` and verifies with ``cat-file --batch-check`` that no targeted blob
  survives.  Index-like generated files (``_manifest/*.jsonl``, ``CHANGELOG``, ``INDEX.md``,
  ``DEPENDS.tsv``, ``_sync/*``) are rewritten in every
  commit with the lines that name a purged item removed (a docs path that another item's live page holds in
  HEAD is not one of those names).  Surviving tombstones of OTHER items have their
  ``git show <sha>`` hints remapped to the rewritten commits so their recovery still works.
* :func:`compact_history` squashes history older than ``[governance] history_days`` into one root snapshot,
  then expires reflogs and prunes, with the same verification.
* Legal hold: ``[governance] hold = true`` (with ``hold_reason``) or a scoped hold set by the records/legal
  owner with :func:`set_hold` suspends purge and compaction and says why (:func:`hold_state_lines` for
  STATE.md).
* Remote policy: no remote by default; ``allow_remote = true`` needs ``remote_url_prefixes`` naming a
  tenant-owned host.  :func:`push_rewritten` never pushes otherwise.
* :func:`offboard` lists (dry run, the default) or removes every local copy: LaunchAgents, Keychain items,
  converter cache, logs, state dir, and with ``purge_data`` the docs repo and sources.toml.  Destructive only
  with ``confirm`` equal to the docs repo path.

Every destructive action appends one JSON line per item to ``<state_dir>/governance/audit.jsonl`` with the
source id, sha256 hashes of the stable id and paths, the time and the reason, never content.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import enum
import errno
import fcntl
import hashlib
import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import tomllib
import unicodedata
import urllib.parse
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC as _UTC
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO as _IO
from typing import Any, cast

from agentsync import fsutil, gitops
from agentsync.config import SOURCE_ID_RE as _SOURCE_ID_RE
from agentsync.config import Config, read_config_bytes
from agentsync.convert.pieces import PieceStore
from agentsync.errors import AgentSyncError, ConfigError, ManifestSchemaError
from agentsync.manifest import (
    MANIFEST_SCHEMA_VERSION,
    Manifest,
    ManifestBusyError,
    check_not_newer,
    manifest_lost,
    migration_backups,
    open_read_only,
    read_only_snapshot,
    reads_only,
)
from agentsync.model import SourceKind
from agentsync.ops import deadline, launchd
from agentsync.ops.lock import HOLD_RECORD_KEY as _HOLD_RECORD_KEY
from agentsync.ops.lock import HOLD_RECORD_NAME as _HOLD_RECORD_NAME
from agentsync.ops.lock import SingleWriterLock, read_regular_text
from agentsync.paths import StatePaths, expand, glob_match, is_cloud_path, is_under
from agentsync.policy import POLICY_FILE_NAME
from agentsync.skill import AGENTSYNC_BIN
from agentsync.text import plural
from agentsync.tm_exclude import TM_EXCLUDE_XATTR
from agentsync.tm_exclude import set_exclusion as _set_tm_exclusion
from agentsync.tm_exclude import xattr_state as _xattr_state

log = logging.getLogger(__name__)

KEYCHAIN_SERVICE = "agentsync"
"""Keychain generic-password service every agentsync token cache item uses (= graph.auth.KEYCHAIN_SERVICE)."""

HOLD_ALL = "all"
"""Hold scope that covers every source (and therefore suspends compaction as well as every purge)."""

DEFAULT_HISTORY_DAYS = 30

_GOVERNANCE_KEYS = frozenset(
    {
        "history_days",
        "compaction_slack_days",
        "allow_remote",
        "remote_url_prefixes",
        "hold",
        "hold_reason",
        "hold_owner",
        "purge_on_upstream_delete",
        "archive",
    }
)
_SCRUBBED_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_COMMON_DIR",
)
_GIT_TIMEOUT_S = 3600.0
_SCRUB_MAX_BYTES = 64 * 1024 * 1024
_TREE_MODE = b"40000"
_GITLINK_MODE = b"160000"
_SIDECAR_SUFFIX = ".files"
_PAGE_TOPS = frozenset({"mirror", "archive"})  # docs-repo dirs whose pages carry an item's identity
_PURGED_MARK = "[purged]"
_PATH_CHARS = r"A-Za-z0-9._/\-"
_SIG_MARKERS = (b"-----BEGIN PGP SIGNATURE-----", b"-----BEGIN SSH SIGNATURE-----")
_DROP_HEADERS = frozenset({b"gpgsig", b"gpgsig-sha256", b"mergetag"})
_FM_KEYS = frozenset(
    {
        "source_id",
        "stable_id",
        "source_path",
        "status",
        "canonical_sha256",
        "rendered_sha256",
        "last_rendered_sha256",
    }
)
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_LOCK_LABEL = "governance"
_SECURITY = "/usr/bin/security"
_TMUTIL = "/usr/bin/tmutil"
_TCCUTIL = "/usr/bin/tccutil"

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
"""Runs one argv and returns the completed process; never raises on a non-zero rc."""


class GovernanceError(AgentSyncError):
    """A purge, compaction, hold or offboarding step was refused or failed; the message says why."""


class GovernanceUnreadError(GovernanceError):
    """A governance file, or governance/ itself, that cannot be read as what it is, the person's: ``path``,
    ``role`` (the file named by what it is), ``detail`` and ``fix``, the words status's FAIL and every
    command's ``error: state:`` line print alike, never "check crashed" or a class name; fail closed, never
    the empty default, which would drop legal holds (B13 round 28 ruling 19)."""

    def __init__(self, path: Path, role: str, detail: str, fix: str) -> None:
        self.path, self.role, self.detail, self.fix = path, role, detail, fix
        super().__init__(f"{detail} (fix: {fix})")


class GovernanceNotAFileError(GovernanceUnreadError):
    """A governance file that is not a regular file (a folder, a fifo, a socket, a link to one or a loop),
    or governance/ that is not a folder (``role`` :data:`GOVERNANCE_DIR_ROLE`): the person's move aside,
    keeping a copy, in the words status prints (built by :func:`_not_a_file_words`;
    ``doctor.state_not_a_file`` is the finder), never "a fault in
    agentsync to report"; fail closed, never the empty default, which would drop legal holds (B13 round 26
    E43; ruling 13)."""

    def __init__(self, path: Path, kind: str, role: str) -> None:
        self.kind = kind
        super().__init__(path, role, *_not_a_file_words(path, kind, role))


class GovernanceDamagedError(GovernanceUnreadError):
    """A governance file that is a regular file but not one agentsync can read: damaged JSON, an empty or
    cut-short file, or valid JSON of the wrong shape (``[]`` or ``{"holds": "all"}`` at holds.json). The
    person's, in :func:`_damaged_words`, never "fix or remove it by hand": a hold list removed by hand read
    as no holds, and ``purge --queue`` erased a page under a hold on all (B13 round 28 I90)."""

    def __init__(self, path: Path, role: str, what: str) -> None:
        super().__init__(path, role, *_damaged_words(path, role, what))


class GovernanceLostError(GovernanceUnreadError):
    """Purges the audit trail records that the suppression list or the purge queue no longer holds (a file
    moved aside, put back from an older copy or rewritten): the person's, in the words status prints; the
    sync refuses until the list is put back or each purge is run again (B13 round 29 C172: a list moved aside
    as its fix said read as no suppressions, and erased content was published again). ``record_only``: its
    FAIL credits purge-record.json alone, as the listing note beside it must (B13 round 33 C747; ruling
    81). ``kept_hold``: a lost queue's hand purge is refused by a hold still in force from the hold list or
    sources.toml (origin ``state`` or ``config``), not only by a hold the hold list lost, so install.sh's
    step 1 gives that hold's own release words, as status judges it (B13 round 35 C967, ruling 104; an older
    build lacks it and the reader keeps today's words)."""

    def __init__(
        self,
        path: Path,
        role: str,
        detail: str,
        fix: str,
        *,
        record_only: bool = False,
        kept_hold: bool = False,
    ) -> None:
        self.record_only = record_only
        self.kept_hold = kept_hold
        super().__init__(path, role, detail, fix)


class HoldActiveError(GovernanceError):
    """A legal/records hold covers the scope: purge and compaction are suspended until it is released."""


class PurgeReason(enum.StrEnum):
    """Why content is purged (C15 7: the four triggers plus an operator request)."""

    UPSTREAM_DELETED = "upstream-deleted"
    LABEL_ESCALATION = "label-escalation"
    DLP_REMEDIATION = "dlp-remediation"
    ERASURE_REQUEST = "erasure-request"
    OPERATOR = "operator"


# ---------------------------------------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GovernanceConfig:
    """The ``[governance]`` table of sources.toml (retention, remote policy, config-level legal hold)."""

    history_days: int = DEFAULT_HISTORY_DAYS
    compaction_slack_days: int = 7
    allow_remote: bool = False
    remote_url_prefixes: tuple[str, ...] = ()
    hold: bool = False
    hold_reason: str | None = None
    hold_owner: str | None = None
    purge_on_upstream_delete: bool = True
    archive: bool = False


ARCHIVE_KEEPS_HISTORY = "archive on: history is kept"
"""Why compaction is skipped (STATE.md retention line) or refused (``compact-history``) under ``archive``."""


def _bool(t: Mapping[str, Any], key: str, where: str, default: bool) -> bool:
    v = t.get(key, default)
    if not isinstance(v, bool):
        raise ConfigError(f"{where}.{key}: expected true/false, got {v!r}")
    return v


def _int(t: Mapping[str, Any], key: str, where: str, default: int, minimum: int) -> int:
    v = t.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int) or v < minimum:
        raise ConfigError(f"{where}.{key}: expected an integer >= {minimum}, got {v!r}")
    return v


def _opt_str(t: Mapping[str, Any], key: str, where: str) -> str | None:
    v = t.get(key)
    if v is None:
        return None
    if not isinstance(v, str) or not v.strip():
        raise ConfigError(f"{where}.{key}: expected a non-empty string, got {v!r}")
    return v.strip()


def parse_governance(doc: Mapping[str, Any], *, where: str = "sources.toml") -> GovernanceConfig:
    """Validate the ``[governance]`` table of parsed sources.toml (absent = defaults); raises ConfigError."""
    raw = doc.get("governance", {})
    w = f"{where}: [governance]"
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{w}: must be a table")
    unknown = sorted(set(raw) - _GOVERNANCE_KEYS)
    if unknown:
        raise ConfigError(
            f"{w}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(_GOVERNANCE_KEYS))}"
        )
    prefixes_raw = raw.get("remote_url_prefixes", [])
    if not isinstance(prefixes_raw, list) or not all(isinstance(p, str) and p.strip() for p in prefixes_raw):
        raise ConfigError(f"{w}.remote_url_prefixes: expected a list of non-empty strings")
    for prefix in prefixes_raw:
        # through _redact_url, never the raw prefix: a userinfo with no host printed its password (B13 round
        # 37 C1261; ruling 124); still quoted, the form the setup report's Redactor (_REMOTE_VALUE_RE) and
        # install.sh's match before "is not a remote URL", so a prefix with no "://" or "@" is never in clear
        not_remote = (
            f"{w}.remote_url_prefixes: {_redact_url(prefix)!r} is not a remote URL (scheme://host/path, "
            "user@host:path or an absolute path)"
        )
        try:
            parsed = _parse_remote(prefix)
        except ValueError:
            # a port that is not a number, a broken IPv6 host or a host NFKC changes: a ConfigError, so
            # every reader agrees the table does not load and governance.config's FAIL prints, never "check
            # crashed"; urllib's own words are left out: its NFKC error quotes the netloc, password and all
            raise ConfigError(not_remote) from None
        if parsed is None or (parsed.scheme != "file" and not parsed.host):
            raise ConfigError(not_remote)
        if parsed.userinfo and ":" in parsed.userinfo:
            raise ConfigError(f"{w}.remote_url_prefixes: {_redact_url(prefix)} carries a password")
    cfg = GovernanceConfig(
        history_days=_int(raw, "history_days", w, DEFAULT_HISTORY_DAYS, 1),
        compaction_slack_days=_int(raw, "compaction_slack_days", w, 7, 0),
        allow_remote=_bool(raw, "allow_remote", w, False),
        remote_url_prefixes=tuple(p.strip() for p in prefixes_raw),
        hold=_bool(raw, "hold", w, False),
        hold_reason=_opt_str(raw, "hold_reason", w),
        hold_owner=_opt_str(raw, "hold_owner", w),
        purge_on_upstream_delete=_bool(raw, "purge_on_upstream_delete", w, True),
        archive=_bool(raw, "archive", w, False),
    )
    if cfg.archive and raw.get("purge_on_upstream_delete") is True:
        raise ConfigError(
            f"{w}: archive = true keeps what a source deletes, purge_on_upstream_delete = true erases it; "
            "set one of them (archive alone queues no purge on an upstream delete)"
        )
    if cfg.archive:
        cfg = dataclasses.replace(cfg, purge_on_upstream_delete=False)
    if cfg.hold and not cfg.hold_reason:
        raise ConfigError(
            f"{w}: hold = true needs hold_reason (who asked, and why), so a refusal can say why"
        )
    if cfg.allow_remote and not cfg.remote_url_prefixes:
        raise ConfigError(
            f"{w}: allow_remote = true needs remote_url_prefixes naming the tenant-owned remote "
            '(e.g. ["https://dev.azure.com/contoso/"]); every clone is a copy no purge can reach'
        )
    return cfg


def load_governance(config_path: Path) -> GovernanceConfig:
    """Read ``[governance]`` from sources.toml at ``config_path``; a missing file gives the defaults."""
    path = expand(config_path)
    try:
        data = read_config_bytes(path)  # never blocks on a FIFO (B13 round 47 C3307 with C3251)
    except FileNotFoundError:
        return GovernanceConfig()
    except (
        OSError
    ) as exc:  # a FIFO, a loop, a link through a file, an unsearchable folder (B13 round 48 C3469)
        raise ConfigError(f"{path}: cannot read: {exc.strerror}") from None
    try:
        doc = tomllib.loads(data.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: not valid TOML: {exc}") from None
    return parse_governance(doc, where=str(path))


# ---------------------------------------------------------------------------------------------------------
# small file helpers (state dir: governance/)
# ---------------------------------------------------------------------------------------------------------


def governance_dir(state_dir: Path) -> Path:
    """Return ``<state_dir>/governance`` (holds, audit trail, purge queue, suppression list)."""
    return expand(state_dir) / "governance"


def _now(now: datetime | None) -> datetime:
    return (now or datetime.now(_UTC)).astimezone(_UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(_UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_fine(dt: datetime) -> str:
    """A purge's time to the microsecond: the queue's purges run in one second, and ``purge --accept-lost
    <at>`` names one by it (B13 round 30 C344's review). Lines an older build wrote keep their seconds."""
    return dt.astimezone(_UTC).replace(tzinfo=None).isoformat(timespec="microseconds") + "Z"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


GOVERNANCE_DIR_ROLE = "agentsync's governance folder"
"""The role of governance/ itself in :class:`GovernanceNotAFileError` (B13 round 28 I88, I89)."""


def governance_dir_error(state_dir: Path) -> GovernanceNotAFileError | None:
    """governance/ that is not a folder agentsync can use, as the error its readers and writers raise: a
    link to nothing, a symlink loop, a link through a file, or a file, a fifo or a socket at it or behind a
    link (``doctor.governance_dir_kind``); None for nothing there (a fresh install), a folder, a link to one,
    or a folder this account cannot search (its own permission lines). Judged before any file under it is
    read: a governance/ link to a gone volume read as no holds, and ``purge docs=`` erased a page under a hold
    on all, then raised FileExistsError with no audit line (B13 round 28 I88); a loop, a file or a fifo there
    read as "check crashed" and named a different file under it in each command (I89)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    gov = governance_dir(state_dir)
    kind = doctor.governance_dir_kind(gov)
    return None if kind is None else GovernanceNotAFileError(gov, kind, GOVERNANCE_DIR_ROLE)


def _refuse_bad_dir(folder: Path) -> None:
    """Raise :func:`governance_dir_error` of the governance/ folder ``folder`` when it is not one."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    kind = doctor.governance_dir_kind(folder)
    if kind is not None:
        raise GovernanceNotAFileError(folder, kind, GOVERNANCE_DIR_ROLE)


def _mkdir_governance(folder: Path) -> None:
    """Create governance/ (0700) when it is not there; one that is not a folder raises its not-a-file error
    first, and a mkdir over a link to nothing (FileExistsError) or under a file (NotADirectoryError) the same
    error, never a traceback (B13 round 28 I88)."""
    _refuse_bad_dir(folder)
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    except (FileExistsError, NotADirectoryError):
        _refuse_bad_dir(folder)
        raise


def _write_target(path: Path, role: str) -> Path:
    """Where a write of ``path`` lands: the file a working link points to, so the link and its target stay in
    step (B13 round 28 I94: a release renamed a local file over a linked holds.json, and the target kept the
    hold on all), else ``path``. A link to nothing or a loop is its not-a-file error (every writer reads
    first, so only a race reaches this)."""
    if not path.is_symlink():
        return path
    try:
        return Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

        raise GovernanceNotAFileError(
            path, doctor.governance_file_kind(path) or "a symlink to nothing", role
        ) from None


def _atomic_write_json(path: Path, obj: object, role: str = "a governance file") -> None:
    """Write ``obj`` to ``path`` by a temporary file renamed over it, fsynced, mode 0600: through a working
    link into its target's folder (:func:`_write_target`), never over the link; a target folder this account
    cannot write is a GovernanceError naming the target, never a traceback (B13 round 28 I94)."""
    _mkdir_governance(path.parent)
    dest = _write_target(path, role)
    data = (json.dumps(obj, sort_keys=True, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    try:
        fd, name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    except PermissionError as exc:
        if dest == path:  # the state folder's own: its handlers name the chmod
            raise
        raise GovernanceError(f"{dest} cannot be written: {exc.strerror or exc}") from exc
    tmp = Path(name)
    try:
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        tmp.replace(dest)
    except PermissionError as exc:
        tmp.unlink(missing_ok=True)
        if dest == path:
            raise
        raise GovernanceError(f"{dest} cannot be replaced: {exc.strerror or exc}") from exc
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    with contextlib.suppress(OSError):
        dir_fd = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _read_json(path: Path, default: Any, role: str = "a governance file", *, again: bool = True) -> Any:
    """The JSON at ``path``, ``default`` only when nothing is there (a fresh install). Anything at the path
    that is not a regular file is GovernanceNotAFileError, the person's, judged by the path's own lstat
    (``doctor.governance_file_kind``): a symlink to nothing, never the empty default, which read a hold list
    behind a dangling link as no holds (B13 round 27 P131); a loop or a link through a file at the file
    itself, never "unreadable", the words of a fault to report (P132, P133); a folder this account cannot
    open, never its chmod alone, after which the move aside still stops (P135). governance/ itself that is
    not a folder is judged first, by its own lstat, never the empty default under a link to nothing nor
    "unreadable" under a loop (B13 round 28 I88, I89). Text that is not JSON (damaged, empty, cut short) is
    GovernanceDamagedError, never "fix or remove it by hand" (I90). A regular file that appears between the
    failed open and the look at what is there is read once more, never called a link to nothing (I107)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    try:  # never a plain read: a fifo at holds.json hung status and every hold (B13 round 25 D46)
        text = read_regular_text(path)
        if text is None:
            _refuse_bad_dir(path.parent)
            if os.path.lexists(path):
                kind = doctor.governance_file_kind(path)
                if kind is not None:
                    raise GovernanceNotAFileError(path, kind, role)
                if again:  # something readable appeared: a hold written meanwhile (I107)
                    return _read_json(path, default, role, again=False)
                raise GovernanceError(f"{path} kept changing while it was read; run the command again")
            return default
        if not text.strip():
            raise GovernanceDamagedError(path, role, "the file is empty")
        return json.loads(text)
    except ValueError as exc:
        if not isinstance(exc, json.JSONDecodeError | UnicodeDecodeError):  # not a file: moved aside (E43)
            raise GovernanceNotAFileError(
                path, doctor.governance_file_kind(path) or "not a regular file", role
            ) from None
        raise GovernanceDamagedError(path, role, f"it is not JSON ({exc})") from None
    except (
        PermissionError
    ) as exc:  # its owner or mode, not its contents (B13 round 20 X73): kept as the cause
        kind = doctor.state_file_kind(path)
        if kind is not None:  # a 0000 folder: the person's move aside, its chmod first (P135)
            raise GovernanceNotAFileError(path, kind, role) from None
        raise GovernanceError(f"{path} cannot be opened: {exc.strerror or exc}") from exc
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            _refuse_bad_dir(path.parent)  # the folder above, by its own lstat (I89)
        kind = doctor.state_file_kind(path) if exc.errno in (errno.ELOOP, errno.ENOTDIR) else None
        if kind is not None:  # at the file itself; above it, the folder's own (P133)
            raise GovernanceNotAFileError(path, kind, role) from None
        raise GovernanceError(f"{path} cannot be read: {exc.strerror or exc}") from exc


def _damaged_words(path: Path, role: str, what: str) -> tuple[str, str]:
    """The detail and the person's fix of a governance file that is a regular file agentsync cannot read
    (``what``: why). Never "remove it" and never a bare move aside: a hold list moved aside or removed read as
    no holds and its page was erased (B13 round 28 I90), so the hold list's fix restores it, or keeps a copy
    and sets each hold again before any purge; the audit trail's record keeps them in force meanwhile."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    shown = doctor._shell_path(path)
    detail = f"{path} is not {role} agentsync can read: {what}"
    if role == "the hold list":
        fix = (
            f"the person (the records or legal owner) restores {shown} from a copy they trust; or moves it "
            f"aside, keeping a copy, and before any purge sets each hold it held again with "
            f"`{AGENTSYNC_BIN} hold <scope> --reason <why> --owner <name>` (until then the holds the audit "
            "trail records stay in force)"
        )
    elif role == HOLD_RECORD_ROLE:
        fix = _HOLDS_FIRST + f"then the person restores {shown} from a copy they trust, or moves it aside, "
        fix += "keeping a copy" + _record_rewritten(path.parent)
    elif role == PURGE_RECORD_ROLE:
        fix = f"the person restores {shown} from a copy they trust, or moves it aside, keeping a copy"
        fix += _purges_rewritten(path.parent)
    else:
        fix = f"the person restores {shown} from a copy they trust, or moves it aside, keeping a copy"
        fix += _what_the_move_leaves(role)
    return detail, fix


ACCEPT_PATH_KEPT = (
    "the one source path agentsync's audit trail keeps for each item still listed when it was purged"
)
"""The path guard accepting a lost suppression keeps: the trail's exact path of each purged item the manifest
listed when it was purged (C537's review); an item it no longer listed gets a ``purge`` line with no
``path_sha256`` (:func:`_audit_purge`), so the trail keeps it out by its id alone."""
ACCEPT_PATH_KEPT_RECORD = (
    "the one source path purge-record.json keeps for each item still listed when it was purged"
)
""":data:`ACCEPT_PATH_KEPT` for a record the audit trail no longer holds: the purge record keeps the same
lines (B13 round 32 C606; ruling 63; B13 round 33 C742, C755; ruling 79)."""
ACCEPT_PATH_KEPT_EITHER = (
    "the one source path agentsync's audit trail or purge-record.json keeps for each item still listed when "
    "it was purged"
)
""":data:`ACCEPT_PATH_KEPT` when some of the records named are in the audit trail and some only in the purge
record (ruling 79)."""
ACCEPT_STORE_TRAIL = "agentsync's audit trail"
ACCEPT_STORE_RECORD = "purge-record.json"
ACCEPT_STORE_EITHER = "agentsync's audit trail or purge-record.json"
"""The store that keeps a lost record's content fingerprints, by the records it names, in the fix's and the
act's words: :func:`accept_kept` picks (ruling 79)."""


def accept_kept(*, record: bool, trail: bool = False) -> tuple[str, str]:
    """What keeps a lost record's items out, by what holds their lines (ruling 79): the path clause and the
    store of its content fingerprints. ``record``: a record named is only in purge-record.json; ``trail``: a
    record named is in the audit trail; both when mixed; the audit trail when told nothing."""
    if record and trail:
        return ACCEPT_PATH_KEPT_EITHER, ACCEPT_STORE_EITHER
    return (
        (ACCEPT_PATH_KEPT_RECORD, ACCEPT_STORE_RECORD) if record else (ACCEPT_PATH_KEPT, ACCEPT_STORE_TRAIL)
    )


SUPPRESSED_PATH_GUARD = (
    "the list's path guard beyond that one path (an item's older name, its name in other letter case, or the "
    "name of an item no longer listed when it was purged)"
)
"""What a lost suppression list always takes with it, first in its FAIL's ``cannot rebuild`` (C641): its
match on paths other than the one each item's purge line keeps, as :data:`ACCEPT_PATH_LOST` words it."""
ACCEPT_PATH_LOST = (
    "a new file at another path the list held (an item's older name, or its name in other letter case, or "
    "the name of an item no longer listed when it was purged) is no longer kept out"
)
"""The path guard accepting a lost suppression gives up, said always: the list's older names and letter case
beyond the trail's one exact path, and the path of an item the trail keeps no path for (C537's review)."""


def accept_lost_words(
    *,
    glob: bool = False,
    unhashed: bool = False,
    folder: bool = False,
    record: bool | None = None,
    trail: bool = False,
) -> str:
    """The suppression list's way out with no copy, in both its FAILs, beside the copy (B13 round 30 C344,
    C401; ruling 33): the person's, after "with no copy, ". Its items stay out by their id and by the one
    source path the audit trail keeps for each item still listed when it was purged (each ``purge`` line's
    ``path_sha256``, the exact path, None for an item no longer listed), and a
    copy under another name of content the audit trail fingerprints (each ``purge-summary``'s
    ``canonical_sha256s``, :func:`audited_suppressions`) stays out (B13 round 31 C537, C577). The list's path
    guard (:meth:`Suppressions.matches`, by :func:`_path_key`) also holds an item's older names and keeps out
    its name in other letter case, which the trail does not, so accepting gives that up, said always, as a
    lost list cannot tell which purge it applies to (C537's review). ``unhashed``: a lost record's line holds
    no content fingerprints (an older build's), so accepting it gives up its guard against a copy under
    another name. ``glob``: a lost record is a purge by a source-path glob, which the audit trail keeps only
    by its fingerprint, so accepting it also gives up the glob's guard against a new file under it (C344's
    review). ``folder``: the audit trail lost what purge-record.json keeps (:func:`audit_trail_lost`), so the
    act takes ``--folder-lost``, which first writes ``audit-trail-lost`` (B13 round 32 C606; ruling 63).
    ``record`` and ``trail``, apart from which command it names: a record named is only in purge-record.json
    (True when ``folder`` and told nothing), or in the audit trail, each credited as :func:`accept_kept`
    says, so the words stay true after the first ``--folder-lost`` clears ``folder`` (B13 round 33 C742,
    C755; ruling 79)."""
    path_kept, store = accept_kept(record=folder if record is None else record, trail=trail)
    if folder:
        text = (
            f"accepts each loss with `{AGENTSYNC_BIN} purge --accept-lost <at> --folder-lost` (`--dry-run` "
            f"first), which first {FOLDER_LOST_SAID}, <at> being the time status names for it, while its "
            f"items stay out by their id and by {path_kept}, and a copy under another name of "
            f"content {store} fingerprints stays out, but {ACCEPT_PATH_LOST}"
        )
    else:
        text = (
            f"accepts each loss with `{AGENTSYNC_BIN} purge --accept-lost <at>` (`--dry-run` first), <at> "
            f"being the time status names for it, while its items stay out by their id and by "
            f"{path_kept}, and a copy under another name of content {store} "
            f"fingerprints stays out, but {ACCEPT_PATH_LOST}"
        )
    if unhashed:
        text += (
            ", and a purge whose summary line holds no content fingerprints (an older build's) loses its "
            "guard against a copy of its content under another name"
        )
    if glob:
        text += ", and a purge by a source-path glob loses its guard against a new file under that glob"
    return text


ACCEPT_LOST_WORDS = accept_lost_words(glob=True, unhashed=True)
""":func:`accept_lost_words` for the damaged list's move-aside tail, which knows no record, so names both the
copy guard an older build's purge loses and the glob guard a source-path glob purge loses (C537)."""


def _what_the_move_leaves(role: str) -> str:
    """What a move aside of the suppression list or the purge queue leaves to run again, after its fix's
    "keeping a copy": never a bare move aside, which republished erased content (B13 round 29 C172). The
    list's names every suppressing purge, as :func:`lost_suppressions` judges them, and the audited way out
    (B13 round 30 C344)."""
    if role == "the suppression list":
        return (
            f": the items it suppressed stay out by their id and by {ACCEPT_PATH_KEPT}, but the next "
            "sync refuses until each purge it recorded is put back: with no copy, the person "
            f"{ACCEPT_LOST_WORDS} (a purge run again by hand clears its record only when it finds the "
            "content again)"
        )
    if role == "the purge queue":
        return (
            ": each purge it held is run by hand, with its own selector and reason, before the next sync, "
            "which refuses until then"
        )
    return ""


def audit_path(state_dir: Path) -> Path:
    """Return the append-only audit trail ``<state_dir>/governance/audit.jsonl`` (no content, ever)."""
    return governance_dir(state_dir) / "audit.jsonl"


@contextlib.contextmanager
def _audit_appender(state_dir: Path) -> Iterator[Callable[[Mapping[str, object]], None]]:
    """Open the audit trail for append (mode 0600) and yield a writer of one JSON line (sorted keys, fsynced)
    on that open file.  A change that must leave an audit line opens it first, then writes its own file, then
    the line: an audit trail this account cannot open raises before anything changed (B13 round 23 A79: a
    hold was released, or set, and the purge queue written, with no audit line, and the command exited 1)."""
    path = audit_path(state_dir)
    _mkdir_governance(path.parent)  # a governance/ that is not a folder: its error, no traceback (I88)
    fd = _open_audit(path)

    def write(record: Mapping[str, object]) -> None:
        os.write(fd, (json.dumps(dict(record), sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
        os.fsync(fd)

    try:
        yield write
    finally:
        os.close(fd)


HOLD_LIST_PUT_BACK = (
    "then, if the hold list had listed any hold, puts the hold list back from a copy they trust"
)
"""The hold list's put-back after its move aside, conditional, in every reader's words (install.sh's in its
own voice, ``put``): never "then puts the hold list back" on a Mac that never kept one (B13 round 29 C151;
ruling 28), and no pronoun, which read as the folder just moved aside (B13 round 30 C316, C333; ruling
42)."""


def _not_a_file_words(path: Path, kind: str, role: str) -> tuple[str, str]:
    """The detail and the person's fix of something at a governance file that is not a file (``kind``, in
    ``doctor.state_file_kind``'s words; ``role`` names the file: ``the audit trail``, ``the hold list``,
    ``the purge queue``, ``the suppression list``): status's FAIL and a command's error line say the same,
    the file named by what it is, never "not the state file" (the manifest's words), and the move aside
    keeping a copy, as install.sh and state_dir.files say it (B13 round 25 D22, D41; round 26 E43)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    shown = doctor._shell_path(path)
    if role == GOVERNANCE_DIR_ROLE:
        # never a bare move aside: the hold list and the audit trail live in it, and a governance/ moved
        # aside read as no holds, so a page under a hold on all was erased (B13 round 28 I89)
        detail = f"{path} is {kind}, not a folder: {role} belongs there"
        # a hold record that reads and names a hold answers "was one ever kept": it was, so the folder is
        # asked back first, by no scope, and the move aside stays the way out (B13 round 30 C324; ruling 42)
        record = _hold_record_shown(path.parent)
        kept = (
            f" (a governance folder was kept: {record} names a hold); only if no copy is left, moves"
            if _record_names_a_hold(path.parent)
            else "; only where none was ever kept, moves"
        )
        return detail, (
            "the person puts the real governance folder (the one holding holds.json and audit.jsonl) back "
            f"at {shown}, from wherever it was moved or from a copy{kept} {shown} aside, keeping a copy "
            f"{_record_keeps(path.parent)}"
        )
    detail = f"{path} is {kind}, not a file: {role} belongs there"  # no bracket before "(fix:" (E18)
    # a folder shut to this account takes its chmod (or the person's chown) first: macOS refuses its move
    # (B13 round 27 P135, as the lock's and the heartbeat's fixes already said)
    first = doctor._opens_first(path, kind)
    fix = f"the person {first}moves {shown} aside, keeping a copy"
    if role == HOLD_RECORD_ROLE:  # each hold set again first: it may be the only record (B13 round 30 C382)
        fix = f"{_HOLDS_FIRST}then {fix}{_record_rewritten(path.parent)}"
    if role == PURGE_RECORD_ROLE:  # the next purge or pass writes it again, if the trail has one (C381)
        fix += _purges_rewritten(path.parent)
    if role == "the hold list":  # then the list itself back, so following it never leaves no holds (I87)
        # conditional, one string in every reader: true on a Mac that never kept one (B13 round 29 C151,
        # C142, C126; ruling 28)
        fix += f", {HOLD_LIST_PUT_BACK}"
    fix += _what_the_move_leaves(role)
    return detail, fix


_HOLDS_FIRST = (
    f"the person (the records or legal owner) first sets each hold it named again with `{AGENTSYNC_BIN} hold "
    "<scope> --reason <why> --owner <name>`; "
)
"""The hold record's fix opens with the holds set again, which `hold` does while the record cannot be read:
after governance/'s move aside it may be the only record of a hold, and its bare move aside erased a page
under a hold on all (B13 round 30 C382; ruling 34)."""


def _record_rewritten(state_dir: Path) -> str:
    """The hold record's fix tail: the next hold, release or sync writes it again, said only when the hold
    list or the audit trail names a hold for it to be written from (B13 round 30 C382)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    named = bool(audit_holds(state_dir)[0])
    # no hold list in a governance/ that is not a folder: its error's words read this record again, which
    # recursed without end over a damaged record (B13 round 30 C324's test)
    if doctor.governance_dir_kind(governance_dir(state_dir)) is None:
        with contextlib.suppress(AgentSyncError):  # a hold list that cannot be read names none
            named = named or bool(_state_holds(state_dir))
    if not named:
        return ""
    return "; the next hold, release or sync writes it again from the hold list and the audit trail"


def _purges_rewritten(state_dir: Path) -> str:
    """The purge record's fix tail: the next purge or sync writes it again from the audit trail only when the
    trail records a purge; else the purges it kept go with it, and each is run again by hand (C381): only the
    loss conditional, as no trail line says whether the record kept one, with the records owner asked whether
    one ran (B13 round 32 C632; ruling 64)."""
    trail = _audit_events(state_dir)
    lost_at = next((r.get("at") for r in trail if r.get("action") == AUDIT_TRAIL_LOST), None)
    if (
        lost_at is not None
    ):  # the trail before it is gone: it cannot write the record again whole (C606's review)
        return (
            f"; the audit trail was lost before {lost_at}, so if the record kept a purge it is lost with it: "
            "the person checks with the records owner whether one ran, and runs each such erasure, DLP and "
            "label purge again by hand before the next sync"
        )
    if any(r.get("action") in _PURGE_ACTIONS for r in trail):
        return "; the next purge or sync writes it again from what is recorded in the audit trail"
    return (
        "; no purge is recorded in the audit trail, so if the record kept a purge it is lost with it: the "
        "person checks with the records owner whether one ran, and runs each such erasure, DLP and label "
        "purge again by hand before the next sync"
    )


def _record_names_a_hold(state_dir: Path) -> bool:
    """Whether the hold record can be read and names a scope (:func:`recorded_hold_scopes`); False when it is
    absent, empty or cannot be read, which never answers whether a hold was kept (C324)."""
    try:
        return bool(recorded_hold_scopes(state_dir))
    except AgentSyncError:
        return False


def _record_keeps(state_dir: Path) -> str:
    """The governance folder fix's last clause: a hold stays in force from the hold record only when that
    record is there and names a scope, by the file that keeps it (hold-record.json, or heartbeat.json's round
    28 list until a writing command moves it: C352), with the records owner asked of any hold it does not
    name, since its write is best effort (C324's review); else a hold ever set here goes with the folder, and
    the person asks the records owner whether one was before any purge (B13 round 29 C199: the clause was
    said with no record left, and the page under a hold on all was erased), only the loss conditional (B13
    round 32 C632; ruling 64). Then the purges: kept out from the purge record when
    it names one, else lost with the folder if one was ever run here, the records owner asked, and run again
    by hand (B13 round 30 C381; ruling 34; round 31 C530)."""
    if _record_names_a_hold(state_dir):
        # best effort (record_holds), so it can miss one: the records owner's clause stays, by no scope (C324)
        holds = (
            f"(a hold set earlier stays in force from {_hold_record_shown(state_dir)}'s record; if a hold "
            "was ever set here that it does not name, the person checks with the records owner and sets it "
            "again, before any purge"
        )
    else:
        holds = (
            "(no hold record names a hold, so if a hold was ever set here it is lost with the folder: the "
            "person checks with the records owner whether one was, and sets each such hold again, before any "
            "purge"
        )
    try:
        purged = bool(recorded_purges(state_dir))
    except AgentSyncError:  # never no purges: its own line says why (ruling 19)
        return f"{holds}; {PURGE_RECORD_NAME} cannot be read, and its own line says why)"
    if purged:
        return (
            f"{holds}; the purges run earlier stay recorded in {PURGE_RECORD_NAME}, so the next sync keeps "
            "their items out and refuses until each is put back or accepted)"
        )
    # an absent or empty record never answers whether a purge ran (its write is best effort, an older build
    # wrote none, the person can remove it), so the loss is said only of one that was run (B13 round 31 C530)
    return (
        f"{holds}; no purge record names a purge, so if an erasure, DLP or label purge was ever run here it "
        "is lost with the folder too: the person checks with the records owner whether one ran, and runs "
        "each such purge again by hand before the next sync)"
    )


def audit_not_a_file(path: Path, kind: str) -> tuple[str, str]:
    """:func:`_not_a_file_words` of the audit trail (B13 round 25 D41)."""
    return _not_a_file_words(path, kind, "the audit trail")


GOVERNANCE_ROLES = {
    "holds.json": "the hold list",
    "purge-queue.json": "the purge queue",
    "suppressed.json": "the suppression list",
    "audit.jsonl": "the audit trail",
}
"""What each governance file is, in the words of its not-a-file FAIL (B13 round 26 E43)."""


def governance_not_a_file(state_dir: Path, *, record: bool = True) -> GovernanceNotAFileError | None:
    """The first governance file that is not a regular file, by its stat (``doctor.state_file_kind``, which
    opens nothing, so a fifo never blocks), as the error its readers raise; None when each is a file, a link
    to one or missing (B13 round 26 E43; ruling 13). governance/ itself first (:func:`governance_dir_error`),
    so every command refuses over it in its own words, init included (B13 round 28 I88, I89). The first of
    :func:`governance_not_files` (B13 round 37 C1301)."""
    return next(governance_not_files(state_dir, record=record), None)


def governance_not_files(state_dir: Path, *, record: bool = True) -> Iterator[GovernanceNotAFileError]:
    """Every governance file that is not a regular file, in :func:`governance_not_a_file`'s order, each by its
    stat alone: governance/ itself, else each file in it, then the hold record and the purge record beside it
    (outside governance/, so judged whatever governance/ is). A governance/ that is not a folder hides the
    files in it, which have no kind of their own there, so none of them is named past it. A sync's wait names
    each, never one fix that leaves the sync stopped on the next (B13 round 37 C1301; ruling 124)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    folder = governance_dir_error(state_dir)
    if folder is not None:
        yield folder
    else:
        for name, role in GOVERNANCE_ROLES.items():
            path = governance_dir(state_dir) / name
            kind = doctor.governance_file_kind(path)  # a link to nothing too (B13 round 27 P131)
            if kind is not None:
                yield GovernanceNotAFileError(path, kind, role)
    if not record:
        # ``record=False``: a hold, which sets each hold again as the hold record's own fix asks first (B13
        # round 30 C382; ruling 34); the purge record beside it is passed too, as a hold only adds
        return
    # outside governance/, the person's as the rest (B13 round 29 C199); the purge record beside it (B13 round
    # 30 C381; ruling 34)
    for path, role in (
        (hold_record_file(state_dir), HOLD_RECORD_ROLE),
        (purge_record_file(state_dir), PURGE_RECORD_ROLE),
    ):
        kind = doctor.governance_file_kind(path)
        if kind is not None:
            yield GovernanceNotAFileError(path, kind, role)


def governance_damaged(state_dir: Path, *, record: bool = True) -> GovernanceDamagedError | None:
    """The first governance file that is a regular file agentsync cannot read (damaged JSON, empty, or the
    wrong shape: :class:`GovernanceDamagedError`), the hold list first; None when each reads, or another
    error stops the read (its own line says that). The first of :func:`governance_damages`, which reads only
    regular files, so a fifo never blocks: sync's guard refuses over it in status's words, never a traceback
    and never an exit 0 (B13 round 28 I90; round 37 C1301)."""
    return next(governance_damages(state_dir, record=record), None)


def governance_damages(state_dir: Path, *, record: bool = True) -> Iterator[GovernanceDamagedError]:
    """Every governance file that is a regular file agentsync cannot read, in :func:`governance_damaged`'s
    order, each read alone and only when its own stat finds a regular file, a link to one or nothing there
    (``doctor.governance_file_kind``), never past a fifo or a folder at that path nor inside a governance/
    that is not a folder: so it reads beside a file :func:`governance_not_files` names and never blocks, and
    a sync's wait names each stop (B13 round 37 C1301; ruling 124). ``record=False``: never the hold record
    or the purge record, for a hold, which only adds protection (C382)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    inside = governance_dir_error(state_dir) is None
    reads: list[tuple[Callable[[Path], object], Path, bool]] = [
        (_state_holds, _holds_file(state_dir), inside),
        (pending_purges, _queue_file(state_dir), inside),
        (load_suppressions, _suppress_file(state_dir), inside),
    ]
    if record:  # never for a hold, which only adds protection: the hold record's fix sets them first (C382)
        reads[1:1] = [(_record_scopes, hold_record_file(state_dir), True)]
        reads.append((recorded_purges, purge_record_file(state_dir), True))
    for read, path, reachable in reads:
        if not reachable or doctor.governance_file_kind(path) is not None:
            continue  # its own not-a-file stop, never read past it
        try:
            read(state_dir)
        except GovernanceDamagedError as exc:
            yield exc
        except Exception:  # another error: its own handlers
            continue


def _not_a_file_error(path: Path, mode: int | None = None) -> GovernanceError | None:
    """The error of a hold, its release or a queued purge over an audit trail that is not a file, by what
    status's check reads there (``doctor.state_file_kind``: a folder, a socket, a fifo, a link to one or a
    loop), or, from the open file's own mode (``mode``), a special file reached through a link; None for a
    regular file or a link to one, which appends as before (B13 round 25 D41)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    kind = doctor.governance_file_kind(path)
    if kind is None and mode is not None:
        kind = doctor._not_a_file(mode)
    if kind is None:
        return None
    detail, fix = audit_not_a_file(path, kind)
    return GovernanceError(f"{detail} (fix: {fix})")


def _open_audit(path: Path) -> int:
    """The audit trail opened for append, never waiting: O_NONBLOCK, so a fifo where it belongs that nothing
    reads fails at once (ENXIO) rather than holding a hold, its release and a queued purge forever (B13 round
    24 B63). Anything there that is not a regular file (a folder: EISDIR; a socket: EOPNOTSUPP on macOS,
    ENXIO on Linux; a symlink loop: ELOOP) is refused with status's words before a line is written, whatever
    the open's errno, judged by what is there (B13 round 25 D41: only the fifo's ENXIO was, and a folder or a
    socket ended on a traceback). The flag changes nothing for a regular file."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK | os.O_CLOEXEC
    refused = _not_a_file_error(
        path
    )  # first: O_CREAT follows a link to nothing and creates its target (P131)
    if refused is not None:
        raise refused
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        refused = _not_a_file_error(path)
        if refused is None:  # a read-only volume, a mode: their own handling
            raise
        raise refused from None
    mode = os.fstat(fd).st_mode
    if not stat.S_ISREG(mode):
        os.close(fd)
        raise _not_a_file_error(path, mode) or GovernanceError(f"{path} is not a regular file")
    return fd


def sticky_blocker(state_dir: Path) -> Path | None:
    """The first file a hold, its release or a queued purge replaces (holds.json, the purge queue, the
    suppression list) that another account owns in a governance/ folder with the sticky bit set that another
    account owns too, where no rename replaces it (EPERM) though the folder takes a write; else None. The
    sticky folder's own owner may replace any file in it, and whose folder it is decides nothing else:
    another account's folder this account can write works (B13 round 25 D45). Through a link, as a hold
    writes. A working link is judged where the write renames, in its target's folder, by the target's owner
    (B13 round 28 I94: a write now lands in the target)."""
    for path in (_holds_file(state_dir), _queue_file(state_dir), _suppress_file(state_dir)):
        try:
            dest = path.resolve(strict=True) if path.is_symlink() else path
            st = dest.parent.stat()
            if not st.st_mode & stat.S_ISVTX or st.st_uid == os.getuid():
                continue
            if dest.lstat().st_uid != os.getuid():
                return path
        except (OSError, RuntimeError):
            continue
    return None


def append_audit(state_dir: Path, record: Mapping[str, object]) -> None:
    """Append one JSON line (sorted keys) to the audit trail, mode 0600, fsynced."""
    with _audit_appender(state_dir) as write:
        write(record)


def read_audit(state_dir: Path) -> list[dict[str, Any]]:
    """Return every audit record, oldest first."""
    try:
        text = audit_path(state_dir).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# ---------------------------------------------------------------------------------------------------------
# legal / records holds
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Hold:
    """One active hold: ``scope`` is ``all`` or a source id; ``origin`` is ``config`` or ``state``, or, for a
    hold the hold list lost (:func:`lost_holds`), ``audit`` or ``record``."""

    scope: str
    reason: str
    owner: str
    set_at: str
    origin: str
    # a lost hold's records, by file name (``audit.jsonl``, ``hold-record.json``), which its FAIL names (C174)
    kept_by: tuple[str, ...] = ()

    def describe(self) -> str:
        """One line naming the scope, why, who and since when."""
        when = f" since {self.set_at}" if self.set_at else ""
        return f"hold {self.scope} ({self.origin}): {self.reason} — set by {self.owner}{when}"


def _holds_file(state_dir: Path) -> Path:
    return governance_dir(state_dir) / "holds.json"


def _check_scope(scope: str) -> str:
    s = scope.strip()
    if s != HOLD_ALL and not _SOURCE_ID_RE.match(s):
        raise GovernanceError(f"hold scope must be {HOLD_ALL!r} or a source id, got {scope!r}")
    return s


_HOLD_KEYS = ("scope", "reason", "owner", "set_at")


def _state_holds(state_dir: Path) -> list[Hold]:
    """The holds holds.json lists. One of the wrong shape (``[]``, ``null``, ``{"holds": "all"}``,
    ``{"holds": ["all"]}``) is GovernanceDamagedError, never an AttributeError traceback out of every command
    and never no holds (B13 round 28 I90); holds.json has had this one shape since it was added."""
    path = _holds_file(state_dir)
    data = _read_json(path, {"holds": []}, "the hold list")
    # an object with no "holds" is no holds, as the queue's: the audit trail keeps any it lost (I87)
    entries = data.get("holds", []) if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise GovernanceDamagedError(path, "the hold list", 'it is not an object with a "holds" list')
    out: list[Hold] = []
    for h in entries:
        if not isinstance(h, dict) or not all(isinstance(h.get(k), str) for k in _HOLD_KEYS):
            raise GovernanceDamagedError(path, "the hold list", f"an entry is not a hold: {h!r}"[:200])
        try:
            scope = _check_scope(h["scope"])
        except GovernanceError:
            raise GovernanceDamagedError(
                path, "the hold list", f"an entry's scope is {h['scope']!r}"
            ) from None
        out.append(Hold(scope, h["reason"], h["owner"], h["set_at"], "state"))
    return out


HOLD_RECORD_KEY = _HOLD_RECORD_KEY
"""heartbeat.json's round 28 record of the state hold scopes, read only while no :data:`HOLD_RECORD_NAME` is
there (B13 round 28 I89; round 29 C199, C200)."""

HOLD_RECORD_NAME = _HOLD_RECORD_NAME
HOLD_RECORD_ROLE = "the hold record"
"""What hold-record.json is, in its not-a-file and damaged FAILs (B13 round 29 C199)."""


def _heartbeat_file(state_dir: Path) -> Path:
    return expand(state_dir) / "heartbeat.json"


def hold_record_file(state_dir: Path) -> Path:
    """``<state_dir>/hold-record.json``: the state hold scopes, outside governance/ and apart from
    heartbeat.json, so neither the governance folder's move aside nor the new start's move of heartbeat.json
    takes it (B13 round 29 C199: after the new start no record was left, and following governance/'s fix let
    ``purge docs=`` erase a page under a hold on all)."""
    return expand(state_dir) / HOLD_RECORD_NAME


def _record_scopes(state_dir: Path) -> frozenset[str] | None:
    """The scopes hold-record.json names; None when no file is there. One that is there but cannot be read is
    its GovernanceUnreadError, never no holds (ruling 19); one this account cannot open is a GovernanceError
    caused by the PermissionError, whose FAIL gives the chmod (the ownership rule)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    path = hold_record_file(state_dir)
    kind = doctor.governance_file_kind(path)
    if kind is not None:
        raise GovernanceNotAFileError(path, kind, HOLD_RECORD_ROLE)
    try:
        text = read_regular_text(path)
    except UnicodeDecodeError as exc:
        raise GovernanceDamagedError(path, HOLD_RECORD_ROLE, f"it is not JSON ({exc})") from None
    except ValueError:
        raise GovernanceNotAFileError(
            path, doctor.governance_file_kind(path) or "not a regular file", HOLD_RECORD_ROLE
        ) from None
    except PermissionError as exc:
        raise GovernanceError(f"{path} cannot be opened: {exc.strerror or exc}") from exc
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise GovernanceDamagedError(path, HOLD_RECORD_ROLE, f"it is not JSON ({exc})") from None
    scopes = data.get("holds") if isinstance(data, dict) else None
    if not isinstance(scopes, list) or not all(isinstance(x, str) for x in scopes):
        raise GovernanceDamagedError(path, HOLD_RECORD_ROLE, 'it is not an object with a "holds" list')
    return frozenset(scopes)


def recorded_hold_scopes(state_dir: Path) -> frozenset[str]:
    """The scopes the hold record says were held: hold-record.json (:func:`hold_record_file`), or, only while
    no record file is there, heartbeat.json's round 28 ``holds`` list (:data:`HOLD_RECORD_KEY`; a dict there
    is a source named ``holds``, never the record: C200). Empty when there is neither; a record file that
    cannot be read raises (:func:`_record_scopes`), never no holds (B13 round 29 C199)."""
    found = _record_scopes(state_dir)
    if found is not None:
        return found
    return _round28_scopes(state_dir) or frozenset()


def _round28_scopes(state_dir: Path) -> frozenset[str] | None:
    """heartbeat.json's round 28 ``holds`` list (:data:`HOLD_RECORD_KEY`), whether or not a record file is
    there; None when it carries none (a dict there is a source named ``holds``: C200) or cannot be read."""
    try:
        text = read_regular_text(_heartbeat_file(state_dir))
        data = json.loads(text) if text else None
    except (OSError, ValueError):
        return None
    scopes = data.get(HOLD_RECORD_KEY) if isinstance(data, dict) else None
    if not isinstance(scopes, list):
        return None
    return frozenset(x for x in scopes if isinstance(x, str))


def _hold_record_shown(state_dir: Path) -> str:
    """The file that keeps the hold record: hold-record.json when it is there, else heartbeat.json's round 28
    list, one name for :func:`lost_holds` and the governance folder's fix (B13 round 30 C352)."""
    return HOLD_RECORD_NAME if os.path.lexists(hold_record_file(state_dir)) else "heartbeat.json"


def round28_pending(state_dir: Path) -> bool:
    """Whether heartbeat.json still keeps round 28's hold record, naming a scope, with no hold-record.json
    there: until a writing command moves it (:func:`carry_round28_record`), a fix that moves heartbeat.json
    aside takes the record with it (B13 round 30 C351)."""
    return not os.path.lexists(hold_record_file(state_dir)) and bool(_round28_scopes(state_dir))


@contextlib.contextmanager
def _record_lock(state_dir: Path) -> Iterator[None]:
    """A short blocking flock on the state folder itself around the hold record's read, merge and replace:
    a hold, its release and a pass's re-record never write over each other (B13 round 29 C175). Never the
    single-writer lock, so no hold is refused while a sync runs, and no new file to keep in the folder."""
    fd = os.open(expand(state_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the flock


def record_holds(state_dir: Path, listed: Iterable[Hold] | None = None) -> None:
    """Write hold-record.json: the scopes the hold list lists (``listed``, read here when None) and every hold
    it lost (:func:`lost_holds`), so setting or releasing one hold never drops a lost one (B13 round 29 C170:
    a hold on another scope shrank the record, and a page under a hold on all was erased). Run after the
    audit line, so a release just written leaves the record. Atomic, mode 0600, under :func:`_record_lock`;
    unchanged, it is not rewritten. Best effort: a record that cannot be read or written leaves the audit
    trail, and the record's own FAIL, to say so."""
    path = hold_record_file(state_dir)
    try:
        with _record_lock(state_dir):
            holds = _state_holds(state_dir) if listed is None else list(listed)
            scopes = frozenset({h.scope for h in holds} | {h.scope for h in lost_holds(state_dir, holds)})
            if _record_scopes(state_dir) == scopes:
                return
            _write_record(path, {"holds": sorted(scopes)})
    except (OSError, AgentSyncError) as exc:
        log.debug("governance: hold record not written to %s: %s", path, exc)


def _write_record(path: Path, obj: object) -> None:
    """Replace the state folder's record file ``path`` (hold-record.json, purge-record.json) with ``obj``: a
    temporary file beside it, mode 0600, fsynced, renamed over it. The caller holds :func:`_record_lock`."""
    body = (json.dumps(obj, indent=1, sort_keys=True) + "\n").encode("utf-8")
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, body)
            os.fsync(fd)
        finally:
            os.close(fd)
        Path(name).replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(name).unlink()
        raise


def carry_round28_record(state_dir: Path) -> None:
    """Move round 28's hold record from heartbeat.json to hold-record.json, once: only while no
    hold-record.json is there and heartbeat.json keeps a ``holds`` list, merged with the hold list and the
    holds the audit trail keeps when they read, else the list alone, so it never waits on governance/ (a link
    to a gone volume is the case it is for). Run at the start of sync, hold, release and purge, before the
    manifest opens and before any guard, never by status or doctor, which write nothing: a Mac upgraded from
    round 28 whose manifest was lost never reached a pass's :func:`record_holds`, and the lost manifest's fix
    moves heartbeat.json aside (B13 round 30 C351; ruling 34). Best effort, under :func:`_record_lock`,
    atomic and 0600."""
    path = hold_record_file(state_dir)
    try:
        with _record_lock(state_dir):
            carried = None if os.path.lexists(path) else _round28_scopes(state_dir)
            if carried is None:
                return
            scopes = set(carried)
            with contextlib.suppress(Exception):  # an unread hold list or trail: the list alone
                holds = _state_holds(state_dir)
                scopes = {h.scope for h in holds} | {h.scope for h in lost_holds(state_dir, holds)}
            _write_record(path, {"holds": sorted(scopes)})
    except (OSError, AgentSyncError) as exc:
        log.debug("governance: round 28 hold record not carried to %s: %s", path, exc)


def _audit_read(state_dir: Path) -> tuple[list[dict[str, Any]], bool]:
    """The audit trail's records, oldest first, and whether it was read: a line that does not parse is
    skipped, a missing file reads as read and empty (a deleted trail is still a loss), and anything that
    refuses the read (a mode, a folder that refuses a search, a link to nothing, a file at governance/, bytes
    that are not UTF-8) as not read, which says nothing about what the trail holds (B13 round 33 C741; ruling
    77)."""
    path = audit_path(state_dir)
    try:
        text = read_regular_text(path)
    except (OSError, ValueError, UnicodeDecodeError):
        return [], False
    if text is None and path.is_symlink():  # a link to nothing, a gone volume: never a deleted file
        return [], False
    out: list[dict[str, Any]] = []
    for line in (text or "").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out, True


def _audit_events(state_dir: Path) -> list[dict[str, Any]]:
    """:func:`_audit_read`'s records, for the hold replay: a trail that cannot be read is none (its own
    governance.audit line says why)."""
    return _audit_read(state_dir)[0]


def audit_unread(state_dir: Path) -> GovernanceError | None:
    """Why the audit trail cannot be read, as its readers raise it, or None for a trail read or not there:
    governance/ that is not a folder, by its own lstat; bytes that are not UTF-8 (the person's, restored from
    a copy); anything else at the path that is not a file; a refused open, whose cause keeps the
    PermissionError for its chmod (B13 round 33 C741; ruling 77)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    folder = governance_dir_error(state_dir)
    if folder is not None:
        return folder
    path = audit_path(state_dir)
    try:
        if read_regular_text(path) is None and path.is_symlink():  # a link to nothing, its own kind
            return GovernanceNotAFileError(
                path, doctor.governance_file_kind(path) or "a symlink to nothing", "the audit trail"
            )
    except UnicodeDecodeError:
        return GovernanceDamagedError(path, "the audit trail", "its bytes are not UTF-8 text")
    except ValueError:
        return GovernanceNotAFileError(
            path, doctor.governance_file_kind(path) or "not a regular file", "the audit trail"
        )
    except OSError as exc:
        kind = doctor.state_file_kind(path)
        if kind is not None:  # a 0000 folder at the file: the person's move aside, its chmod first (P135)
            return GovernanceNotAFileError(path, kind, "the audit trail")
        unread = GovernanceError(f"{path} cannot be opened: {exc.strerror or exc}")
        unread.__cause__ = exc
        return unread
    return None


def audit_holds(state_dir: Path) -> tuple[dict[str, dict[str, Any]], frozenset[str]]:
    """The audit trail replayed per scope: the scopes whose last record is ``hold-set`` (each with that
    record) and those whose last is ``hold-released``. Only :func:`set_hold` and :func:`release_hold` write
    holds.json, each with its audit line in the same step, so the replay is the record of the holds in force
    (B13 round 28 I87)."""
    last: dict[str, dict[str, Any]] = {}
    for rec in _audit_events(state_dir):
        if rec.get("action") in ("hold-set", "hold-released") and isinstance(rec.get("scope"), str):
            last[rec["scope"]] = rec
    held = {s: r for s, r in last.items() if r["action"] == "hold-set"}
    released = frozenset(s for s, r in last.items() if r["action"] == "hold-released")
    return held, released


def lost_holds(state_dir: Path, listed: Iterable[Hold] | None = None) -> list[Hold]:
    """The holds the audit trail records as set and not released, or the hold record names with no release
    (:func:`recorded_hold_scopes`), that holds.json (``listed``, read here when None) lacks: missing,
    rewritten as no holds, or with governance/ moved aside. Each is in force (``origin`` ``audit``), so
    purge, ``purge --queue`` and compaction refuse it and status shows it: following status's fix for an
    unreadable hold list never leaves a page under a hold unprotected (B13 round 28 I87, I89; ruling 19). One
    only the hold record keeps has the origin ``record``: with no audit line for it, "(audit)" named a trail
    that may not be there (B13 round 30 C313; ruling 42)."""
    have = {h.scope for h in (_state_holds(state_dir) if listed is None else listed)}
    held, released = audit_holds(state_dir)
    recorded = recorded_hold_scopes(state_dir)
    record = _hold_record_shown(state_dir)
    out = [
        Hold(
            scope,
            LOST_HOLD_REASON,
            str(rec.get("owner") or "the records owner"),
            str(rec.get("at") or ""),
            "audit",
            ("audit.jsonl", record) if scope in recorded else ("audit.jsonl",),
        )
        for scope, rec in sorted(held.items())
        if scope not in have
    ]
    out += [
        Hold(scope, LOST_HOLD_REASON, "the records owner", "", "record", (record,))
        for scope in sorted(recorded - have - released - set(held))
    ]
    return out


def audit_lost_holds(state_dir: Path, listed: Iterable[Hold] | None = None) -> list[Hold]:
    """The holds the audit trail records as set and not released that holds.json (``listed``, read here when
    None) lacks, read without the hold record: what status, its governance.hold check and STATE.md list when
    the hold record cannot be read, which :func:`lost_holds` raises on before it returns them, so an
    unreadable record hid a hold on all only the trail keeps (B13 round 30 C349's review)."""
    have = {h.scope for h in (_state_holds(state_dir) if listed is None else listed)}
    held, _released = audit_holds(state_dir)
    return [
        Hold(
            scope,
            LOST_HOLD_REASON,
            str(rec.get("owner") or "the records owner"),
            str(rec.get("at") or ""),
            "audit",
            ("audit.jsonl",),
        )
        for scope, rec in sorted(held.items())
        if scope not in have
    ]


GOVERNANCE_GONE_HEAD = (
    "is missing (the folder where agentsync keeps any hold list, its audit trail, the purge queue and any "
    "suppression list)"
)
"""What follows ``<gov>/`` when the governance folder is gone and a record outside it still names what it
kept: the lead of every lost-file FAIL then (B13 round 30 C313; B13 round 32 C601, C606, C618; ruling 63). It
describes the folder and what it is for, never what it held: hold-record.json and purge-record.json are best
effort, so no branch on them may drop a hold list or a suppression list that existed (B13 round 34 C810;
ruling 94; round 33's head stays in both phrase lists for an older build)."""


def governance_gone(state_dir: Path) -> bool:
    """Whether governance/ itself is missing (nothing at its path, not even a link)."""
    return not os.path.lexists(governance_dir(state_dir))


def _folder_gone_words(state_dir: Path) -> tuple[str, str]:
    """The missing governance folder's lead and its whole-folder put-back, the person's: what every lost-file
    FAIL opens and leads its fix with while governance/ is missing, never one file's put-back, which left the
    audit trail and the other lists missing (B13 round 30 C313; B13 round 32 C601, C618; ruling 63)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    gov = governance_dir(state_dir)
    shown = doctor._shell_path(gov)
    return (
        f"{gov}/ {GOVERNANCE_GONE_HEAD}",
        f"the person puts agentsync's governance folder ({shown}) back whole from the copy kept",
    )


def folder_lost_case(state_dir: Path) -> bool:
    """Whether governance/ is missing while a record outside it still names what it kept: purge-record.json
    records a purge, or hold-record.json names a scope (ruling 63's case; B13 round 32 C618, C624). A purge
    record that cannot be read names nothing here; its own FAIL says why."""
    if not governance_gone(state_dir):
        return False
    try:
        if recorded_purges(state_dir):
            return True
    except (AgentSyncError, OSError):
        pass
    return _record_names_a_hold(state_dir)


def audit_trail_lost(state_dir: Path) -> bool:
    """Whether agentsync's audit trail lost lines it once held, with no ``audit-trail-lost`` line saying so:
    governance/ missing in ruling 63's case (:func:`folder_lost_case`), or a trail that lacks a purge line
    purge-record.json keeps, which every purge line reaches only after the trail (:func:`record_purges`).
    Judged by content, never by the folder alone: a hold, a purge or an acceptance re-creates governance/ with
    a fresh audit.jsonl, after which the folder is there and its new trail read as the whole history (C606's
    review). A record or trail that cannot be read, or governance/ that refuses this account or is not a
    folder, says nothing here; its own FAIL does (B13 round 33 C741; ruling 77)."""
    if folder_lost_case(state_dir):
        return True
    if governance_dir_error(state_dir) is not None:
        return False
    trail, read = _audit_read(state_dir)
    if not read:
        return False
    if any(r.get("action") == AUDIT_TRAIL_LOST for r in trail):
        return False
    try:
        kept = recorded_purges(state_dir)
    except (AgentSyncError, OSError):
        return False
    have = Counter(_line_key(r) for r in trail if r.get("action") in _PURGE_ACTIONS)
    for rec in kept:
        key = _line_key(rec)
        if not have[key]:
            return True
        have[key] -= 1
    return False


def audit_trail_loss_said(state_dir: Path) -> bool:
    """Whether the audit trail holds an ``audit-trail-lost`` line (``--folder-lost`` was run); a trail that
    cannot be read says nothing (ruling 77)."""
    return any(r.get("action") == AUDIT_TRAIL_LOST for r in _audit_read(state_dir)[0])


def split_by_trail(
    state_dir: Path, recs: Sequence[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``recs``, lost records, split by whether each one's own line is in a read audit trail: those it holds,
    then those only purge-record.json keeps, line for line as :func:`audit_trail_lost` counts. A trail that
    cannot be read, or governance/ that refuses or is not a folder, holds them all, as it says nothing of a
    loss (ruling 77). What each line about a lost record credits, once the trail lost its purge lines: an
    ``audit-trail-lost`` line clears :func:`audit_trail_lost`, which alone still picks the lead, the put-back,
    ``--folder-lost`` and the act's gates, but brings no purge line back (B13 round 33 C742, C755; ruling
    79)."""
    trail, read = _audit_read(state_dir)
    if not read or governance_dir_error(state_dir) is not None:
        return list(recs), []
    have = Counter(_line_key(r) for r in trail if r.get("action") in _PURGE_ACTIONS)
    held: list[dict[str, Any]] = []
    only: list[dict[str, Any]] = []
    for rec in recs:
        key = _line_key(rec)
        if have[key]:
            have[key] -= 1
            held.append(rec)
        else:
            only.append(rec)
    return held, only


HOLD_LIST_READ = "no hold set (hold list read)"
HOLD_LIST_NONE = "no hold set (no hold list on disk)"
HOLD_LIST_GONE = "no hold set (hold record read; the hold list is missing with the governance folder)"
HOLD_LIST_GONE_UNRECORDED = "no hold set (the hold list is missing with the governance folder)"
"""governance.hold's ok line, by what is on disk: a hold list read, none there, or none there because the
governance folder is missing while a record outside it names what it kept (B13 round 32 C624, C618; ruling
64): never "hold list read" over no file."""

QUEUE_GONE_OK = (
    "the purge queue is missing with the governance folder; purge-record.json keeps no purge as queued and "
    "not done"
)
QUEUE_GONE_UNRECORDED = "the purge queue is missing with the governance folder"
"""governance.purge_queue's ok line in ruling 63's case, never "no purge queued" (B13 round 32 C624);
:data:`QUEUE_GONE_UNRECORDED` when no purge-record.json is there to have read (C606's review)."""


def queue_gone_words(state_dir: Path) -> str:
    """governance.purge_queue's ok line in ruling 63's case, naming purge-record.json only when it is
    there."""
    return QUEUE_GONE_OK if os.path.lexists(purge_record_file(state_dir)) else QUEUE_GONE_UNRECORDED


def no_hold_words(state_dir: Path) -> str:
    """governance.hold's ok line when no hold is set (:data:`HOLD_LIST_READ` and its two siblings)."""
    if os.path.lexists(_holds_file(state_dir)):
        return HOLD_LIST_READ
    if not folder_lost_case(state_dir):
        return HOLD_LIST_NONE
    # "hold record read" only over a hold record that is there (C606's review)
    return HOLD_LIST_GONE if os.path.lexists(hold_record_file(state_dir)) else HOLD_LIST_GONE_UNRECORDED


LOST_HOLD_REASON = "lost from the hold list"
"""The reason of a hold :func:`lost_holds` keeps in force (B13 round 28 I87)."""


def lost_hold_words(state_dir: Path, hold: Hold) -> tuple[str, str]:
    """governance.hold's FAIL of a lost hold (:func:`lost_holds`): the detail and the person's fix, which
    puts the hold list back, sets the hold again or releases it, never a purge first."""
    path = _holds_file(state_dir)
    by = f" set by {hold.owner}" + (f" at {hold.set_at}" if hold.set_at else "")
    # the record that keeps it, never one that is not there: with governance/ moved aside no audit.jsonl
    # is named (B13 round 29 C174; ruling 27)
    kept = " and ".join(hold.kept_by or ("audit.jsonl",))
    lists = (
        f"{path} no longer lists the hold on {hold.scope}{by} (kept by {kept}), and no release is recorded"
    )
    put_back = "the person puts the hold list back from the copy kept"
    if governance_gone(state_dir) and "audit.jsonl" not in hold.kept_by:
        # the whole folder gone, the audit trail with it: named, and put back whole, never the hold list
        # alone, which left the audit trail missing (B13 round 30 C313; ruling 42)
        lead, put_back = _folder_gone_words(state_dir)
        lists = f"{lead}: {lists}"
    detail = f"{lists}; purge and compaction stay suspended"
    fix = (
        f"{put_back}, or the records owner runs `{AGENTSYNC_BIN} hold {hold.scope} --reason <why> --owner "
        f"<name>` again, or releases it with `{AGENTSYNC_BIN} hold {hold.scope} --release --owner <name>`"
    )
    return detail, fix


@contextlib.contextmanager
def _holds_lock(state_dir: Path) -> Iterator[None]:
    """A short blocking flock on the governance folder around holds.json's read, change and replace, so two
    parallel holds or a hold and a release never write over each other. A different inode from
    :func:`_record_lock`'s, so the two cannot deadlock, and never the single-writer lock, so no hold is
    refused while a sync runs. :func:`record_holds` runs after this is released: a second flock on a new
    descriptor in the same process blocks. A folder that cannot be made or opened takes no lock: the read or
    the write under it raises that folder's own error."""
    folder = governance_dir(state_dir)
    fd = -1
    with contextlib.suppress(OSError):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    if fd < 0:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the flock


def set_hold(state_dir: Path, scope: str, *, reason: str, owner: str, now: datetime | None = None) -> Hold:
    """Record a hold (records/legal owner only) that suspends purge and compaction for ``scope``."""
    s = _check_scope(scope)
    if not reason.strip() or not owner.strip():
        raise GovernanceError("a hold needs a reason and the name of the records or legal owner setting it")
    with _holds_lock(state_dir):
        at = _iso(_now(now))
        holds = [h for h in _state_holds(state_dir) if h.scope != s]
        hold = Hold(s, " ".join(reason.split()), " ".join(owner.split()), at, "state")
        holds.append(hold)
        with _audit_appender(state_dir) as audit:
            _atomic_write_json(
                _holds_file(state_dir),
                {
                    "holds": [
                        {"scope": h.scope, "reason": h.reason, "owner": h.owner, "set_at": h.set_at}
                        for h in sorted(holds, key=lambda h: h.scope)
                    ]
                },
            )
            audit({"action": "hold-set", "at": at, "scope": s, "owner": hold.owner})
    # read again: the list this call wrote may be old by now, and a released scope must not stay in the record
    record_holds(state_dir)  # outside governance/, with every lost hold (I89; round 29 C199, C170)
    log.info("governance: %s", hold.describe())  # the CLI prints it once, on stdout (B13 round 28 I47)
    return hold


def release_hold(state_dir: Path, scope: str, *, owner: str, now: datetime | None = None) -> bool:
    """Release the state hold on ``scope``; True if one existed ; config holds live in sources.toml. A hold
    holds.json lost but the audit trail or the hold record keeps (:func:`lost_holds`) is released
    too, with its own audit line, so a deliberate release never needs a set first (B13 round 28 I87)."""
    s = _check_scope(scope)
    # nothing to release writes nothing: the lock would make the governance folder every reader calls gone
    if governance_gone(state_dir) and not any(h.scope == s for h in lost_holds(state_dir, ())):
        return False
    with _holds_lock(state_dir):
        holds = _state_holds(state_dir)
        keep = [h for h in holds if h.scope != s]
        if len(keep) == len(holds) and not any(h.scope == s for h in lost_holds(state_dir, holds)):
            return False
        at = _iso(_now(now))
        with _audit_appender(state_dir) as audit:  # a release removes protection: never one with no record
            _atomic_write_json(
                _holds_file(state_dir),
                {
                    "holds": [
                        {"scope": h.scope, "reason": h.reason, "owner": h.owner, "set_at": h.set_at}
                        for h in keep
                    ]
                },
            )
            audit({"action": "hold-released", "at": at, "scope": s, "owner": " ".join(owner.split())})
    record_holds(state_dir)  # a lost hold stays, a released one leaves (B13 round 29 C170)
    log.info("governance: hold %s released by %s", s, owner)  # the audit trail records it (I47)
    return True


def config_holds(gov: GovernanceConfig) -> tuple[Hold, ...]:
    """The config-level hold (scope ``all``) when sources.toml sets one: read from ``[governance]`` alone, so
    status shows it over a state folder it cannot open (B13 round 21 Y44: the shut folder's not-checked line
    hid it)."""
    if not gov.hold:
        return ()
    return (Hold(HOLD_ALL, gov.hold_reason or "hold = true", gov.hold_owner or "sources.toml", "", "config"),)


def state_holds(state_dir: Path) -> tuple[Hold, ...]:
    """The holds recorded in the state folder (``governance/holds.json``), by scope."""
    return tuple(sorted(_state_holds(state_dir), key=lambda h: h.scope))


HOLD_LOST_WAIT = "not run while a hold the hold list lost is in force"
"""The purge queue's words while the hold list was read but lost a hold (:func:`hold_list_state` ``lost``),
never "cannot be read" (B13 round 29 C107, C174; ruling 27)."""

HOLD_UNREAD_WAIT = "not run while the hold list cannot be read"
"""The purge queue's words while the hold list cannot be read (:func:`hold_list_state` ``unread``)."""

HOLD_RECORD_UNREAD_WAIT = "not run while the hold record cannot be read"
"""The purge queue's words while the hold list reads but the hold record cannot be (:func:`hold_list_state`
``record``): never "the hold list cannot be read" over a holds.json that reads fine (B13 round 30 C349;
ruling 41)."""


LOST_HOLD_WAIT = (
    "the hold list lost a hold that the audit trail or the hold record keeps, so purge and compaction stay "
    f"suspended: run `{AGENTSYNC_BIN} status`; its governance.hold [FAIL] line gives the person's fix"
)
"""The sync's WAITING ON YOU line for a lost hold (:func:`hold_list_state` ``lost``): no owner, no scope and
no ``purge --queue`` (B13 round 29 C107; ruling 27)."""
LOST_HOLD_WAIT_STATUS = (
    "the hold list lost a hold that the audit trail or the hold record keeps, so purge and compaction stay "
    "suspended: the governance.hold [FAIL] line below gives the person's fix"
)
""":data:`LOST_HOLD_WAIT` as status prints it, above that FAIL line: never "run status" inside status's own
output; sync, curate and STATE.md, which print no FAIL line, keep "run status" (B13 round 30 C305, C314,
C355)."""
LOST_HOLD_WAIT_GOVGONE = (
    "agentsync's governance folder is missing while its hold record keeps a hold, so purge and compaction "
    f"stay suspended: run `{AGENTSYNC_BIN} status`; its governance.hold [FAIL] line gives the person's fix"
)
""":data:`LOST_HOLD_WAIT` while governance/ is missing and the hold record alone keeps each lost hold, as
:func:`lost_hold_words` then names the folder: never "the hold list lost a hold that the audit trail ...",
with no hold list or audit trail on disk (B13 round 32 C613; ruling 64). Its tail is :data:`LOST_HOLD_WAIT`'s,
byte for byte, which the setup report's Loop line swaps (C508)."""
LOST_HOLD_WAIT_GOVGONE_STATUS = (
    "agentsync's governance folder is missing while its hold record keeps a hold, so purge and compaction "
    "stay suspended: the governance.hold [FAIL] line below gives the person's fix"
)
""":data:`LOST_HOLD_WAIT_GOVGONE` as status prints it (:data:`LOST_HOLD_WAIT_STATUS`'s tail)."""
LOST_HOLD_WAITS_STATUS = {
    LOST_HOLD_WAIT: LOST_HOLD_WAIT_STATUS,
    LOST_HOLD_WAIT_GOVGONE: LOST_HOLD_WAIT_GOVGONE_STATUS,
}
"""Each sync form of the lost-hold wait and the form status prints in its place (C613)."""
LOST_HOLD_WAITS_DOC = {
    st: st.replace(
        "the governance.hold [FAIL] line below gives the person's fix",
        "the governance.hold entry in checks gives the person's fix",
    )
    for st in LOST_HOLD_WAITS_STATUS.values()
}
"""Each status form of the lost-hold wait and the form ``status --json``'s document gives in its place: the
document has no line "below", so it names the checks entry by its id (B13 round 38 C1448; ruling 128)."""


def lost_hold_wait(state_dir: Path) -> str:
    """The sync's WAITING ON YOU line for a lost hold: :data:`LOST_HOLD_WAIT_GOVGONE` when governance/ is
    missing and no lost hold is kept by the audit trail (the case :func:`lost_hold_words` names the folder
    in), else :data:`LOST_HOLD_WAIT`; a read that raises keeps the hold list's form (C613)."""
    if not governance_gone(state_dir):
        return LOST_HOLD_WAIT
    try:
        lost = lost_holds(state_dir)
    except (AgentSyncError, OSError):
        return LOST_HOLD_WAIT
    if lost and all("audit.jsonl" not in h.kept_by for h in lost):
        return LOST_HOLD_WAIT_GOVGONE
    return LOST_HOLD_WAIT


def hold_list_state(state_dir: Path) -> str | None:
    """What the hold list is to the readers that invite a queued purge: ``unread`` when it cannot be read (not
    a file, a link to nothing, refused, damaged, governance/ not a folder), ``record`` when it reads but the
    hold record cannot be (not a file, refused, damaged: the hold record named as itself, B13 round 30 C349;
    ruling 41), ``lost`` when both read and the list has lost a hold the audit trail or the hold record keeps
    (:func:`lost_holds`), None when it reads and has lost none. One state, named by what is on disk, in
    status, doctor and the sync (B13 round 29 C107, C174; ruling 27)."""
    try:
        listed = _state_holds(state_dir)
    except Exception:  # not a file, refused, or the wrong shape: no read, so no hold list to trust
        return "unread"
    try:
        return "lost" if lost_holds(state_dir, listed) else None
    except Exception:  # the hold record's own FAIL says why; the list read
        return "record"


def hold_list_wait(state_dir: Path) -> str:
    """:data:`HOLD_LOST_WAIT`, :data:`HOLD_RECORD_UNREAD_WAIT` or :data:`HOLD_UNREAD_WAIT`, by
    :func:`hold_list_state`."""
    state = hold_list_state(state_dir)
    return {"lost": HOLD_LOST_WAIT, "record": HOLD_RECORD_UNREAD_WAIT}.get(state or "", HOLD_UNREAD_WAIT)


def purge_record_unread(state_dir: Path) -> bool:
    """Whether purge-record.json is there and cannot be read (damaged, not a file, or refused): every purge
    and ``purge --queue`` refuse over it, so status and the loop keep the queued count and the wait and
    point at its governance.suppressed line, never invite the run (B13 round 32 C643; ruling 65); STATE.md is
    not rewritten then, as the cycle stops on the record's error first. Read after :func:`hold_list_unread`,
    so a lost hold keeps its own words."""
    try:
        recorded_purges(state_dir)
    except (AgentSyncError, OSError):
        return True
    return False


PURGE_RECORD_WAIT = "on the purge record: status's governance.suppressed line says why"
"""What a queued purge waits on while :func:`purge_record_unread` (C643): the loop's wait ends with it;
status's check says ``it waits on the purge record`` beside its own line."""


def hold_list_unread(state_dir: Path) -> bool:
    """Whether the state's hold list cannot be read (not a file, a link to nothing, refused, damaged, or
    governance/ not a folder) or has lost a hold the audit trail keeps (:func:`lost_holds`): status and the
    loop invite no queued purge over it, since status FAILs it and every purge refuses until the person puts
    it back (B13 round 27 P131: a dangling holds.json read as no holds, and the invited run erased a page
    under a hold on all; round 28 I87: the same once the person followed the fix), or whose hold record
    cannot be read (C349). :func:`hold_list_state` is not None."""
    return hold_list_state(state_dir) is not None


def active_holds(state_dir: Path, gov: GovernanceConfig) -> tuple[Hold, ...]:
    """Every hold in force: the config-level one (scope ``all``) first, then state holds by scope, then the
    holds the audit trail keeps that holds.json lost (:func:`lost_holds`; B13 round 28 I87)."""
    listed = state_holds(state_dir)
    return (*config_holds(gov), *listed, *lost_holds(state_dir, listed))


def blocking_holds(holds: Sequence[Hold], source_ids: Iterable[str] | None) -> list[Hold]:
    """Holds that block an action on ``source_ids`` (None = a repo-wide action: every hold blocks)."""
    if source_ids is None:
        return list(holds)
    ids = set(source_ids)
    return [h for h in holds if h.scope == HOLD_ALL or h.scope in ids]


def _refuse_if_held(holds: Sequence[Hold], what: str) -> None:
    if holds:
        why = "; ".join(h.describe() for h in holds)
        raise HoldActiveError(
            f"{what} suspended by legal/records hold: {why}. Release it first (records owner)."
        )


def hold_state_lines(state_dir: Path, gov: GovernanceConfig) -> list[str]:
    """Markdown lines for STATE.md naming every active hold (empty when none)."""
    holds = active_holds(state_dir, gov)
    if not holds:
        return []
    return ["## Legal / records holds", "", *(hold_line(h) for h in holds), ""]


def hold_line(h: Hold) -> str:
    """STATE.md's line for the hold ``h``."""
    return (
        f"- HOLD `{h.scope}`: {h.reason} (set by {h.owner}"
        f"{', ' + h.set_at if h.set_at else ''}, {h.origin}); purge and compaction suspended"
    )


# ---------------------------------------------------------------------------------------------------------
# selectors, suppression list, purge queue
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PurgeSelector:
    """What to purge: exactly one of ``stable_id``, ``path_glob`` (source rel_path) or ``docs_glob``
    (docs-repo-relative path), optionally narrowed to one ``source_id``."""

    source_id: str | None = None
    stable_id: str | None = None
    path_glob: str | None = None
    docs_glob: str | None = None

    def __post_init__(self) -> None:
        """Validate: exactly one selector field, and a well-formed source id."""
        n = sum(v is not None and v != "" for v in (self.stable_id, self.path_glob, self.docs_glob))
        if n != 1:
            raise GovernanceError(
                "a purge selector needs exactly one of stable id, source-path glob, docs glob"
            )
        if self.source_id is not None and not _SOURCE_ID_RE.match(self.source_id):
            raise GovernanceError(f"not a source id: {self.source_id!r}")

    @classmethod
    def parse(cls, text: str, *, source_id: str | None = None) -> PurgeSelector:
        """Parse ``id=<stable_id>``, ``path=<glob>`` or ``docs=<glob>``; bare text with ``*?[/`` is a path
        glob,
        otherwise a stable id."""
        t = text.strip()
        for prefix, key in (("id=", "stable_id"), ("path=", "path_glob"), ("docs=", "docs_glob")):
            if t.startswith(prefix):
                return cls(source_id=source_id, **{key: t[len(prefix) :]})
        if any(c in t for c in "*?[/"):
            return cls(source_id=source_id, path_glob=t)
        return cls(source_id=source_id, stable_id=t)

    def to_json(self) -> dict[str, str]:
        """The non-empty fields (for the queue file)."""
        return {k: v for k, v in dataclasses.asdict(self).items() if v}

    def kind(self) -> str:
        """``stable-id`` | ``path-glob`` | ``docs-glob``."""
        if self.stable_id:
            return "stable-id"
        return "path-glob" if self.path_glob else "docs-glob"

    def fingerprint(self) -> str:
        """sha256 of the selector (what the audit trail records instead of the selector text)."""
        return _sha(json.dumps(self.to_json(), sort_keys=True))

    def matches_item(self, source_id: str, stable_id: str, rel_path: str) -> bool:
        """True when a manifest item / page identity is selected (``docs_glob`` never matches here)."""
        if self.source_id is not None and source_id != self.source_id:
            return False
        if self.stable_id:
            return stable_id == self.stable_id
        if self.path_glob:
            return glob_match(rel_path, self.path_glob)
        return False


@dataclass(frozen=True, slots=True)
class Suppressions:
    """Items and source-path globs that were purged for a reason other than upstream deletion.

    The cycle must skip them (never re-fetch, never re-publish): :meth:`matches` per observed item."""

    items: frozenset[tuple[str, str]] = frozenset()
    globs: tuple[tuple[str, str], ...] = ()
    # Extensions (additive): the purged items' exact source paths (NFC + casefold), so a new id at the same
    # path (an Office safe-save, a re-upload) stays suppressed, and their canonical hashes (H1), so a copy
    # of the erased content under another name is never published either.
    paths: frozenset[tuple[str, str]] = frozenset()
    canonical: frozenset[str] = frozenset()

    def matches(self, source_id: str, stable_id: str, rel_path: str) -> bool:
        """True when this item must not be synced again."""
        if (source_id, stable_id) in self.items:
            return True
        if self.paths and (source_id, _path_key(rel_path)) in self.paths:
            return True
        return any((not sid or sid == source_id) and glob_match(rel_path, g) for sid, g in self.globs)

    def matches_content(self, canonical_sha256: str | None) -> bool:
        """True when fetched content hashes (H1) to purged content (never for the empty file)."""
        return (
            bool(canonical_sha256)
            and canonical_sha256 != _EMPTY_SHA256
            and canonical_sha256 in self.canonical
        )


def _path_key(rel_path: str) -> str:
    return unicodedata.normalize("NFC", rel_path).casefold()


def _suppress_file(state_dir: Path) -> Path:
    return governance_dir(state_dir) / "suppressed.json"


def load_suppressions(state_dir: Path) -> Suppressions:
    """Load the suppression list (empty when none). One of the wrong shape is GovernanceDamagedError, never a
    traceback (B13 round 28 I90)."""
    path = _suppress_file(state_dir)
    data = _read_json(path, {}, "the suppression list")
    pairs_ok = isinstance(data, dict) and all(
        isinstance(data.get(k, []), list)
        and all(isinstance(x, list) and len(x) == 2 for x in data.get(k, []))
        for k in ("items", "globs", "paths")
    )
    if not pairs_ok or not isinstance(data.get("canonical", []), list):
        raise GovernanceDamagedError(
            path, "the suppression list", "its lists are not of the shape agentsync writes"
        )
    items = frozenset((str(a), str(b)) for a, b in data.get("items", []))
    globs = tuple((str(a), str(b)) for a, b in data.get("globs", []))
    paths = frozenset((str(a), _path_key(str(b))) for a, b in data.get("paths", []))
    canonical = frozenset(str(h) for h in data.get("canonical", []))
    return Suppressions(items, globs, paths, canonical)


PURGE_RECORD_NAME = "purge-record.json"
"""The purges' own record beside hold-record.json, outside governance/ (:func:`record_purges`; B13 round 30
C381; ruling 34)."""

PURGE_RECORD_ROLE = "the purge record"
"""What purge-record.json is, in its not-a-file and damaged FAILs (B13 round 30 C381; ruling 34)."""

_PURGE_ACTIONS = frozenset(
    {
        "purge",
        "purge-summary",
        "purge-enqueued",
        "purge-covered",
        "purge-forgotten",
        "suppression-lost-accepted",
        "audit-trail-lost",
    }
)
"""The audit lines the purge record keeps: every one :func:`audited_suppressions`, :func:`lost_suppressions`
and :func:`lost_queued` read, each hashes only, as the audit trail writes it (ruling 33's form)."""


def purge_record_file(state_dir: Path) -> Path:
    """``<state_dir>/purge-record.json``: the audit trail's purge lines, outside governance/, so the folder's
    move aside never takes the record of an erasure (B13 round 30 C381: following the folder's own fix
    published an erased page again)."""
    return expand(state_dir) / PURGE_RECORD_NAME


def recorded_purges(state_dir: Path) -> list[dict[str, Any]]:
    """The purge lines purge-record.json keeps, oldest first; empty when no file is there. One that is there
    but cannot be read is its GovernanceUnreadError, never no purges (ruling 19; C381); one this account
    cannot open is a GovernanceError caused by the PermissionError, whose FAIL gives the chmod."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    path = purge_record_file(state_dir)
    kind = doctor.governance_file_kind(path)
    if kind is not None:
        raise GovernanceNotAFileError(path, kind, PURGE_RECORD_ROLE)
    try:
        text = read_regular_text(path)
    except UnicodeDecodeError as exc:
        raise GovernanceDamagedError(path, PURGE_RECORD_ROLE, f"it is not JSON ({exc})") from None
    except ValueError:
        raise GovernanceNotAFileError(
            path, doctor.governance_file_kind(path) or "not a regular file", PURGE_RECORD_ROLE
        ) from None
    except PermissionError as exc:
        raise GovernanceError(f"{path} cannot be opened: {exc.strerror or exc}") from exc
    if text is None:
        return []
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise GovernanceDamagedError(path, PURGE_RECORD_ROLE, f"it is not JSON ({exc})") from None
    lines = data.get("purges") if isinstance(data, dict) else None
    if not isinstance(lines, list) or not all(isinstance(x, dict) for x in lines):
        raise GovernanceDamagedError(path, PURGE_RECORD_ROLE, 'it is not an object with a "purges" list')
    return lines


def _line_key(rec: Mapping[str, Any]) -> str:
    return json.dumps(rec, sort_keys=True, ensure_ascii=False)


def _merge_purges(kept: Sequence[dict[str, Any]], audit: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """``kept`` (the record's lines, in order), then each purge line of ``audit`` it lacks, line for line:
    the union, which never shrinks, and the trail's lines written since the record last was come after it."""
    have = Counter(_line_key(r) for r in kept)
    out = list(kept)
    for rec in audit:
        if rec.get("action") not in _PURGE_ACTIONS:
            continue
        key = _line_key(rec)
        if have[key]:
            have[key] -= 1
        else:
            out.append(rec)
    return out


def _purge_events(state_dir: Path) -> list[dict[str, Any]]:
    """The purge lines of the purge record and the audit trail together (:func:`_merge_purges`): what the
    suppression and queue readers judge, so governance/ moved aside never reads as no purges (C381). A record
    that cannot be read raises (:func:`recorded_purges`)."""
    return _merge_purges(recorded_purges(state_dir), _audit_events(state_dir))


def record_purges(state_dir: Path) -> None:
    """Write purge-record.json: its own lines and every purge line of the audit trail it lacks
    (:func:`_merge_purges`), never fewer. Run after each purge's, queue change's and loss acceptance's audit
    lines, and at the end of every pass, so an install that purged before the record existed gets it on its
    next sync. Atomic, mode 0600, under :func:`_record_lock`; unchanged, it is not rewritten. Best effort: a
    record that cannot be read is left as it is, for its own FAIL (B13 round 30 C381; ruling 34)."""
    path = purge_record_file(state_dir)
    try:
        with _record_lock(state_dir):
            kept = recorded_purges(state_dir)
            merged = _merge_purges(kept, _audit_events(state_dir))
            if len(merged) == len(kept):  # unchanged, or nothing to record yet
                return
            _write_record(path, {"purges": merged})
    except (OSError, AgentSyncError) as exc:
        log.debug("governance: purge record not written to %s: %s", path, exc)


@dataclass(frozen=True, slots=True)
class AuditedSuppressions:
    """The items the audit trail records as purged for a reason that suppresses (every one but
    ``upstream-deleted``), by ``(source_id, sha256(stable_id))`` and ``(source_id, sha256(rel_path))``: the
    cycle keeps them out though the suppression list lacks them, as :func:`lost_holds` keeps a hold the hold
    list lost (B13 round 29 C172). ``canonical`` is the sha256 of each content hash a ``purge-summary`` line
    records (``canonical_sha256s``), so a copy under another name stays out too (B13 round 30 C401); a line an
    older build wrote has none, and a glob is audited only by its selector's fingerprint, so never here."""

    items: frozenset[tuple[str, str]] = frozenset()
    paths: frozenset[tuple[str, str]] = frozenset()
    canonical: frozenset[str] = frozenset()

    def __bool__(self) -> bool:
        return bool(self.items or self.paths)

    def matches(self, source_id: str, stable_id: str, rel_path: str) -> bool:
        """True when the audit trail records this item, by its id or its exact source path, as purged."""
        return (source_id, _sha(stable_id)) in self.items or (source_id, _sha(rel_path)) in self.paths

    def matches_content(self, canonical_sha256: str | None) -> bool:
        """True when fetched content hashes (H1) to content the audit trail records as purged (never for the
        empty file), as :meth:`Suppressions.matches_content` judges the list's."""
        return (
            bool(canonical_sha256)
            and canonical_sha256 != _EMPTY_SHA256
            and _sha(str(canonical_sha256)) in self.canonical
        )


def audited_suppressions(state_dir: Path) -> AuditedSuppressions:
    """:class:`AuditedSuppressions` from the ``purge`` and ``purge-summary`` lines of the audit trail and the
    purge record (:func:`_purge_events`), so governance/ moved aside keeps them out (B13 round 30 C381); a
    trail that cannot be read adds none, a purge record that cannot be read raises."""
    items: set[tuple[str, str]] = set()
    paths: set[tuple[str, str]] = set()
    canonical: set[str] = set()
    for rec in _purge_events(state_dir):
        sid = rec.get("source_id")
        if rec.get("reason") == PurgeReason.UPSTREAM_DELETED.value:
            continue
        if rec.get("action") == "purge-summary" and isinstance(rec.get("canonical_sha256s"), list):
            canonical |= {h for h in rec["canonical_sha256s"] if isinstance(h, str)}
        if rec.get("action") != "purge":
            continue
        if not isinstance(sid, str):
            continue
        if isinstance(rec.get("stable_id_sha256"), str):
            items.add((sid, rec["stable_id_sha256"]))
        if isinstance(rec.get("path_sha256"), str):
            paths.add((sid, rec["path_sha256"]))
    return AuditedSuppressions(frozenset(items), frozenset(paths), frozenset(canonical))


AUDIT_TRAIL_LOST = "audit-trail-lost"
"""The audit line ``purge --accept-lost <at> --folder-lost`` writes first, to the new audit.jsonl and to
purge-record.json: the audit trail before it was lost with the governance folder, and no copy was left (B13
round 32 C606; ruling 63), so a new one-line trail never reads as the whole history."""

FOLDER_LOST_SAID = "records in the new audit trail and in purge-record.json that the old audit trail was lost"
""":data:`AUDIT_TRAIL_LOST`'s act, in the fix that names ``--folder-lost`` and in the act's output (C606)."""
TRAIL_LOST_HEAD = "agentsync's audit trail no longer holds purge lines purge-record.json keeps"
"""What :func:`audit_trail_lost` finds while governance/ is there (re-created by a later write): the lead of
the suppression list's and the queue's FAILs then, and of ``--accept-lost``'s refusal (C606's review)."""

SUPPRESSION_LOST_ACCEPTED = "suppression-lost-accepted"
"""The audit line of ``purge --accept-lost <at>``: the one act that clears a lost suppression no copy and no
run of its purge can put back (B13 round 30 C344, C401; ruling 33)."""


def _glob_fingerprints(sup: Suppressions) -> set[str]:
    """The selector fingerprint (:meth:`PurgeSelector.fingerprint`) of each source-path glob ``sup`` holds, as
    the purge that stored it recorded it in its ``purge-summary``; an entry no purge could have written (an
    empty glob, a source id that is not one: a hand edit) is skipped, never read as no globs or as a reason
    to judge nothing (B13 round 30 C383, C403; ruling 33)."""
    out: set[str] = set()
    for sid, glob in sup.globs:
        try:
            out.add(PurgeSelector(source_id=sid or None, path_glob=glob).fingerprint())
        except GovernanceError:
            continue
    return out


def _fingerprinted(rec: Mapping[str, Any]) -> bool:
    """Whether ``rec``'s ``purge-summary`` line holds its content fingerprints (``canonical_sha256s``), as
    every purge this build runs writes and :func:`audited_suppressions` keeps out; an older build's has none
    (B13 round 31 C537, C577)."""
    return isinstance(rec.get("canonical_sha256s"), list)


def _glob_lost(rec: Mapping[str, Any], held: set[str]) -> bool:
    """Whether ``rec`` is a path-glob purge whose own glob the list's ``held`` fingerprints lack."""
    fp = rec.get("selector_sha256")
    return rec.get("selector_kind") == "path-glob" and not (isinstance(fp, str) and fp in held)


def lost_suppressions(state_dir: Path, listed: Suppressions | None = None) -> list[dict[str, Any]]:
    """The audit trail's ``purge-summary`` records of each suppressing purge part of whose suppression the
    list (``listed``, read here when None) no longer holds: one of its items, its own source-path glob (by
    fingerprint, :func:`_glob_fingerprints`), or one of the content hashes its line records
    (``canonical_sha256s``; a line an older build wrote has none, and skips that test). The erased items'
    ids and paths are kept out from the audit trail (:func:`audited_suppressions`), but the list's glob
    guard, the content guard of a line with no ``canonical_sha256s``, and its path guard beyond each item's
    one recorded path (an older name, another letter case) are not, so the sync refuses until the list is
    put back (B13 round 29 C172; B13 round 30 C383, C403, C402; B13 round 31 C537's review). A later purge
    of the same selector clears a record only when it is verified and found content again (a record an older
    build wrote, with no ``canonical_sha256s``, only when it found that record's own items again); an empty
    or unverified run rebuilt nothing. A ``suppression-lost-accepted`` line clears the record it names, by
    its time and selector (:func:`accept_lost_suppression`; C401, C344; ruling 33). A purge record that cannot
    be read is judged past, from the audit trail alone, as :func:`lost_queued` does, so its FAIL and the
    loss's are named at once, never as a second stop once the record is fixed (B13 round 33 C768; ruling
    86)."""
    sup = load_suppressions(state_dir) if listed is None else listed
    have = {(sid, _sha(i)) for sid, i in sup.items}
    held_globs = _glob_fingerprints(sup)
    held_canonical = {_sha(h) for h in sup.canonical}
    out: list[dict[str, Any]] = []
    own: dict[int, set[tuple[object, object]]] = {}  # each lost record's items, as its purge lines name them
    group: list[dict[str, Any]] = []
    for rec in _queue_events(state_dir):  # past a record that cannot be read, from the trail (C768)
        action = rec.get("action")
        if action == "purge":
            group.append(rec)
            continue
        if action == SUPPRESSION_LOST_ACCEPTED:
            named = (rec.get("at_of"), rec.get("selector_sha256"))
            out = [r for r in out if (r.get("at"), r.get("selector_sha256")) != named]
            continue
        if action != "purge-summary":
            continue
        mine, group = [r for r in group if r.get("at") == rec.get("at")], []
        if rec.get("reason") == PurgeReason.UPSTREAM_DELETED.value:
            continue
        fp = rec.get("selector_sha256")
        found = {(r.get("source_id"), r.get("stable_id_sha256")) for r in mine}
        if rec.get("verified") is True and mine:  # run again and found its content: that is back on the list
            # an older record, whose hashes no line records, only when this run found its own items again
            out = [
                r
                for r in out
                if r.get("selector_sha256") != fp
                or not (isinstance(r.get("canonical_sha256s"), list) or own[id(r)] <= found)
            ]
        gone = [key for key in found if key not in have]
        hashes = rec.get("canonical_sha256s")
        unhashed = isinstance(hashes, list) and any(
            not isinstance(h, str) or h not in held_canonical for h in hashes
        )
        if gone or unhashed or _glob_lost(rec, held_globs):
            out.append(rec)
            own[id(rec)] = found
    return out


_READ_ONLY_BUILD: contextvars.ContextVar[dict[tuple[str, str], Any] | None] = contextvars.ContextVar(
    "agentsync_read_only_build", default=None
)
"""The lost-queue replay's results within one :func:`read_only_build`, by (what, state folder); None outside
one, where every call reads the disk."""


@contextlib.contextmanager
def read_only_build() -> Iterator[None]:
    """One read-only build (status, a report's doctor or NEXT read) in which :func:`lost_queued` and
    :func:`queue_lost` replay the purge record and the audit trail once per state folder, where status
    replayed them five times (B13 round 32 C644; ruling 65). Opened only around a build that writes nothing,
    never module-level: a sync writes state between its guard and its NEXT, and a test runs many commands
    in one process, so the cache is dropped when the build ends."""
    token = _READ_ONLY_BUILD.set({})
    try:
        yield
    finally:
        _READ_ONLY_BUILD.reset(token)


def _built_once(what: str, state_dir: Path, build: Callable[[], Any]) -> Any:
    """``build()``, or its result already got in this :func:`read_only_build` for ``state_dir``."""
    cache = _READ_ONLY_BUILD.get()
    if cache is None:
        return build()
    key = (what, str(expand(state_dir)))
    if key not in cache:
        cache[key] = build()
    return cache[key]


def lost_queued(
    state_dir: Path, queue: Sequence[QueuedPurge] | None = None, *, erased: bool = True
) -> list[dict[str, Any]]:
    """The audit trail's ``purge-enqueued`` records of purges queued and never done (no verified
    ``purge-summary`` of the selector, no ``purge-covered`` or ``purge-forgotten`` of it) that the purge queue
    (``queue``, read here when None) no longer holds: dropped unrun by a queue moved aside or rewritten (B13
    round 29 C172). An entry an older build queued is judged only when the queue file is gone, since that
    build took an entry a hand purge covered off the queue with no audit line. It replays the purge record's
    and the trail's lines, or the trail's alone when the record cannot be read (:func:`_queue_events`), so
    no reader (status, the report's count, a dry run's preview, a hand purge's ``purge-covered`` line) misses
    a lost purge behind the record's error (B13 round 31 C539 and its review; ruling 46). A lost stable-id
    record whose line keeps its id's hash is done, as the queue's own 0-item run would have dropped it, when
    a later verified purge erased that item and the manifest, read without a write, neither names nor
    rebuilds its id (:func:`_erased_since`, :func:`_erased_and_gone`; B13 round 31 C561; ruling 46): judged
    on each read, never written, so the item coming back opens it again with its id rebuilt. ``erased``
    False leaves it lost, for :func:`_lost_covered`, whose line closes it for good. Read once per
    :func:`read_only_build` with the queue on disk (C644)."""
    if queue is None and erased:
        return list(_built_once("lost_queued", state_dir, lambda: _lost_queued(state_dir, None, erased=True)))
    return _lost_queued(state_dir, queue, erased=erased)


def _lost_queued(
    state_dir: Path, queue: Sequence[QueuedPurge] | None, *, erased: bool
) -> list[dict[str, Any]]:
    """:func:`lost_queued`, read from the disk."""
    pend = pending_purges(state_dir) if queue is None else queue
    have = {(q.selector.fingerprint(), q.reason.value) for q in pend}
    gone_file = not os.path.lexists(_queue_file(state_dir))
    open_: dict[tuple[object, object], dict[str, Any]] = {}
    gone: set[tuple[object, object]] = set()  # open records whose item a later verified purge erased
    group: list[dict[str, Any]] = []
    for rec in _queue_events(state_dir):
        action, fp = rec.get("action"), rec.get("selector_sha256")
        if action == "purge":
            group.append(rec)
        elif action == "purge-enqueued":
            open_[(fp, rec.get("reason"))] = rec
            gone.discard((fp, rec.get("reason")))
        elif action == "purge-summary":
            mine, group = [r for r in group if r.get("at") == rec.get("at")], []
            if rec.get("verified") is not True:
                continue
            # only the reasons the purge did, as _covers judges it: an upstream-deleted run of a selector
            # leaves its erasure, label or DLP entry queued, and so open here (C172's review)
            upstream = rec.get("reason") == PurgeReason.UPSTREAM_DELETED.value
            open_ = {
                k: v
                for k, v in open_.items()
                if k[0] != fp or (upstream and k[1] != PurgeReason.UPSTREAM_DELETED.value)
            }
            gone |= {k for k, v in open_.items() if _erased_since(v, rec, mine)}
        elif action in ("purge-covered", "purge-forgotten"):
            open_.pop((fp, rec.get("reason")), None)
    lost = {
        key: rec
        for key, rec in open_.items()
        if key not in have and (gone_file or rec.get("dequeue_audited") is True)
    }
    done = _erased_and_gone(state_dir, [rec for key, rec in lost.items() if key in gone]) if erased else set()
    return [rec for rec in lost.values() if id(rec) not in done]


def _id_sha256s(rec: Mapping[str, Any]) -> set[str]:
    """The sha256 of a stable-id ``purge-enqueued`` record's id and of each alias it stored
    (:func:`_id_hashes`); empty for a line an older build wrote, or one of no source, which no erasure
    closes."""
    sid, h, aliases = rec.get("source_id"), rec.get("stable_id_sha256"), rec.get("alias_sha256s")
    if not (isinstance(sid, str) and sid and isinstance(h, str)):
        return set()
    return {h, *(a for a in aliases if isinstance(a, str))} if isinstance(aliases, list) else {h}


def _erased_since(
    rec: Mapping[str, Any], summary: Mapping[str, Any], purged: Sequence[Mapping[str, Any]]
) -> bool:
    """Whether the verified purge of ``summary`` (its ``purge`` lines ``purged``) erased the item an open
    stable-id record names: one of its lines has the record's source and the hash of its id or of an alias,
    and the purge was narrowed to that source or none, as :func:`_covers` judges a queued entry. Any reason:
    the queue's own run of the entry then finds nothing and drops it (B13 round 31 C561; ruling 46). A
    summary an older build wrote names no source, so it erases nothing here."""
    hashes = _id_sha256s(rec)
    sid = rec.get("source_id")
    if not hashes or "source_id" not in summary or summary.get("source_id") not in (None, sid):
        return False
    return any(r.get("source_id") == sid and r.get("stable_id_sha256") in hashes for r in purged)


def _erased_and_gone(state_dir: Path, recs: Sequence[Mapping[str, Any]]) -> set[int]:
    """The ``id()`` of each record of ``recs`` (lost, its item erased by a later verified purge:
    :func:`_erased_since`) that did not come back: the state folder's manifest, read by
    :func:`manifest.open_read_only`, which writes nothing, has no item, tombstone or alias of its source
    whose id hashes to its id's or an alias's hash, and rebuilds no id of it (:func:`_rebuilt_ids`). Such a
    record is what the queue's own run would have done and dropped, and nothing holds its id to redo it by
    (B13 round 31 C561; ruling 46). A manifest lost, not there or that cannot be read closes none."""
    if not recs:
        return set()
    db = expand(state_dir) / "manifest.sqlite"
    ids = _read_manifest_ids(db, whole=True)
    if ids is None:
        return set()
    held = {(s, _sha(i)) for s, i in ids}
    rebuilt = _rebuilt_ids(db, recs, ids)
    return {
        id(r)
        for n, r in enumerate(recs)
        if n not in rebuilt and not any((r.get("source_id"), h) in held for h in _id_sha256s(r))
    }


def _queue_events(state_dir: Path) -> list[dict[str, Any]]:
    """:func:`_purge_events`, or the audit trail's lines alone when the purge record cannot be read (its own
    governance.suppressed FAIL says why), for :func:`lost_queued` (B13 round 31 C539's review) and
    :func:`lost_suppressions` (B13 round 33 C768)."""
    try:
        return _purge_events(state_dir)
    except (AgentSyncError, OSError):
        return _audit_events(state_dir)


def _lost_entry(rec: Mapping[str, Any]) -> str:
    """A lost queued purge as its ``purge-enqueued`` line names it, its selector by kind and source only (the
    line keeps the selector's hash, never its text): ``the erasure-request purge at <iso>, a stable-id
    selector of source contoso`` (B13 round 30 C312; ruling 35), never the bare reason before the time, which
    read an operator purge as a person (B13 round 31 C511)."""
    sid = rec.get("source_id")
    of = f"source {sid}" if isinstance(sid, str) and sid else "every source"
    return f"the {rec.get('reason')} purge at {rec.get('at')}, a {rec.get('selector_kind')} selector of {of}"


def _manifest_ids(db: Path) -> set[tuple[str, str]]:
    """Every (source id, stable id) the manifest at ``db`` names: its items, its tombstones and both ids of
    each ``item_aliases`` row, read by :func:`manifest.open_read_only`, which creates no -wal or -shm beside
    a manifest this account cannot write (B13 round 20 X78); empty when it is not there, is lost or cannot be
    read so, which rebuilds no id, never a wrong one."""
    return _read_manifest_ids(db, whole=False) or set()


def _read_manifest_ids(db: Path, *, whole: bool) -> set[tuple[str, str]] | None:
    """:func:`_manifest_ids`, or None when the manifest is not there, is lost or cannot be read so; with
    ``whole``, None too when its items or tombstones table cannot be read, or an ``item_aliases`` table that
    is there cannot be read, since what says an id is gone must have been read (:func:`_erased_and_gone`;
    B13 round 31 C561): a failed alias read read as no aliases and closed a lost purge whose id only an
    alias still names (B13 round 32 C667; ruling 70). A manifest older than item_aliases, with no such
    table, reads as having no aliases; without ``whole`` every table is read as far as it goes, so the
    rebuilt redo keeps the items' and tombstones' ids."""
    with contextlib.suppress(sqlite3.Error, OSError):
        conn = open_read_only(db, 0.5)
        if conn is None:
            return None
        try:
            out: set[tuple[str, str]] = set()
            aliased = True
            if whole:  # an absent table apart from one that fails to read (C667)
                try:
                    row = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_aliases'"
                    ).fetchone()
                except sqlite3.Error:
                    return None
                aliased = row is not None
            for sql in (
                "SELECT source_id, stable_id FROM items",
                "SELECT source_id, stable_id FROM tombstones",
                "SELECT source_id, alias_id FROM item_aliases",
                "SELECT source_id, stable_id FROM item_aliases",
            ):
                if not aliased and "item_aliases" in sql:
                    continue  # a manifest older than item_aliases: no aliases
                try:
                    out |= {(str(a), str(b)) for a, b in conn.execute(sql).fetchall() if a and b}
                except sqlite3.Error:
                    if whole:  # the table is there but did not read: nothing says the id is gone
                        return None
            return out
        finally:
            conn.close()
    return None


def _rebuilt_ids(
    db: Path, recs: Sequence[Mapping[str, Any]], read: Iterable[tuple[str, str]] | None = None
) -> dict[int, str]:
    """For each lost stable-id ``purge-enqueued`` record of ``recs`` (by index), the stable id whose
    selector fingerprint is the one it keeps, found among the manifest's ids of its source (aliases and
    tombstones too): the selector rebuilt by fingerprint, so its text never enters the audit trail (B13
    round 30 C370, C312; ruling 35). Each id is fingerprinted once per record source (None: every source),
    the first in sorted order kept for each fingerprint, so 300 lost records over 20,000 ids is no 300 scans
    of them (B13 round 31 C538). Nothing outlives the call: after a purge, the next one reads the manifest
    again. ``read`` is the manifest's ids when the caller already read them (:func:`_erased_and_gone`)."""
    want = {
        n: (r.get("source_id"), r.get("selector_sha256"))
        for n, r in enumerate(recs)
        if r.get("selector_kind") == "stable-id"
    }
    if not want:
        return {}
    ids = sorted(_manifest_ids(db) if read is None else read)
    tables: dict[str | None, dict[str, str]] = {}

    def table(source: str | None) -> dict[str, str]:
        # the fingerprint hashes the source too, so a table per record source, never one over every source
        if source not in tables:
            found: dict[str, str] = {}
            for s, i in ids:
                if source not in (None, s):
                    continue
                with contextlib.suppress(GovernanceError):  # an invalid source: every one raises, none found
                    found.setdefault(PurgeSelector(source_id=source, stable_id=i).fingerprint(), i)
            tables[source] = found
        return tables[source]

    out: dict[int, str] = {}
    for n, (src, fp) in want.items():
        source = src if isinstance(src, str) and src else None
        if isinstance(fp, str) and (hit := table(source).get(fp)) is not None:
            out[n] = hit
    return out


def _redo_command(rec: Mapping[str, Any], selector: str) -> str:
    """The by-hand purge of a lost queued record, runnable but for a ``<...>`` the person fills in."""
    sid = rec.get("source_id")
    src = f" --source {sid}" if isinstance(sid, str) and sid else ""
    return f"{AGENTSYNC_BIN} purge {selector}{src} --reason {rec.get('reason')}"


def _redo_words(rec: Mapping[str, Any], stable_id: str | None) -> str:
    """How a lost queued record is redone, after "for the <reason> purge at <iso>: " (B13 round 30 C370, C312;
    ruling 35; B13 round 31 C511): the exact command when its id was rebuilt from the manifest; else where
    the id is, and that a purge by path or docs glob clears it only when it erases that id; for a glob, that
    only the same kind and source clears it, from the person's own records."""
    kind = rec.get("selector_kind")
    if stable_id is not None:
        return f"`{_redo_command(rec, shlex.quote(f'id={stable_id}'))}`"
    if kind == "stable-id":
        sid = rec.get("source_id")
        under = f"mirror/{sid}/" if isinstance(sid, str) and sid else "mirror/"
        return (
            "no manifest row names its id, which is the `stable_id:` line of the page's front matter in the "
            f"docs repo's history under {under} while no purge has erased the page; "
            f"`{_redo_command(rec, 'id=<that id>')}`: a `path=` or `docs=` purge clears it only when it "
            "erases that id"
        )
    prefix = "path" if kind == "path-glob" else "docs"
    return (
        f"agentsync keeps only its selector's hash, so the glob comes from the person's own records: "
        f"`{_redo_command(rec, f'{prefix}=<glob>')}`, as only a purge of the same kind and source clears it"
    )


def _redo_all(state_dir: Path, recs: Sequence[Mapping[str, Any]]) -> list[str]:
    """:func:`_redo_words` of each record of ``recs``, the ids rebuilt from the state folder's manifest."""
    ids = _rebuilt_ids(expand(state_dir) / "manifest.sqlite", recs)
    return [_redo_words(r, ids.get(n)) for n, r in enumerate(recs)]


def _summary_closes(summary_reason: object, rec_reason: object) -> bool:
    """Whether a verified ``purge-summary`` of a selector closes its queued record of ``rec_reason`` in the
    replay (:func:`lost_queued`): every reason, but an upstream-deleted run only an upstream-deleted one."""
    upstream = PurgeReason.UPSTREAM_DELETED.value
    return summary_reason != upstream or rec_reason == upstream


def lost_cleared_by(
    selector: PurgeSelector, report: PurgeReport, lost: Sequence[Mapping[str, Any]]
) -> list[bool]:
    """For each lost queued record of ``lost``, whether the verified purge of ``selector`` (``report``, or a
    dry run's) clears it: its summary, when the selector is the record's own, or its items, when it erased
    the record's stable id by its source (:func:`_lost_covered`), each by the replay's reason rule."""
    own = selector.fingerprint()
    erased = _erased_fingerprints(selector, report)
    return [
        _summary_closes(report.reason.value, r.get("reason"))
        and (r.get("selector_sha256") == own or r.get("selector_sha256") in erased)
        for r in lost
    ]


def lost_queue_preview(state_dir: Path, selector: PurgeSelector, report: PurgeReport) -> list[str]:
    """What ``purge <selector> --dry-run`` says of each lost queued purge (:func:`lost_queued`): whether
    this purge clears it (:func:`lost_cleared_by`) and, when not, how it is redone, so the person checks a
    guess before running it (B13 round 30 C312; ruling 35). Empty when nothing is lost, or the trail cannot
    be read (its own FAIL says why)."""
    try:
        lost = lost_queued(state_dir)
    except (AgentSyncError, OSError):
        return []
    clears = lost_cleared_by(selector, report, lost)
    erased = _erased_fingerprints(selector, report)

    def said(rec: Mapping[str, Any], cleared: bool, how: str) -> str:
        if cleared:
            return "this purge clears it"
        if _id_sha256s(rec) and rec.get("selector_sha256") in erased:
            # an upstream-deleted purge erasing the item of a lost purge of another reason: the replay
            # closes it while the item stays gone (_erased_since), never for good (B13 round 32 C649)
            return f"{LOST_CLEARED_WHILE_GONE}: {how}"
        return f"this purge does not clear it; {how}"

    return [
        f"{_lost_entry(r)}: {said(r, c, w)}"
        for r, c, w in zip(lost, clears, _redo_all(state_dir, lost), strict=True)
    ]


LOST_CLEARED_WHILE_GONE = (
    "this purge clears it only while the item stays gone, as an upstream-deleted purge keeps nothing out: a "
    "sync that lists the file again publishes the page and the lost purge comes back; to keep the page out, "
    "run its own reason"
)
""":func:`lost_queue_preview`'s words for a lost purge by id, this build's, whose item a hand purge of reason
``upstream-deleted`` erases while its own reason is another: the replay closes it on each read while the
manifest names nothing of it (:func:`_erased_and_gone`), and records nothing, so the preview said "does not
clear it" of a purge that does (B13 round 32 C649; ruling 70: the words, never the clearing code)."""


def lost_queue_count_line(state_dir: Path) -> str | None:
    """What ``purge --queue --dry-run`` says after its summary when the queue file lost a purge the audit
    trail records (:func:`lost_queued`), naming each; None when none is lost, or the trail cannot be read
    (B13 round 30 C312; ruling 35)."""
    try:
        lost = lost_queued(state_dir)
    except (AgentSyncError, OSError):
        return None
    if not lost:
        return None
    verb = "is" if len(lost) == 1 else "are"
    return (
        f"{plural(len(lost), 'purge')} recorded in the audit trail {verb} not in the queue file "
        f"({'; '.join(_lost_entry(r) for r in lost)}; see status's governance.purge_queue line)"
    )


def _erased_fingerprints(selector: PurgeSelector, report: PurgeReport) -> set[str]:
    """The stable-id selector fingerprint of each (source, id) the purge of ``selector`` (``report``) erased,
    as a queued entry of that item with its source keeps it (:func:`_covers` names an item by source and
    id). A purge narrowed to another source erases none: a docs glob matches before the source, so ``purge
    docs=mirror/<s>/... --source <other>`` lists the page's item under ``s`` though it targets the matched
    page only, and :func:`_covers` refuses it for a queued entry so (B13 round 30 C370's review)."""
    out: set[str] = set()
    for s, i in report.items:
        if selector.source_id not in (None, s):
            continue
        with contextlib.suppress(GovernanceError):
            out.add(PurgeSelector(source_id=s, stable_id=i).fingerprint())
    return out


def _lost_covered(
    state_dir: Path,
    selector: PurgeSelector,
    report: PurgeReport,
    queue: Sequence[QueuedPurge],
    now: datetime | None = None,
) -> list[dict[str, object]]:
    """The ``purge-covered`` line of each lost queued record (:func:`lost_queued` against ``queue``, the
    queue as the purge found it) the verified purge of ``selector`` erased the stable id of, by the replay's
    reason rule: a hand purge by path or docs glob of the item a lost id entry named does what it asked,
    and needs no id in the audit trail (B13 round 30 C370; ruling 35). Its own selector's record its summary
    closes."""
    own = selector.fingerprint()
    erased = _erased_fingerprints(selector, report)
    return [
        {
            "action": "purge-covered",
            "at": _iso(_now(now)),
            "covered_by_sha256": own,
            "reason": r.get("reason"),
            "selector_sha256": r.get("selector_sha256"),
        }
        for r in lost_queued(state_dir, queue, erased=False)
        if r.get("selector_sha256") != own
        and r.get("selector_sha256") in erased
        and _summary_closes(report.reason.value, r.get("reason"))
    ]


def _id_hashes(selector: PurgeSelector, aliases: Iterable[str]) -> dict[str, object]:
    """What a stable-id ``purge-enqueued`` line keeps of its item beside the selector's fingerprint: the
    sha256 of its id and of each stored alias, the hashes a ``purge`` line keeps, never the ids, so the
    replay finds a later purge that erased the item (:func:`_erased_since`; B13 round 31 C561; ruling 46).
    Nothing for a glob."""
    if not selector.stable_id:
        return {}
    return {"stable_id_sha256": _sha(selector.stable_id), "alias_sha256s": sorted({_sha(a) for a in aliases})}


def _reopen_lines(
    selector: PurgeSelector, report: PurgeReport, stay: Iterable[QueuedPurge]
) -> list[dict[str, object]]:
    """A ``purge-enqueued`` line for each entry of ``stay`` (still on the queue after the verified purge of
    ``selector``) of the same selector that its summary closed in the replay: a 0-item run of a queued id,
    or a run of one reason beside another's entry, left it queued while the trail read it done, so a later
    loss of the queue went unrefused (B13 round 30 C350; ruling 35). It copies the entry's time, reason,
    kind and source, never its selector's text."""
    own = selector.fingerprint()
    return [
        {
            "action": "purge-enqueued",
            "at": e.enqueued_at,
            "reason": e.reason.value,
            "selector_kind": e.selector.kind(),
            "selector_sha256": own,
            "source_id": e.selector.source_id,
            "dequeue_audited": True,
            "reopened_by": "purge-summary",
            **_id_hashes(e.selector, e.aliases),
        }
        for e in stay
        if e.selector.fingerprint() == own and _summary_closes(report.reason.value, e.reason.value)
    ]


def _when(recs: Sequence[Mapping[str, Any]]) -> str:
    """Each record's purge by its reason and time, as the person finds it in their own records: ``the
    erasure-request purge at <iso>; ...``, the reason an adjective of the purge, so ``operator`` never reads
    as a person (B13 round 31 C511; ruling 47)."""
    return "; ".join(f"the {r.get('reason')} purge at {r.get('at')}" for r in recs)


def governance_lost(state_dir: Path, gov: GovernanceConfig | None = None) -> GovernanceLostError | None:
    """The suppression list's or the purge queue's :class:`GovernanceLostError`, the first; None when
    neither lost a purge the audit trail records, or either cannot be read (its own FAIL says why). The
    commands' guard: None too over a purge record this account cannot open, so the sync stops on that record
    in its own refused kind, with the chmod that fixes it, never as the person's lost list (B13 round 31
    C539's review); status's governance.purge_queue line reads :func:`queue_lost` itself. ``gov``:
    sources.toml's ``[governance]``, whose hold :func:`queue_lost` counts (B13 round 33 C701)."""
    try:
        recorded_purges(state_dir)
    except GovernanceError as exc:
        if type(exc) is GovernanceError:  # refused open: no Unread kind, its cause the PermissionError
            return None
    return suppressions_lost(state_dir) or queue_lost(state_dir, gov)


def suppressions_lost(state_dir: Path) -> GovernanceLostError | None:
    """The suppression list's :class:`GovernanceLostError` (:func:`lost_suppressions`), or None."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    with contextlib.suppress(Exception):
        sup = load_suppressions(state_dir)
        lost = lost_suppressions(state_dir, sup)
        if lost:
            path = _suppress_file(state_dir)
            held = _glob_fingerprints(sup)
            globbed = any(_glob_lost(r, held) for r in lost)  # a glob the list still holds keeps its guard
            unhashed = any(not _fingerprinted(r) for r in lost)  # the trail keeps a hashed one's copy out
            # what is really lost, as the fix says it: the path guard always, the hashes only of a purge whose
            # line holds none and the glob only when lost, never "the purged content's hashes" of a purge the
            # trail fingerprints, whose copy stays out (B13 round 32 C641; ruling 64)
            what = SUPPRESSED_PATH_GUARD
            if unhashed:
                what += ", the content hashes of a purge whose summary line holds none (an older build's)"
            if globbed:
                what += ", and a source-path glob"
            folder = audit_trail_lost(state_dir)  # by content, the folder there again too (C606's review)
            put_back = f"the person puts {doctor._shell_path(path)} back from a copy they trust"
            lead = ""
            if folder:  # the audit trail lost it: purge-record.json keeps it (C606; ruling 63)
                if governance_gone(state_dir):
                    folder_lead, put_back = _folder_gone_words(state_dir)
                    lead = f"{folder_lead}: "
                else:
                    lead = f"{TRAIL_LOST_HEAD}: "
            # each record credits what keeps it, the first --folder-lost's line bringing none back (ruling 79)
            in_trail, only = split_by_trail(state_dir, lost)
            lists = []
            if in_trail:
                lists.append(
                    f"what {plural(len(in_trail), 'purge')} the audit trail records suppressed "
                    f"({_when(in_trail)})"
                )
            if only:
                lists.append(
                    f"what {plural(len(only), 'purge')} suppressed, kept by purge-record.json ({_when(only)})"
                )
            path_kept = accept_kept(record=bool(only), trail=bool(in_trail))[0]
            detail = (
                f"{lead}{path} no longer lists {' and '.join(lists)}: the sync keeps the erased items out by "
                f"their id and by {path_kept}, but cannot rebuild {what}"
            )
            words = accept_lost_words(
                glob=globbed, unhashed=unhashed, folder=folder, record=bool(only), trail=bool(in_trail)
            )
            fix = (
                f"{put_back}; or, with no copy, {words}; a purge run again by hand clears its record only "
                "when it finds the content again, and the next sync refuses until then"
            )
            return GovernanceLostError(
                path, "the suppression list", detail, fix, record_only=bool(only) and not in_trail
            )
    return None


def queue_lost(state_dir: Path, gov: GovernanceConfig | None = None) -> GovernanceLostError | None:
    """:func:`_queue_lost`, once per :func:`read_only_build` (C644) and hold state: sources.toml's hold
    changes its words, so a call with it and one without never share an answer (B13 round 34 C842)."""
    # gov.hold is the one field of gov that reaches the words (config_holds); another that does grows the key
    what = "queue_lost, held" if gov is not None and gov.hold else "queue_lost"
    found = _built_once(what, state_dir, lambda: _queue_lost(state_dir, gov))
    return cast("GovernanceLostError | None", found)


def governance_or_none(config_path: Path) -> GovernanceConfig | None:
    """:func:`load_governance`, or None for a ``[governance]`` it cannot read, whatever it raises, for words
    alone: the guard that asks for a lost list's fix stops on the loss whatever sources.toml says (B13 round
    33 C701)."""
    try:
        return load_governance(config_path)
    except Exception:  # whatever it raises (a remote prefix that does not parse is a ConfigError since B13
        # round 37 C1261): never lifts the guard around it
        return None


def _lost_queue_holds(
    state_dir: Path, gone: Sequence[Mapping[str, Any]], gov: GovernanceConfig | None
) -> tuple[list[Hold], list[Hold]]:
    """The holds in force, sources.toml's (``gov``) and the hold record's among them, that refuse a hand run
    of a lost queued purge of ``gone``, as ``(known, conditional)``. ``known`` holds those that refuse it
    whatever it resolves to: a sourced record's source's, and for a sourceless one the hold on all and
    sources.toml's. ``conditional`` holds every other hold in force when a record is sourceless: :func:`purge`
    judges by the sources its plan resolves to (``affected_sources or None``), so such a hold refuses it only
    if it reaches that hold's source or finds nothing, and is never dropped, or a 0-match purge would meet a
    refusal no line named (B13 round 34 C874, C840; ruling 92). Each read stands alone: a hold record that
    cannot be read keeps the hold list's holds and the trail's, as status does, and a hold list that cannot be
    read names none of its own; its FAIL says why, and the purge's refusal does (B13 round 33 C701; ruling
    86). A sourceless stable-id record whose id the manifest resolves, read-only, promotes a hold on that
    source to ``known`` (:func:`_lost_id_sources`, B13 round 35 C980): its purge reaches that source, so the
    release is really needed. Nothing is dropped: the id can sit in another source's history too (gap I91),
    so every other hold stays conditional."""
    listed: tuple[Hold, ...] = ()
    with contextlib.suppress(AgentSyncError, OSError):
        listed = state_holds(state_dir)
    kept: Sequence[Hold] = ()
    try:
        kept = lost_holds(state_dir, listed)
    except (AgentSyncError, OSError):
        with contextlib.suppress(AgentSyncError, OSError):
            kept = audit_lost_holds(state_dir, listed)
    holds = (*(config_holds(gov) if gov is not None else ()), *listed, *kept)
    resolved = _lost_id_sources(state_dir, gone)
    known: list[Hold] = []
    sourceless = False
    for n, rec in enumerate(gone):
        sid = rec.get("source_id")
        sourced = isinstance(sid, str) and bool(sid)
        if not sourced:
            sourceless = True  # resolved or not: every other hold stays conditional (C980, gap I91)
        for hold in blocking_holds(holds, [str(sid)] if sourced else resolved.get(n, [])):
            if hold not in known:
                known.append(hold)
    conditional: list[Hold] = []
    if sourceless:
        for hold in holds:
            if hold not in known and hold not in conditional:
                conditional.append(hold)
    return known, conditional


def _lost_id_sources(state_dir: Path, gone: Sequence[Mapping[str, Any]]) -> dict[int, list[str]]:
    """For each sourceless stable-id record of ``gone`` (by index) whose id :func:`_rebuilt_ids` rebuilds,
    the sources its purge reaches as :func:`held_purges` reads them: the manifest's live rows and aliases for
    that id, through one read-only open that never migrates (:func:`_resolve_manifest_ro`, ruling 36). Any
    error gives ``{}``, so the words stay conditional, never a lifted guard (B13 round 35 C980)."""
    index = [
        n for n, r in enumerate(gone) if not r.get("source_id") and r.get("selector_kind") == "stable-id"
    ]
    if not index:
        return {}
    recs = [gone[n] for n in index]
    db = expand(state_dir) / "manifest.sqlite"
    out: dict[int, list[str]] = {}
    conn: sqlite3.Connection | None = None
    try:
        ids = _rebuilt_ids(db, recs)
        if not ids:
            return {}
        conn = open_read_only(db, 0.5)
        if conn is None:
            return {}
        conn.row_factory = sqlite3.Row
        for k, stable in ids.items():
            mt = _resolve_manifest_ro(conn, PurgeSelector(stable_id=stable), set())
            out[index[k]] = sorted({s for s, _i, _r, d in mt.items if not d} | {s for s, _ in mt.aliases})
    except (AgentSyncError, sqlite3.Error, OSError):
        return {}
    finally:
        if conn is not None:
            conn.close()
    return out


def _hold_count(holds: Iterable[Hold]) -> int:
    """How many holds :func:`_named_holds` names: one per scope, and one for sources.toml's."""
    holds = list(holds)
    return len({h.scope for h in holds if h.origin != "config"}) + any(h.origin == "config" for h in holds)


def _queue_lost(state_dir: Path, gov: GovernanceConfig | None = None) -> GovernanceLostError | None:
    """The purge queue's :class:`GovernanceLostError` (:func:`lost_queued`), or None. A purge record that
    cannot be read (its own governance.suppressed FAIL says why) is judged past, from the audit trail alone
    (:func:`lost_queued`), so a queued purge the queue lost is never hidden behind the record's error (B13
    round 31 C539; ruling 46); a sync over that record still stops on the record's own error first
    (:func:`governance_damaged`, :func:`governance_lost`). With no copy the hand purge is the only way past
    the refusing sync, and a hold refuses it, so a hold known to cover a lost purge (its source's, the hold
    on all, sources.toml's) puts the records owner's release before it, worded as their decision: setting the
    hold again keeps every purge it covers refused (B13 round 33 C701; ruling 86; round 35 C973). A sourceless
    purge's other holds are named with a --dry-run before any release, since one refuses it only if it
    reaches that hold's source or finds nothing (B13 round 34 C874; ruling 92), but a hold on the source a
    sourceless id resolves to is known (B13 round 35 C980)."""
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    with contextlib.suppress(Exception):
        gone = lost_queued(state_dir)
        if gone:
            path = _queue_file(state_dir)
            put_back = f"the person puts {doctor._shell_path(path)} back from a copy they trust"
            lead = ""
            if audit_trail_lost(state_dir):  # the audit trail went with the folder (C601, C618; ruling 63)
                if governance_gone(state_dir):
                    folder_lead, put_back = _folder_gone_words(state_dir)
                    lead = f"{folder_lead}: "
                else:  # a later write re-created the folder: by content (C606's review)
                    lead = f"{TRAIL_LOST_HEAD}: "
            # each record credits what keeps it, the first --folder-lost's line bringing none back (ruling 79)
            held, only = split_by_trail(state_dir, gone)
            in_trail, in_record = ("; ".join(_lost_entry(r) for r in part) for part in (held, only))
            if lead and not held:
                detail = (
                    f"{lead}purge-record.json keeps {plural(len(only), 'purge')} as queued and not done "
                    f"({in_record})"
                )
            else:
                holds = []
                if held:
                    holds.append(
                        f"{plural(len(held), 'purge')} the audit trail records as queued and not done "
                        f"({in_trail})"
                    )
                if only:
                    holds.append(
                        f"{plural(len(only), 'purge')} that purge-record.json keeps as queued and not done "
                        f"({in_record})"
                    )
                detail = f"{lead}{path} no longer holds {' and '.join(holds)}"
            # each by its reason and time, the id rebuilt from the manifest by fingerprint (C370, C312)
            redo = zip(gone, _redo_all(state_dir, gone), strict=True)
            ways = "; ".join(f"for the {r.get('reason')} purge at {r.get('at')}: {w}" for r, w in redo)
            blocked, maybe = _lost_queue_holds(state_dir, gone, gov)
            again = "setting it again" if _hold_count(blocked) == 1 else "setting any of them again"  # C841
            release = (
                f"once the records owner decides to release {_named_holds(blocked)} "
                f"({_release_how(blocked)}; {again} keeps every purge it covers refused), "
                if blocked
                else ""
            )
            if maybe:  # a sourceless record: a hold on another source refuses only what reaches it (C874)
                refuses = (
                    "refuses only if it reaches that source"
                    if _hold_count(maybe) == 1
                    else "each refuse only if it reaches that hold's source"
                )
                release += (
                    f"after a --dry-run of each purge, which {_named_holds(maybe)} {refuses}"
                    " or finds nothing, and then only the records owner's decision lets it run, "
                )
            fix = (
                f"{put_back}; or, with no copy, {release}runs each purge by hand before the next sync, which "
                f"refuses until then ({ways})"
            )
            return GovernanceLostError(
                path,
                "the purge queue",
                detail,
                fix,
                record_only=bool(only) and not held,
                kept_hold=any(h.origin in ("config", "state") for h in blocked),  # C967, ruling 104
            )
    return None


def _add_suppressions(
    state_dir: Path,
    items: Iterable[tuple[str, str]],
    globs: Iterable[tuple[str, str]],
    *,
    paths: Iterable[tuple[str, str]] = (),
    canonical: Iterable[str] = (),
) -> None:
    cur = load_suppressions(state_dir)
    all_items = sorted(cur.items | set(items))
    all_globs = sorted(set(cur.globs) | set(globs))
    all_paths = sorted(cur.paths | {(sid, _path_key(rel)) for sid, rel in paths if rel})
    all_canonical = sorted(cur.canonical | {h for h in canonical if h and h != _EMPTY_SHA256})
    _atomic_write_json(
        _suppress_file(state_dir),
        {
            "canonical": all_canonical,
            "globs": [list(g) for g in all_globs],
            "items": [list(i) for i in all_items],
            "paths": [list(x) for x in all_paths],
        },
    )


def suppress_items(state_dir: Path, items: Iterable[tuple[str, str]]) -> None:
    """Add ``(source_id, stable_id)`` pairs to the suppression list (content the cycle found to be purged)."""
    _add_suppressions(state_dir, items, ())


@dataclass(frozen=True, slots=True)
class QueuedPurge:
    """One pending purge request.

    ``aliases`` are the item's retired ids when it was queued (its ``item_aliases`` rows), kept beside the
    selector so a purge run after the manifest that linked them was replaced still finds the pages history
    keeps under an older id (B13 round 28 I93, I109).  ``found_nothing`` records that the queue's run found
    nothing its id reaches (:func:`run_purge_queue`), so status says why it stays queued without reading
    history; it is no part of the request, so an entry compares equal with or without it."""

    selector: PurgeSelector
    reason: PurgeReason
    enqueued_at: str
    aliases: tuple[str, ...] = ()
    found_nothing: bool = field(default=False, compare=False)


def _queue_file(state_dir: Path) -> Path:
    return governance_dir(state_dir) / "purge-queue.json"


def pending_purges(state_dir: Path) -> list[QueuedPurge]:
    """Queued purges, oldest first. One of the wrong shape is GovernanceDamagedError, never a traceback (B13
    round 28 I90).  ``aliases`` and ``found_nothing`` sit beside ``selector``, never in it, and are read with
    a default: an older build runs ``PurgeSelector(**selector)`` and drops them when it rewrites the queue,
    which is today's behavior again (B13 round 28 I93, I109)."""
    path = _queue_file(state_dir)
    data = _read_json(path, {"queue": []}, "the purge queue")
    # an object with no "queue" is an empty queue: reading too few purges erases nothing (the hold list, whose
    # reading too few holds would, stays strict)
    entries = data.get("queue", []) if isinstance(data, dict) else ([] if data == [] else None)
    if not isinstance(entries, list):
        raise GovernanceDamagedError(path, "the purge queue", 'it is not an object with a "queue" list')
    out: list[QueuedPurge] = []
    for q in entries:
        try:
            selector = PurgeSelector(**q["selector"])  # a q that is no object raises TypeError here
            aliases = q.get("aliases", [])
            found_nothing = q.get("found_nothing", False)
            if not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
                raise TypeError("aliases is not a list of ids")
            if not isinstance(found_nothing, bool):
                raise TypeError("found_nothing is not true or false")
            out.append(
                QueuedPurge(
                    selector,
                    PurgeReason(q["reason"]),
                    str(q["enqueued_at"]),
                    tuple(aliases),
                    found_nothing,
                )
            )
        except (TypeError, KeyError, ValueError, GovernanceError):
            raise GovernanceDamagedError(
                path, "the purge queue", f"an entry is not a queued purge: {q!r}"[:200]
            ) from None
    return out


def _queue_entry(q: QueuedPurge) -> dict[str, object]:
    """One queue entry as written: ``aliases`` and ``found_nothing`` only when set, beside the selector."""
    out: dict[str, object] = {
        "selector": q.selector.to_json(),
        "reason": q.reason.value,
        "enqueued_at": q.enqueued_at,
    }
    if q.aliases:
        out["aliases"] = list(q.aliases)
    if q.found_nothing:
        out["found_nothing"] = True
    return out


def _write_queue(state_dir: Path, queue: Sequence[QueuedPurge]) -> None:
    _atomic_write_json(_queue_file(state_dir), {"queue": [_queue_entry(q) for q in queue]})


def enqueue_purge(
    state_dir: Path,
    selector: PurgeSelector,
    reason: PurgeReason,
    *,
    aliases: Iterable[str] = (),
    now: datetime | None = None,
) -> bool:
    """Queue a purge (confirmed upstream deletion past the breaker, label escalation, DLP, erasure); False if
    an identical request is already queued.  ``aliases`` are the item's retired ids (the manifest's
    ``item_aliases`` rows whose current id is the queued one), stored beside the selector, never a path: a
    new start or a restored older manifest loses the rows that link them (B13 round 28 I93, I109)."""
    queue = pending_purges(state_dir)
    if any(q.selector == selector and q.reason is reason for q in queue):
        return False
    retired = tuple(sorted({a for a in aliases if a and a != selector.stable_id}))
    queue.append(QueuedPurge(selector, reason, _iso(_now(now)), retired))
    with _audit_appender(state_dir) as audit:  # a refused audit trail queues nothing (A79)
        _write_queue(state_dir, queue)
        audit(
            {
                "action": "purge-enqueued",
                "at": _iso(_now(now)),
                "reason": reason.value,
                "selector_kind": selector.kind(),
                "selector_sha256": selector.fingerprint(),
                "source_id": selector.source_id,
                # every way off the queue leaves an audit line from this build on (B13 round 29 C172)
                "dequeue_audited": True,
                **_id_hashes(selector, retired),
            }
        )
    record_purges(state_dir)  # the queued purge outside governance/ too (B13 round 30 C381)
    return True


def _covers(selector: PurgeSelector, report: PurgeReport, entry: QueuedPurge) -> bool:
    """True when the verified purge of ``selector`` (``report``) already did what the queued ``entry`` asks:
    the entry names one item by source and stable id, the purge erased that id or one of the entry's stored
    aliases (so a hand ``purge docs=<page>`` of an old-id page takes it off the queue; B13 round 28 I109) and
    was not narrowed to another source, and it suppressed the item if the entry's purge would have (every
    reason but ``upstream-deleted`` suppresses)."""
    sel = entry.selector
    if not (sel.stable_id and sel.source_id) or not any(
        (sel.source_id, i) in report.items for i in (sel.stable_id, *entry.aliases)
    ):
        return False
    if selector.source_id not in (None, sel.source_id):
        # a docs glob narrowed to another source targets the matched page only, not the item's other pages
        return False
    return report.reason is not PurgeReason.UPSTREAM_DELETED or entry.reason is PurgeReason.UPSTREAM_DELETED


def _drop_covered(state_dir: Path, selector: PurgeSelector, report: PurgeReport) -> None:
    """After a verified hand purge: take off the queue every entry it already did (:func:`_covers`), each
    with its ``purge-covered`` line; reopen each entry of the same selector it leaves queued that its summary
    closed in the replay (:func:`_reopen_lines`; C350); and cover each lost queued record whose id it erased
    (:func:`_lost_covered`; C370). The lines first, then the queue: a queue rewritten with no line for what
    it dropped would read as lost (B13 round 29 C172). A queue file this build cannot read or write, or an
    audit trail that refuses the lines, is logged and left as it is: the purge itself is done and its report
    stands. The queue's own run writes its lines itself, so it never calls this (B13 round 30 C389)."""
    try:
        queue = pending_purges(state_dir)
        kept = [q for q in queue if not _covers(selector, report, q)]
        lines: list[dict[str, object]] = [
            {
                "action": "purge-covered",
                "at": _iso(_now(None)),
                "covered_by_sha256": selector.fingerprint(),
                "reason": e.reason.value,
                "selector_sha256": e.selector.fingerprint(),
            }
            # the purge's own entry its summary closes
            for e in queue
            if _covers(selector, report, e) and e.selector != selector
        ]
        lines += _reopen_lines(selector, report, kept)
        with contextlib.suppress(AgentSyncError, OSError):  # a trail it cannot read covers nothing lost
            lines += _lost_covered(state_dir, selector, report, queue)
        if lines or len(kept) != len(queue):
            with _audit_appender(state_dir) as line:
                for rec in lines:
                    line(rec)
                if len(kept) != len(queue):
                    _write_queue(state_dir, kept)
    except Exception as exc:  # the purge already verified: the queue is only tidied
        log.warning("governance: purge queue not updated after a verified purge: %s", exc)
    record_purges(state_dir)  # its purge-covered lines (B13 round 30 C381)


# ---------------------------------------------------------------------------------------------------------
# git plumbing
# ---------------------------------------------------------------------------------------------------------


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_ENV and not k.startswith("GIT_CONFIG")}
    env.update(
        {
            "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ADVICE": "0",
            "GIT_EDITOR": ":",
            "GIT_PAGER": "cat",
        }
    )
    return env


def _git(
    repo: Path, *args: str, input_bytes: bytes | None = None, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    argv = [str(gitops.git_executable()), "-C", str(repo), *args]
    try:
        # a caller's deadline (the setup report's) ends it by then, in this process's group (C955)
        proc = deadline.run(
            argv,
            input=input_bytes,
            stdin=None if input_bytes is not None else subprocess.DEVNULL,
            capture_output=True,
            env=_git_env(),
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise GovernanceError(f"git {' '.join(args[:2])}: {exc}") from None
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise GovernanceError(f"git {' '.join(args[:3])} failed (rc {proc.returncode}): {err}")
    return proc


def _git_text(repo: Path, *args: str, check: bool = True) -> str:
    return _git(repo, *args, check=check).stdout.decode("utf-8", "surrogateescape")


class _CatFile:
    """One long-running ``git cat-file --batch`` reader."""

    def __init__(self, repo: Path) -> None:
        self._proc = subprocess.Popen(
            [str(gitops.git_executable()), "-C", str(repo), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_git_env(),
        )
        self._memo: dict[str, tuple[str, bytes]] = {}

    def _pipes(self) -> tuple[_IO[bytes], _IO[bytes]]:
        stdin, stdout = self._proc.stdin, self._proc.stdout
        if stdin is None or stdout is None:
            raise GovernanceError("git cat-file --batch has no pipes")
        return stdin, stdout

    def read(self, sha: str) -> tuple[str, bytes]:
        """Return (type, content) of one object; raises GovernanceError when missing."""
        stdin, stdout = self._pipes()
        stdin.write(sha.encode("ascii") + b"\n")
        stdin.flush()
        header = stdout.readline().decode("ascii", "replace").split()
        if len(header) != 3:
            raise GovernanceError(f"git object {sha} is missing ({' '.join(header)})")
        size = int(header[2])
        data = stdout.read(size)
        stdout.read(1)
        return header[1], data

    def close(self) -> None:
        """Stop the reader."""
        with contextlib.suppress(OSError):
            stdin, _ = self._pipes()
            stdin.close()
        try:
            self._proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        if self._proc.stdout is not None:
            self._proc.stdout.close()


def _hash_len(repo: Path) -> int:
    fmt = _git_text(repo, "rev-parse", "--show-object-format", check=False).strip() or "sha1"
    return 32 if fmt == "sha256" else 20


def _write_object(repo: Path, kind: str, data: bytes) -> str:
    proc = _git(repo, "hash-object", "-t", kind, "-w", "--no-filters", "--stdin", input_bytes=data)
    return proc.stdout.decode("ascii").strip()


def _parse_tree(data: bytes, hlen: int) -> list[tuple[bytes, bytes, str]]:
    out: list[tuple[bytes, bytes, str]] = []
    i = 0
    while i < len(data):
        sp = data.index(b" ", i)
        nul = data.index(b"\0", sp)
        out.append((data[i:sp], data[sp + 1 : nul], data[nul + 1 : nul + 1 + hlen].hex()))
        i = nul + 1 + hlen
    return out


def _serialize_tree(entries: Sequence[tuple[bytes, bytes, str]]) -> bytes:
    return b"".join(mode + b" " + name + b"\0" + bytes.fromhex(sha) for mode, name, sha in entries)


def _split_commit(raw: bytes) -> tuple[str, list[str], list[bytes], bytes]:
    """(tree, parents, other header lines minus signatures, message)."""
    head, _, msg = raw.partition(b"\n\n")
    tree = ""
    parents: list[str] = []
    other: list[bytes] = []
    skipping = False
    for line in head.split(b"\n"):
        if line.startswith(b" "):
            if not skipping:
                other.append(line)
            continue
        key, _, value = line.partition(b" ")
        skipping = key in _DROP_HEADERS
        if key == b"tree":
            tree = value.decode("ascii")
        elif key == b"parent":
            parents.append(value.decode("ascii"))
        elif not skipping:
            other.append(line)
    return tree, parents, other, msg


def _join_commit(tree: str, parents: Sequence[str], other: Sequence[bytes], msg: bytes) -> bytes:
    lines = [b"tree " + tree.encode("ascii"), *(b"parent " + p.encode("ascii") for p in parents), *other]
    return b"\n".join(lines) + b"\n\n" + msg


def _commit_graph(repo: Path, extra_tips: Sequence[str]) -> list[tuple[str, list[str], int]]:
    """Every commit reachable from refs (+ worktree HEADs), parents first: (sha, parents, committer time)."""
    out = _git_text(
        repo,
        "rev-list",
        "--all",
        *extra_tips,
        "--topo-order",
        "--reverse",
        "--parents",
        "--timestamp",
        check=False,
    )
    graph: list[tuple[str, list[str], int]] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            graph.append((parts[1], parts[2:], int(parts[0])))
    return graph


@dataclass(frozen=True, slots=True)
class _Worktree:
    path: Path
    head: str | None
    branch: str | None


def _worktrees(repo: Path) -> list[_Worktree]:
    out = _git_text(repo, "worktree", "list", "--porcelain")
    trees: list[_Worktree] = []
    for block in out.strip().split("\n\n"):
        fields: dict[str, str] = {}
        bare = False
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            fields[key] = value
            bare = bare or key == "bare"
        if "worktree" in fields and not bare:
            trees.append(
                _Worktree(Path(fields["worktree"]), fields.get("HEAD") or None, fields.get("branch"))
            )
    return trees


def _refs(repo: Path, *, symrefs: bool = False) -> list[tuple[str, str, str]]:
    """(sha, type, name) of every ref; symbolic refs only when ``symrefs`` (then ONLY them)."""
    out = _git_text(repo, "for-each-ref", "--format=%(objectname)%00%(objecttype)%00%(symref)%00%(refname)")
    refs: list[tuple[str, str, str]] = []
    for line in out.splitlines():
        sha, kind, target, name = line.split("\0", 3)
        if bool(target) == symrefs:
            refs.append((sha, kind, name))
    return refs


def _preflight(repo: Path) -> list[_Worktree]:
    """Refuse a repo whose objects could survive gc (alternates, .keep packs) or with uncommitted work."""
    git_common = Path(_git_text(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    if (git_common / "objects" / "info" / "alternates").exists():
        raise GovernanceError(f"{repo}: uses objects/info/alternates; a purge cannot reach the shared store")
    packs = git_common / "objects" / "pack"
    if packs.is_dir() and any(p.suffix == ".keep" for p in packs.iterdir()):
        raise GovernanceError(f"{repo}: has .keep packs that gc never prunes; remove them first")
    trees = _worktrees(repo)
    for wt in trees:
        if not wt.path.is_dir():
            continue
        dirty = _git_text(wt.path, "status", "--porcelain=v1", "--untracked-files=all")
        if dirty.strip():
            raise GovernanceError(
                f"{wt.path}: uncommitted changes; run a sync cycle (its recovery restores generated paths) "
                "or commit/discard them first, so nothing unpurged is left in the index"
            )
    return trees


def _needle_regex(needles: Iterable[str]) -> re.Pattern[str] | None:
    uniq = sorted({n for n in needles if n}, key=lambda n: (-len(n), n))
    if not uniq:
        return None
    body = "|".join(re.escape(n) for n in uniq)
    return re.compile(f"(?<![{_PATH_CHARS}])(?:{body})(?![{_PATH_CHARS}])")


def _page_identity(data: bytes) -> dict[str, str] | None:
    """Frontmatter keys that identify a mirror page (hand parser matching frontmatter.render_frontmatter:
    bare scalars, or JSON-quoted free text); None when the blob is not a mirror page."""
    if not data.startswith(b"---\n"):
        return None
    end = data.find(b"\n---\n", 3)
    if end == -1:
        end = data.find(b"\n---", 3)
        if end == -1:
            return None
    out: dict[str, str] = {}
    for line in data[4:end].decode("utf-8", "replace").split("\n"):
        key, sep, value = line.partition(": ")
        if not sep or key not in _FM_KEYS:
            continue
        v = value.strip()
        if v.startswith('"'):
            with contextlib.suppress(ValueError):
                v = str(json.loads(v))
        out[key] = v
    return out if "source_id" in out and "stable_id" in out else None


# ---------------------------------------------------------------------------------------------------------
# the history rewriter
# ---------------------------------------------------------------------------------------------------------


_OLD_QUOTED_SPAN = re.compile(r"(?<!`)`([^`]+)`(?!`)")
"""A single-backtick code span, the only form ``publish._quoted`` wrote before B13 round 7 H37."""


def _rel_spellings(rel: str) -> set[str]:
    """Every spelling a run has written of the rel path ``rel`` in a line a purge must cut (B13 round 50
    C3812 with C3837, ruling 256): the raw name (a line an older build wrote, a log's ``%s``), the name as
    STATE.md shows it (publish._quoted: whitespace runs collapsed, no unprintable character), repr's body (a
    per-item line's ``{rel_path!r}`` and a log's ``%r`` since ruling 232, which escape U+00A0 as ``\\xa0``, a
    backslash as two and a quote of repr's own kind), and the whitespace-collapsed forms of both, since
    cycle._one_line and publish._one_line collapse a space run after the repr."""

    def shown(s: str) -> str:
        return "".join(c for c in " ".join(s.split()) if c.isprintable())

    quoted = repr(rel)[1:-1]
    return {rel, shown(rel), " ".join(rel.split()), quoted, " ".join(quoted.split()), shown(quoted)}


class _Scrubber:
    """Line-level removal of every mention of a purged item from index-like text."""

    def __init__(
        self,
        docs_paths: Iterable[str],
        ids: Iterable[tuple[str, str]],
        rel_paths: Iterable[tuple[str, str]],
        *,
        standalone_rel_paths: bool,
        spare_ids: Iterable[tuple[str, str]] = (),
        live_paths: Collection[str] = (),
    ) -> None:
        self._ids = set(ids)
        self._spare = set(spare_ids)  # the live items now at a taken path: their own JSON lines stay
        docs_paths = list(docs_paths)
        self._paths = _needle_regex([*docs_paths, *(sid for _, sid in self._ids)])
        # B13 round 8 J50: an index line written before H37 quoted a path with an apostrophe for each
        # backtick (the old _quoted); that form is matched only inside such a quoted span, and never where it
        # is another item's live page (``live_paths``), so the lines of a file named with apostrophes stay.
        self._legacy = _needle_regex(
            v for p in docs_paths if "`" in p and (v := p.replace("`", "'")) not in live_paths
        )
        self._pairs: dict[str, re.Pattern[str]] = {}
        by_source: dict[str, set[str]] = {}
        for source_id, rel in rel_paths:
            by_source.setdefault(source_id, set()).update(_rel_spellings(rel))
        for source_id, rels in by_source.items():
            rx = _needle_regex(rels)
            if rx is not None:
                self._pairs[source_id] = rx
        self._source_rx = {s: _needle_regex([s]) for s in self._pairs}
        self._standalone = (
            _needle_regex({r for rels in by_source.values() for r in rels}) if standalone_rel_paths else None
        )

    def line_hit(self, line: str) -> bool:
        """True when ``line`` names a purged item."""
        if self._spare and line.startswith("{"):
            with contextlib.suppress(ValueError):
                obj = json.loads(line)
                if (
                    isinstance(obj, dict)
                    and (str(obj.get("source_id")), str(obj.get("stable_id"))) in self._spare
                ):
                    return False
        if self._paths is not None and self._paths.search(line):
            return True
        if self._standalone is not None and self._standalone.search(line):
            return True
        if (
            self._legacy is not None
            and not line.startswith("{")
            and any(self._legacy.search(span) for span in _OLD_QUOTED_SPAN.findall(line))
        ):
            return True
        for source_id, rx in self._pairs.items():
            srx = self._source_rx[source_id]
            if srx is not None and srx.search(line) and rx.search(line):
                return True
        if line.startswith("{") and self._ids:
            with contextlib.suppress(ValueError):
                obj = json.loads(line)
                if (
                    isinstance(obj, dict)
                    and (str(obj.get("source_id")), str(obj.get("stable_id"))) in self._ids
                ):
                    return True
        return False

    def own_line_hit(self, source_id: str, line: str) -> bool:
        """True when ``line``, one of ``source_id``'s own with no source id on it (a carried STATE.md line),
        names a purged item: by a docs path or id, or by a rel path of that source only (B13 round 8 J46)."""
        if self._paths is not None and self._paths.search(line):
            return True
        rx = self._pairs.get(source_id)
        return rx is not None and rx.search(line) is not None

    def scrub(self, text: str) -> tuple[str, int]:
        """Return (text without the hit lines, number of lines removed)."""
        lines = text.split("\n")
        keep = [ln for ln in lines if not self.line_hit(ln)]
        return "\n".join(keep), len(lines) - len(keep)


@dataclass
class _Plan:
    """What pass 1 found in history."""

    ids: set[tuple[str, str]] = field(default_factory=set)
    target_blobs: set[str] = field(default_factory=set)
    dropped_paths: set[str] = field(default_factory=set)
    rel_paths: set[tuple[str, str]] = field(default_factory=set)
    canonical: set[str] = field(default_factory=set)
    rendered: set[str] = field(default_factory=set)
    explicit_seen: dict[str, set[str]] = field(default_factory=dict)  # docs path -> blobs ever there
    kept_at_explicit: set[tuple[str, str]] = field(default_factory=set)  # (path, blob) of another item


class _Rewriter:
    """Pass 1 (discover what to drop) and pass 2 (rewrite trees, blobs and commits) over one repo."""

    def __init__(
        self,
        repo: Path,
        cat: _CatFile,
        hlen: int,
        *,
        selector: PurgeSelector | None,
        explicit_paths: set[str],
        plan: _Plan,
        others: set[tuple[str, str]] | None = None,
    ) -> None:
        self.repo = repo
        self.cat = cat
        self.hlen = hlen
        self.selector = selector
        self.explicit = explicit_paths
        self.plan = plan
        self.others = others or set()
        self.scrubber: _Scrubber | None = None
        self.sha_remap: dict[str, str] = {}
        self._identity: dict[str, dict[str, str] | None] = {}
        self._tree_memo: dict[tuple[str, str], str | None] = {}
        self._blob_memo: dict[tuple[str, str], str] = {}
        self._walked: set[tuple[str, str]] = set()
        self.replaced_blobs: set[str] = set()
        self._hex_re = re.compile(rf"\b[0-9a-f]{{{hlen * 2}}}\b")

    # -- decisions -------------------------------------------------------------------------------------------

    def identity(self, sha: str) -> dict[str, str] | None:
        if sha not in self._identity:
            kind, data = self.cat.read(sha)
            self._identity[sha] = _page_identity(data) if kind == "blob" else None
        return self._identity[sha]

    def _is_target(self, path: str, sha: str) -> bool:
        sel = self.selector
        if sel is None:
            return False
        if sel.docs_glob and glob_match(path, sel.docs_glob):
            return True
        top = path.split("/", 1)[0]
        if top not in _PAGE_TOPS or not path.endswith(".md"):
            return False
        if sel.source_id is not None and not path.startswith(f"{top}/{sel.source_id}/"):
            return path in self.explicit and self.identity(sha) is None
        ident = self.identity(sha)
        if path in self.explicit:
            self.plan.explicit_seen.setdefault(path, set()).add(sha)
        if ident is None:
            return path in self.explicit
        key = (ident["source_id"], ident["stable_id"])
        if key in self.plan.ids or sel.matches_item(key[0], key[1], ident.get("source_path", "")):
            return True
        if (
            path in self.explicit
            and key not in self.others
            and (key[0], ident.get("source_path", "")) in self.plan.rel_paths
        ):
            # The same page path of the same source file under an id the manifest no longer knows: the item
            # before a safe-save rekey recorded without an alias (a manifest older than item_aliases).
            return True
        if path in self.explicit:
            self.plan.kept_at_explicit.add((path, sha))
        return False

    def _record_target(self, path: str, sha: str) -> None:
        self.plan.target_blobs.add(sha)
        self.plan.dropped_paths.add(path)
        ident = self.identity(sha) if path.endswith(".md") else None
        if ident is None:
            return
        self.plan.ids.add((ident["source_id"], ident["stable_id"]))
        if ident.get("source_path"):
            self.plan.rel_paths.add((ident["source_id"], ident["source_path"]))
        if ident.get("canonical_sha256"):
            self.plan.canonical.add(ident["canonical_sha256"])
        for key in ("rendered_sha256", "last_rendered_sha256"):
            if ident.get(key):
                self.plan.rendered.add(ident[key])

    def _drop_decisions(self, entries: Sequence[tuple[bytes, bytes, str]], prefix: str) -> set[bytes]:
        """Names in one directory to drop: target blobs, then the ``.files`` sidecar dirs of dropped pages."""
        dropped: set[bytes] = set()
        stems: set[bytes] = set()
        for mode, name, sha in entries:
            if mode in (_TREE_MODE, _GITLINK_MODE):
                continue
            path = prefix + name.decode("utf-8", "surrogateescape")
            if self._is_target(path, sha):
                dropped.add(name)
                self._record_target(path, sha)
                if name.endswith(b".md"):
                    stems.add(name[:-3])
        # a page this tree keeps (another item's, not targeted): its sidecar dir is that item's too
        kept_pages = {
            n[:-3] for m, n, _s in entries if m not in (_TREE_MODE, _GITLINK_MODE) and n.endswith(b".md")
        }
        kept_pages -= stems
        for mode, name, _sha in entries:
            if mode != _TREE_MODE or not name.endswith(_SIDECAR_SUFFIX.encode()):
                continue
            stem = name[: -len(_SIDECAR_SUFFIX)]
            page = prefix + stem.decode("utf-8", "surrogateescape") + ".md"
            if stem in stems or (page in self.explicit and stem not in kept_pages):
                dropped.add(name)
                self.plan.dropped_paths.add(prefix + name.decode("utf-8", "surrogateescape") + "/")
        return dropped

    # -- pass 1 ---------------------------------------------------------------------------------------------

    def walk(self, tree: str, prefix: str = "") -> None:
        key = (tree, prefix)
        if key in self._walked:
            return
        self._walked.add(key)
        _, data = self.cat.read(tree)
        entries = _parse_tree(data, self.hlen)
        dropped = self._drop_decisions(entries, prefix)
        for mode, name, sha in entries:
            if name in dropped:
                if mode == _TREE_MODE:
                    self._collect_subtree(sha, prefix + name.decode("utf-8", "surrogateescape") + "/")
                continue
            if mode == _TREE_MODE:
                self.walk(sha, prefix + name.decode("utf-8", "surrogateescape") + "/")

    def _collect_subtree(self, tree: str, prefix: str) -> None:
        """Every blob under a dropped sidecar dir is a target blob."""
        _, data = self.cat.read(tree)
        for mode, name, sha in _parse_tree(data, self.hlen):
            path = prefix + name.decode("utf-8", "surrogateescape")
            if mode == _TREE_MODE:
                self._collect_subtree(sha, path + "/")
            elif mode != _GITLINK_MODE:
                self.plan.target_blobs.add(sha)
                self.plan.dropped_paths.add(path)

    # -- pass 2 ---------------------------------------------------------------------------------------------

    def _transform_blob(self, path: str, sha: str) -> str:
        if path.startswith("topics/"):
            return sha
        kind = "mirror" if path.split("/", 1)[0] in _PAGE_TOPS else "index"
        memo_key = (kind, sha)
        if memo_key in self._blob_memo:
            return self._blob_memo[memo_key]
        new = sha
        if kind == "mirror":
            if self.sha_remap and path.endswith(".md"):
                _, data = self.cat.read(sha)
                if b"\nstatus: deleted\n" in data or b"\nstatus: archived\n" in data:
                    text = data.decode("utf-8", "surrogateescape")
                    out = self._hex_re.sub(lambda m: self.sha_remap.get(m.group(0), m.group(0)), text)
                    if out != text:
                        new = _write_object(self.repo, "blob", out.encode("utf-8", "surrogateescape"))
        elif self.scrubber is not None:
            _, data = self.cat.read(sha)
            if len(data) <= _SCRUB_MAX_BYTES and b"\0" not in data:
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                if text is not None:
                    out, removed = self.scrubber.scrub(text)
                    if removed:
                        new = _write_object(self.repo, "blob", out.encode("utf-8"))
                        self.replaced_blobs.add(sha)
        self._blob_memo[memo_key] = new
        return new

    def rewrite_tree(self, tree: str, prefix: str = "") -> str | None:
        """Return the rewritten tree sha (None when every entry was dropped)."""
        key = (tree, prefix)
        if key in self._tree_memo:
            return self._tree_memo[key]
        _, data = self.cat.read(tree)
        entries = _parse_tree(data, self.hlen)
        dropped = self._drop_decisions(entries, prefix)
        out: list[tuple[bytes, bytes, str]] = []
        changed = bool(dropped)
        for mode, name, sha in entries:
            if name in dropped:
                continue
            path = prefix + name.decode("utf-8", "surrogateescape")
            if mode == _TREE_MODE:
                sub = self.rewrite_tree(sha, path + "/")
                if sub is None:
                    changed = True
                    continue
                changed = changed or sub != sha
                out.append((mode, name, sub))
            elif mode == _GITLINK_MODE:
                out.append((mode, name, sha))
            else:
                new = self._transform_blob(path, sha)
                changed = changed or new != sha
                out.append((mode, name, new))
        result: str | None
        if not changed:
            result = tree
        elif not out:
            result = None
        else:
            result = _write_object(self.repo, "tree", _serialize_tree(out))
        self._tree_memo[key] = result
        return result

    def root_tree(self, tree: str) -> str:
        new = self.rewrite_tree(tree)
        return new if new is not None else _write_object(self.repo, "tree", b"")


def _rewrite_tag(repo: Path, cat: _CatFile, sha: str, cmap: Mapping[str, str], memo: dict[str, str]) -> str:
    """Rewrite an annotated tag (chain) onto the mapped commit; signatures are dropped."""
    if sha in memo:
        return memo[sha]
    _, raw = cat.read(sha)
    head, _, msg = raw.partition(b"\n\n")
    lines = head.split(b"\n")
    target = lines[0].split(b" ", 1)[1].decode("ascii")
    kind = lines[1].split(b" ", 1)[1].decode("ascii") if len(lines) > 1 else "commit"
    new_target = _rewrite_tag(repo, cat, target, cmap, memo) if kind == "tag" else cmap.get(target, target)
    if new_target == target:
        memo[sha] = sha
        return sha
    for marker in _SIG_MARKERS:
        cut = msg.find(marker)
        if cut != -1:
            msg = msg[:cut]
    lines[0] = b"object " + new_target.encode("ascii")
    new = _write_object(repo, "tag", b"\n".join(lines) + b"\n\n" + msg)
    memo[sha] = new
    return new


@dataclass(frozen=True, slots=True)
class _RewriteResult:
    commit_map: dict[str, str]
    old_refs: dict[str, str]
    new_refs: dict[str, str]
    deleted_refs: tuple[str, ...]
    replaced_blobs: frozenset[str]


def _apply_rewrite(
    repo: Path,
    cat: _CatFile,
    rw: _Rewriter,
    graph: Sequence[tuple[str, list[str], int]],
    worktrees: Sequence[_Worktree],
    *,
    squash: set[str] | None = None,
    squash_base: str | None = None,
    squash_message: bytes = b"",
) -> _RewriteResult:
    """Pass 2: rewrite every commit parents-first, then move every ref atomically and reset each worktree."""
    cmap: dict[str, str] = {}
    new_root: str | None = None
    if squash and squash_base is not None:
        _, raw = cat.read(squash_base)
        tree, _parents, other, _msg = _split_commit(raw)
        new_root = _write_object(repo, "commit", _join_commit(rw.root_tree(tree), [], other, squash_message))
        for sha in squash:
            cmap[sha] = new_root
    for sha, parents, _ts in graph:
        if squash and sha in squash:
            continue
        _, raw = cat.read(sha)
        tree, _p, other, msg = _split_commit(raw)
        new_tree = rw.root_tree(tree)
        new_parents: list[str] = []
        for p in parents:
            mp = cmap.get(p, p)
            if mp not in new_parents:
                new_parents.append(mp)
        if new_tree == tree and new_parents == parents:
            cmap[sha] = sha
        else:
            cmap[sha] = _write_object(repo, "commit", _join_commit(new_tree, new_parents, other, msg))
        if cmap[sha] != sha:
            rw.sha_remap[sha] = cmap[sha]

    old_refs: dict[str, str] = {}
    new_refs: dict[str, str] = {}
    deleted: list[str] = []
    tag_memo: dict[str, str] = {}
    commands: list[str] = []
    for _sha, _kind, name in _refs(repo, symrefs=True):
        if name.startswith("refs/remotes/"):
            commands += ["option no-deref", f"delete {name}"]
    for sha, kind, name in _refs(repo):
        if name.startswith("refs/remotes/"):
            deleted.append(name)
            commands.append(f"delete {name} {sha}")
            old_refs[name] = sha
            continue
        if kind == "commit":
            new = cmap.get(sha, sha)
        elif kind == "tag":
            new = _rewrite_tag(repo, cat, sha, cmap, tag_memo)
        else:
            continue
        old_refs[name] = sha
        if new != sha:
            new_refs[name] = new
            commands.append(f"update {name} {new} {sha}")
    if commands:
        _git(repo, "update-ref", "--stdin", input_bytes=("\n".join(commands) + "\n").encode("utf-8"))
    for wt in worktrees:
        if wt.branch is None and wt.head and cmap.get(wt.head, wt.head) != wt.head and wt.path.is_dir():
            _git(wt.path, "update-ref", "--no-deref", "HEAD", cmap[wt.head], wt.head)
    git_dir = Path(_git_text(repo, "rev-parse", "--path-format=absolute", "--git-dir").strip())
    for name in ("ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REBASE_HEAD"):
        with contextlib.suppress(FileNotFoundError):
            (git_dir / name).unlink()
    return _RewriteResult(cmap, old_refs, new_refs, tuple(deleted), frozenset(rw.replaced_blobs))


def _owned_ignored(rel: str) -> bool:
    """An ignored file agentsync itself regenerates in the docs repo (publish.GITIGNORE)."""
    return rel == "_sync/STATE.md" or rel.startswith("_manifest/cache/")


def _reset_worktrees(
    worktrees: Sequence[_Worktree],
    scrubber: _Scrubber | None,
    *,
    owned: _Scrubber | None = None,
    state_sources: Collection[str] = (),
) -> list[str]:
    """Scrub ignored text files, then ``reset --hard`` each worktree onto its (rewritten) HEAD.

    agentsync's own ignored files take ``owned`` when given (B13 round 8 J48): STATE.md names a source's file
    by its rel path under a ``## <id>`` heading, so the line holds no source id for the paired scrubber to
    match. Every other ignored file (a user's own) keeps the paired scrubber, so a generic rel path cuts no
    line there. STATE.md goes section by section (B13 round 9 K51): under the ``## <id>`` of a source in
    ``state_sources`` a bare rel path counts only as that source's own, as in its carried lines, so another
    source's line naming the same rel path stays."""
    touched: list[str] = []
    for wt in worktrees:
        if not wt.path.is_dir():
            continue
        if scrubber is not None:
            ignored = _git_text(wt.path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
            for rel in sorted(p for p in ignored.split("\0") if p):
                use = owned if owned is not None and _owned_ignored(rel) else scrubber
                scrub: Callable[[str], tuple[str, int]] = use.scrub
                if owned is not None and rel == "_sync/STATE.md":
                    scrub = _state_md_scrub(scrubber, owned, frozenset(state_sources))
                if _scrub_file(wt.path / rel, scrub):
                    touched.append(str(wt.path / rel))
        if _git(wt.path, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0:
            _git(wt.path, "reset", "--hard", "-q")
    return touched


def _expire_and_prune(repo: Path) -> None:
    _git(repo, "reflog", "expire", "--expire=now", "--expire-unreachable=now", "--all")
    _git(
        repo,
        "-c",
        "gc.autoDetach=false",
        "-c",
        "gc.cruftPacks=false",
        "-c",
        "gc.reflogExpire=now",
        "-c",
        "gc.reflogExpireUnreachable=now",
        "-c",
        "gc.pruneExpire=now",
        "gc",
        "--prune=now",
        "--quiet",
    )


def _in_head(repo: Path, path: str) -> bool:
    """True when ``HEAD:<path>`` exists."""
    return _git(repo, "cat-file", "-e", f"HEAD:{path}", check=False).returncode == 0


def _taken_paths(
    rw: _Rewriter, heads: Iterable[str], paths: Iterable[str]
) -> dict[str, set[tuple[str, str] | None]]:
    """The docs paths a worktree HEAD holds with a blob pass 1 did not target, each with the identities of the
    pages there, one per HEAD that differs (None for a page without one): another item's live page now at a
    path the purged item once had.  The rewrite keeps that blob, so the purge keeps its manifest rows and its
    index lines too, on every worktree's HEAD."""
    wanted = sorted({p for p in paths if p and not p.endswith("/")})
    out: dict[str, set[tuple[str, str] | None]] = {}
    if not wanted:
        return out
    trees: dict[str, dict[str, tuple[bytes, str]]] = {}

    def entries(tree: str) -> dict[str, tuple[bytes, str]]:
        if tree not in trees:
            _, data = rw.cat.read(tree)
            trees[tree] = {
                name.decode("utf-8", "surrogateescape"): (mode, sha)
                for mode, name, sha in _parse_tree(data, rw.hlen)
            }
        return trees[tree]

    for head in heads:
        _, raw = rw.cat.read(head)
        root = _split_commit(raw)[0]
        for path in wanted:
            sha: str | None = root
            mode = _TREE_MODE
            for part in path.split("/"):
                if sha is None or mode != _TREE_MODE:
                    sha = None
                    break
                mode, sha = entries(sha).get(part, (b"", None))
            if sha is None or mode in (_TREE_MODE, _GITLINK_MODE) or sha in rw.plan.target_blobs:
                continue
            ident = rw.identity(sha)
            key = (ident["source_id"], ident["stable_id"]) if ident else None
            if key is not None and key in rw.plan.ids:
                continue
            out.setdefault(path, set()).add(key)
    return out


def surviving_objects(repo: Path, shas: Iterable[str]) -> list[str]:
    """Return the objects of ``shas`` that ``git cat-file`` can still read (empty = all gone)."""
    wanted = sorted(set(shas))
    if not wanted:
        return []
    proc = _git(repo, "cat-file", "--batch-check", input_bytes=("\n".join(wanted) + "\n").encode("ascii"))
    out = proc.stdout.decode("ascii", "replace")
    return sorted(line.split()[0] for line in out.splitlines() if line and not line.endswith(" missing"))


def unreachable_objects(repo: Path) -> list[str]:
    """``git fsck --unreachable --no-reflogs`` object ids (should be empty after a purge or compaction)."""
    out = _git_text(repo, "fsck", "--unreachable", "--no-reflogs", "--no-progress", check=False)
    return sorted(
        line.split()[2]
        for line in out.splitlines()
        if line.startswith("unreachable ") and len(line.split()) >= 3
    )


def _reachable_blobs_at(repo: Path, shas: set[str]) -> dict[str, str]:
    """Where (one path) each of ``shas`` is still reachable, for a verification failure message."""
    out = _git_text(repo, "rev-list", "--objects", "--all", check=False)
    where: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, path = line.partition(" ")
        if sha in shas and sha not in where:
            where[sha] = path
    return where


# ---------------------------------------------------------------------------------------------------------
# remote policy
# ---------------------------------------------------------------------------------------------------------


def _redact_url(url: str) -> str:
    return re.sub(r"(://)[^/@]+@", r"\1***@", url)


def _url_is_cloud_path(url: str) -> bool:
    if "://" in url and not url.startswith("file://"):
        return False
    local = url.removeprefix("file://")
    if ":" in local.split("/")[0]:
        return False
    return is_cloud_path(Path(local))


@dataclass(frozen=True, slots=True)
class _RemoteUrl:
    scheme: str  # https | http | ssh | git | file
    userinfo: str
    host: str  # lower-cased, with any port
    path: str  # normalised POSIX path, leading "/"


def _parse_remote(url: str) -> _RemoteUrl | None:
    """Parse a git remote URL: ``scheme://[user@]host[:port]/path``, scp-style ``[user@]host:path``, or a
    local path / ``file://`` URL.  None when it is none of those."""
    text = url.strip()
    if not text or any(c.isspace() or ord(c) < 32 for c in text):
        return None
    if "://" in text:
        parts = urllib.parse.urlsplit(text)
        scheme = parts.scheme.lower()
        if scheme == "file":
            return _RemoteUrl("file", "", "", posixpath.normpath("/" + parts.path.lstrip("/")))
        if scheme not in ("https", "http", "ssh", "git") or not parts.hostname:
            return None
        userinfo = parts.netloc.rpartition("@")[0] if "@" in parts.netloc else ""
        host = parts.hostname.lower() + (f":{parts.port}" if parts.port else "")
        path = posixpath.normpath("/" + parts.path.lstrip("/")) if parts.path.strip("/") else "/"
        return _RemoteUrl(scheme, userinfo, host, path)
    if text.startswith("/"):
        return _RemoteUrl("file", "", "", posixpath.normpath(text))
    head, sep, rest = text.partition(":")
    if sep and "/" not in head and head:
        userinfo, _, host = head.rpartition("@")
        if not host:
            return None
        path = posixpath.normpath("/" + rest.lstrip("/")) if rest.strip("/") else "/"
        return _RemoteUrl("ssh", userinfo, host.lower(), path)
    return None


def _remote_matches(url: str, prefix: str) -> bool:
    """Scheme, userinfo and host must be equal; the path must equal the prefix path or continue it at a
    ``/`` boundary (``https://git.contoso.com`` never allows ``git.contoso.com.attacker.net``, and
    ``https://github.com/contoso`` never allows ``github.com/contoso-personal``)."""
    u, p = _parse_remote(url), _parse_remote(prefix)
    if u is None or p is None or u.scheme != p.scheme or u.host != p.host or u.userinfo != p.userinfo:
        return False
    if p.path in ("/", u.path):
        return True
    base = p.path if p.path.endswith("/") else p.path + "/"
    return u.path.startswith(base)


def remote_allowed(url: str, gov: GovernanceConfig) -> bool:
    """True when ``allow_remote`` is on and ``url`` lies under a configured tenant-owned prefix: same scheme,
    userinfo and host, and a path at or below the prefix's at a ``/`` boundary (never a string prefix)."""
    if not gov.allow_remote or _url_is_cloud_path(url):
        return False
    return any(_remote_matches(url, p) for p in gov.remote_url_prefixes)


def remote_policy_findings(repo: Path, gov: GovernanceConfig) -> list[str]:
    """Blocking findings for every configured remote the policy does not allow (empty = compliant)."""
    findings: list[str] = []
    names = _git_text(repo, "remote").split()
    for name in sorted(names):
        url = _git_text(repo, "remote", "get-url", name, check=False).strip()
        shown = _redact_url(url)
        # Whose the fix is, in the finding itself: init's stderr and status's [FAIL] line print it, and an
        # imperative "run git ... remote remove" there read as the agent's step (B13 round 17 U2, U16)
        if not gov.allow_remote:
            findings.append(
                f"remote {name} ({shown}) exists but [governance] allow_remote = false: every clone flattens "
                f"the writer's ACLs and no purge can reach it; the person removes it (git -C {repo} remote "
                f"remove {name}) or allows it in [governance], not the agent"
            )
        elif not remote_allowed(url, gov):
            findings.append(
                f"remote {name} ({shown}) is not under a tenant-owned prefix in [governance] "
                "remote_url_prefixes (or is inside ~/Library/CloudStorage); the person removes it or names "
                "its tenant-owned prefix there, not the agent"
            )
    return findings


def push_rewritten(
    repo: Path, gov: GovernanceConfig, old_refs: Mapping[str, str], *, remote: str = "origin"
) -> str:
    """Force-push rewritten branches/tags with a lease on their pre-rewrite values, only when the policy
    allows
    the remote; returns ``disabled`` | ``no-remote`` | ``refused: …`` | ``pushed N refs to <remote>``
    (``1 ref`` for one; B13 round 18 V90)."""
    if not gov.allow_remote:
        return "disabled"
    names = _git_text(repo, "remote").split()
    if remote not in names:
        return "no-remote"
    url = _git_text(repo, "remote", "get-url", remote).strip()
    if not remote_allowed(url, gov):
        return f"refused: remote {remote} ({_redact_url(url)}) is not tenant-owned per remote_url_prefixes"
    args: list[str] = []
    refspecs: list[str] = []
    current = {name: sha for sha, _kind, name in _refs(repo)}
    for ref in sorted(current):
        if not ref.startswith(("refs/heads/", "refs/tags/")):
            continue
        tracking = f"refs/remotes/{remote}/{ref.removeprefix('refs/heads/')}"
        lease = old_refs.get(tracking) if ref.startswith("refs/heads/") else None
        args.append(f"--force-with-lease={ref}:{lease}" if lease else f"--force-with-lease={ref}")
        refspecs.append(f"+{current[ref]}:{ref}")
    if not refspecs:
        return "refused: nothing to push"
    _git(repo, "push", "--porcelain", "--quiet", *args, remote, *refspecs)
    log.warning(
        "governance: force-pushed %d ref(s) to %s; the host still keeps unreachable objects until ITS gc "
        "(GitHub/Azure DevOps: ask the admin) and every existing clone keeps the old history",
        len(refspecs),
        remote,
    )
    return f"pushed {plural(len(refspecs), 'ref')} to {remote}"


# ---------------------------------------------------------------------------------------------------------
# purge
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PurgeReport:
    """What a purge found and did; ``verified`` is True only when no targeted object survives."""

    selector: str
    reason: PurgeReason
    dry_run: bool
    items: tuple[tuple[str, str], ...]
    docs_paths: tuple[str, ...]
    commits_rewritten: int = 0
    blobs_targeted: int = 0
    survivors: tuple[str, ...] = ()
    unreachable_left: int = 0
    cache_entries_removed: int = 0
    manifest_rows_removed: Mapping[str, int] = field(default_factory=dict)
    files_scrubbed: tuple[str, ...] = ()
    citing_pages: tuple[str, ...] = ()
    remote: str = "disabled"
    notes: tuple[str, ...] = ()
    paths_left: tuple[str, ...] = ()  # extension: purged items' page paths still in HEAD (or never targeted)
    taken_paths: tuple[str, ...] = ()  # extension: targeted docs paths another item's live page holds in HEAD
    not_run: str = ""  # extension: why the queue did not run this entry (it stays queued); "" when it ran
    push_failed: bool = False  # extension: the --push failed; ``remote`` says the state is unknown

    @property
    def verified(self) -> bool:
        """True when this was a real run and nothing targeted remains readable in the repo."""
        return (
            not self.dry_run
            and not self.not_run
            and not self.survivors
            and self.unreachable_left == 0
            and not self.paths_left
        )


@dataclass(frozen=True, slots=True)
class _ManifestTargets:
    items: list[tuple[str, str, str, bool]]  # source_id, stable_id, rel_path, is_dir
    docs_paths: set[str]
    action_keys: set[str]
    canonical: set[str]
    rendered: set[str]
    teams_months: list[tuple[str, str]]
    aliases: set[tuple[str, str]] = field(default_factory=set)  # retired ids of the selected items
    # every id (and retired id) of a file the manifest lists that is not selected: never another item's
    # earlier id for the rewriter's same-path rule
    others: set[tuple[str, str]] = field(default_factory=set)


def _connect(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


@dataclass(frozen=True, slots=True)
class _ManifestRead:
    """One read of the manifest tables a purge resolves its selector against (:func:`_read_manifest`)."""

    rows: list[sqlite3.Row]
    outputs: list[sqlite3.Row]
    tombs: list[sqlite3.Row]
    alias_to_current: dict[tuple[str, str], str]  # retired id -> current id
    aliases_of: dict[tuple[str, str], set[str]]  # current id -> retired ids


def _read_manifest(conn: sqlite3.Connection) -> _ManifestRead:
    rows = conn.execute(
        "SELECT i.source_id, i.stable_id, i.rel_path, i.is_dir, i.canonical_sha256, s.kind, i.state "
        "FROM items i LEFT JOIN sources s ON s.source_id = i.source_id ORDER BY i.source_id, i.stable_id"
    ).fetchall()
    outputs = conn.execute(
        "SELECT output_path, source_id, stable_id, action_key, rendered_sha256 FROM outputs"
    ).fetchall()
    tombs = conn.execute(
        "SELECT output_path, source_id, stable_id, last_rendered_sha256 FROM tombstones"
    ).fetchall()
    # item_aliases: every id an item carried before a safe-save rekey (current id <- retired ids)
    alias_to_current: dict[tuple[str, str], str] = {}
    aliases_of: dict[tuple[str, str], set[str]] = {}
    has_aliases = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_aliases'"
    ).fetchone()
    if has_aliases is not None:
        for a in conn.execute("SELECT source_id, alias_id, stable_id FROM item_aliases").fetchall():
            alias_to_current[(a["source_id"], a["alias_id"])] = a["stable_id"]
            aliases_of.setdefault((a["source_id"], a["stable_id"]), set()).add(a["alias_id"])
    return _ManifestRead(rows, outputs, tombs, alias_to_current, aliases_of)


def _resolve_manifest(db: Path, selector: PurgeSelector, ids: set[tuple[str, str]]) -> _ManifestTargets:
    """Read-only: the manifest rows the selector (or already-known ids) names."""
    if not db.exists():
        return _ManifestTargets([], set(), set(), set(), set(), [])
    Manifest(db).close()  # schema/version check; raises ManifestSchemaError on a mismatch
    conn = _connect(db)
    try:
        return _resolve_read(conn, _read_manifest(conn), selector, ids)
    finally:
        conn.close()


def _resolve_manifest_ro(
    conn: sqlite3.Connection | None, selector: PurgeSelector, ids: set[tuple[str, str]]
) -> _ManifestTargets:
    """:func:`_resolve_manifest` over ``conn``, a :func:`manifest.open_read_only` read, which writes nothing
    (B13 round 30 ruling 36): no targets when that read could not open it (None) or it is not at this build's
    schema (:func:`_schema_note`), never a migration. Raises what sqlite raises."""
    if conn is None or _schema_note(conn):
        return _ManifestTargets([], set(), set(), set(), set(), [])
    return _resolve_read(conn, _read_manifest(conn), selector, ids)


def _resolve_read(
    conn: sqlite3.Connection, m: _ManifestRead, selector: PurgeSelector, ids: set[tuple[str, str]]
) -> _ManifestTargets:
    """:func:`_resolve_manifest` over a read already made (``conn`` serves the cache lookup)."""
    rows, outputs, tombs = m.rows, m.outputs, m.tombs
    alias_to_current, aliases_of = m.alias_to_current, m.aliases_of
    items: list[tuple[str, str, str, bool]] = []
    selected: set[tuple[str, str]] = set(ids)
    selected |= {(s, alias_to_current[(s, i)]) for s, i in ids if (s, i) in alias_to_current}
    if selector.stable_id:
        for (s, alias), current in alias_to_current.items():
            if alias == selector.stable_id and selector.source_id in (None, s):
                selected.add((s, current))
    if selector.docs_glob:
        for r in [*outputs, *tombs]:
            if glob_match(r["output_path"], selector.docs_glob) and (
                selector.source_id is None or r["source_id"] == selector.source_id
            ):
                selected.add((r["source_id"], r["stable_id"]))
    canonical: set[str] = set()
    teams: list[tuple[str, str]] = []
    for r in rows:
        key = (r["source_id"], r["stable_id"])
        hit = key in selected or (
            not r["is_dir"]
            and any(
                selector.matches_item(r["source_id"], sid, r["rel_path"])
                for sid in (r["stable_id"], *sorted(aliases_of.get(key, ())))
            )
        )
        dir_hit = (
            bool(r["is_dir"])
            and selector.path_glob is not None
            and selector.matches_item(r["source_id"], r["stable_id"], r["rel_path"])
        )
        if not hit and not dir_hit:
            continue
        items.append((r["source_id"], r["stable_id"], r["rel_path"], bool(r["is_dir"])))
        if hit:
            selected.add(key)
        if r["canonical_sha256"]:
            canonical.add(r["canonical_sha256"])
        month = r["stable_id"].rsplit(":", 1)[-1]
        if r["kind"] == "graph_teams" and re.fullmatch(r"\d{4}-\d{2}", month):
            teams.append((r["source_id"], month))
    docs_paths: set[str] = set()
    keys: set[str] = set()
    rendered: set[str] = set()
    for r in outputs:
        if (r["source_id"], r["stable_id"]) in selected:
            docs_paths.add(r["output_path"])
            if r["action_key"]:
                keys.add(r["action_key"])
            if r["rendered_sha256"]:
                rendered.add(r["rendered_sha256"])
    for r in tombs:
        if (r["source_id"], r["stable_id"]) in selected:
            docs_paths.add(r["output_path"])
            if r["last_rendered_sha256"]:
                rendered.add(r["last_rendered_sha256"])
    if canonical:
        marks = ",".join("?" * len(canonical))
        for r in conn.execute(
            f"SELECT action_key FROM cache WHERE canonical_sha256 IN ({marks})",
            sorted(canonical),
        ):
            keys.add(r["action_key"])
    aliases = {(s, a) for (s, i) in selected for a in aliases_of.get((s, i), ())}
    others = {
        k
        for r in rows
        if r["state"] != "tombstone" and (r["source_id"], r["stable_id"]) not in selected
        for k in [
            (r["source_id"], r["stable_id"]),
            *((r["source_id"], a) for a in aliases_of.get((r["source_id"], r["stable_id"]), ())),
        ]
    }
    return _ManifestTargets(items, docs_paths, keys, canonical, rendered, teams, aliases, others)


def _manifest_apply(
    db: Path,
    targets: Sequence[tuple[str, str, str, bool]],
    docs_paths: set[str],
    *,
    action_keys: set[str],
    scrubber: _Scrubber,
    commit_map: Mapping[str, str],
    squashed: set[str],
    tree_sha: str | None,
    keep_owners: Collection[tuple[str, str]] = frozenset(),
    line_scrubber: _Scrubber | None = None,
) -> dict[str, int]:
    """Delete the purged rows (secure_delete, checkpoint, VACUUM) and remap commit shas; return row counts.

    An outputs row at one of ``docs_paths`` whose owner is in ``keep_owners`` (a file the manifest lists that
    the purge did not select) stays: its page may be missing from HEAD after a crash between the manifest
    write and the commit, and the next cycle's repair republishes it from that row.

    With ``line_scrubber`` (a purge's, B13 round 8 J46), each alarm and error line STATE.md carries for a
    source a run did not select (meta ``state_md_lines``) that it hits becomes ``[purged]``, in this
    transaction so the old page is overwritten and VACUUMed; a value that cannot be read is deleted."""
    counts = {
        "items": 0,
        "outputs": 0,
        "tombstones": 0,
        "depends": 0,
        "cache": 0,
        "run_sources": 0,
        "meta": 0,
    }
    if not db.exists():
        return counts
    conn = _connect(db)
    try:
        conn.execute("PRAGMA secure_delete=ON")
        has_aliases = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_aliases'"
            ).fetchone()
            is not None
        )
        conn.execute("BEGIN IMMEDIATE")
        try:
            files = [(s, i) for s, i, _r, d in targets if not d]
            for source_id, stable_id in files:
                for table in ("outputs", "tombstones"):
                    counts[table] += conn.execute(
                        f"DELETE FROM {table} WHERE source_id = ? AND stable_id = ?",
                        (source_id, stable_id),
                    ).rowcount
                counts["items"] += conn.execute(
                    "DELETE FROM items WHERE source_id = ? AND stable_id = ? AND is_dir = 0",
                    (source_id, stable_id),
                ).rowcount
                if has_aliases:
                    conn.execute(
                        "DELETE FROM item_aliases WHERE source_id = ? AND (stable_id = ? OR alias_id = ?)",
                        (source_id, stable_id, stable_id),
                    )
            for path in sorted(docs_paths):
                for r in conn.execute(
                    "SELECT source_id, stable_id FROM outputs WHERE output_path = ?", (path,)
                ).fetchall():
                    if (r["source_id"], r["stable_id"]) not in keep_owners:
                        counts["outputs"] += conn.execute(
                            "DELETE FROM outputs WHERE output_path = ? AND source_id = ? AND stable_id = ?",
                            (path, r["source_id"], r["stable_id"]),
                        ).rowcount
                counts["tombstones"] += conn.execute(
                    "DELETE FROM tombstones WHERE output_path = ?", (path,)
                ).rowcount
                counts["depends"] += conn.execute("DELETE FROM depends WHERE source = ?", (path,)).rowcount
            for key in sorted(action_keys):
                counts["cache"] += conn.execute("DELETE FROM cache WHERE action_key = ?", (key,)).rowcount
            dirs = sorted(((s, i, r) for s, i, r, d in targets if d), key=lambda t: -t[2].count("/"))
            for source_id, stable_id, _rel in dirs:
                child = conn.execute(
                    "SELECT 1 FROM items WHERE source_id = ? AND parent_id = ? LIMIT 1",
                    (source_id, stable_id),
                ).fetchone()
                if child is None:
                    counts["items"] += conn.execute(
                        "DELETE FROM items WHERE source_id = ? AND stable_id = ?", (source_id, stable_id)
                    ).rowcount
            for r in conn.execute(
                "SELECT run_id, source_id, error, skipped_reason FROM run_sources "
                "WHERE error IS NOT NULL OR skipped_reason IS NOT NULL"
            ).fetchall():
                err = _PURGED_MARK if r["error"] and scrubber.line_hit(r["error"]) else r["error"]
                why = (
                    _PURGED_MARK
                    if r["skipped_reason"] and scrubber.line_hit(r["skipped_reason"])
                    else r["skipped_reason"]
                )
                if err != r["error"] or why != r["skipped_reason"]:
                    conn.execute(
                        "UPDATE run_sources SET error = ?, skipped_reason = ? "
                        "WHERE run_id = ? AND source_id = ?",
                        (err, why, r["run_id"], r["source_id"]),
                    )
                    counts["run_sources"] += 1
            if line_scrubber is not None:
                counts["meta"] += _scrub_carried_lines(conn, line_scrubber)
            for r in conn.execute(
                "SELECT output_path, last_commit FROM tombstones WHERE last_commit IS NOT NULL"
            ):
                old = r["last_commit"]
                new = None if old in squashed else commit_map.get(old, old)
                if new != old:
                    conn.execute(
                        "UPDATE tombstones SET last_commit = ? WHERE output_path = ?", (new, r["output_path"])
                    )
            for old, new in commit_map.items():
                if old != new:
                    conn.execute("UPDATE runs SET commit_sha = ? WHERE commit_sha = ?", (new, old))
            if tree_sha is not None and conn.execute("SELECT 1 FROM meta WHERE key = 'tree_sha'").fetchone():
                conn.execute("UPDATE meta SET value = ? WHERE key = 'tree_sha'", (tree_sha,))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return counts


def _cache_entries(cache_root: Path, keys: set[str], rendered: set[str]) -> list[Path]:
    """Cache entry dirs to delete: by action key, or holding a unit whose body hash is a purged H2.  The
    piece store (``recordings/``) is not a shard: :func:`_piece_victims` covers it."""
    out: set[Path] = set()
    if not cache_root.is_dir():
        return []
    pieces = PieceStore.under(cache_root).root
    for shard in sorted(cache_root.iterdir()):
        if not shard.is_dir() or shard.is_symlink() or shard == pieces:
            continue
        if shard.name.startswith("tmp-"):
            out.add(shard)
            continue
        for entry in sorted(shard.iterdir()):
            if entry.name in keys:
                out.add(entry)
                continue
            if not rendered:
                continue
            try:
                meta = json.loads((entry / "result.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            units = meta.get("units", []) if isinstance(meta, dict) else []
            if any(isinstance(u, dict) and u.get("body_sha256") in rendered for u in units):
                out.add(entry)
    return sorted(out)


def _piece_victims(cache_root: Path, canonical: set[str]) -> list[str]:
    """The recordings in the piece store (spec 4.1) whose canonical hash is a purged item's."""
    return sorted(set(PieceStore.under(cache_root).pending()) & canonical)


def _staged_hashes(db: Path, items: Iterable[tuple[str, str, str, bool]]) -> set[str]:
    """The canonical hashes the purged recordings' unfinished reads were staged under (``staged`` in the
    manifest meta ``recording:<source id>``): a first read killed in its transaction leaves its pieces under
    a hash its row does not hold."""
    files = [(s, i) for s, i, _r, d in items if not d]
    if not files or not db.exists():
        return set()
    conn = _connect(db)
    try:
        out: set[str] = set()
        for source_id in sorted({s for s, _i in files}):
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (f"recording:{source_id}",)).fetchone()
            try:
                doc = json.loads(row["value"]) if row is not None and row["value"] else {}
            except ValueError:
                doc = {}
            staged = doc.get("staged") if isinstance(doc, dict) else None
            if isinstance(staged, dict):
                out |= {str(staged[i]) for s, i in files if s == source_id and staged.get(i)}
        return out
    finally:
        conn.close()


_CARRIED_LINES_META = "state_md_lines"  # cycle._STATE_LINES_META: {source id: [run id, alarms, errors]}


def _scrub_carried_lines(conn: sqlite3.Connection, scrubber: _Scrubber) -> int:
    """Mark each carried STATE.md line ``scrubber`` hits for its own source as ``[purged]`` (the decoded
    strings, since JSON escapes quotes and non-ASCII); another source's alarm stays. A value that is not the
    stored shape is deleted, an entry that is not and names the item is emptied. 1 if the key changed."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (_CARRIED_LINES_META,)).fetchone()
    if row is None:
        return 0
    try:
        loaded = json.loads(row[0])
    except ValueError:
        loaded = None
    if not isinstance(loaded, dict):
        conn.execute("DELETE FROM meta WHERE key = ?", (_CARRIED_LINES_META,))
        return 1
    changed = False
    for sid, entry in loaded.items():
        if isinstance(entry, list) and len(entry) == 3 and all(isinstance(e, list) for e in entry[1:]):
            new = [
                entry[0],
                *(
                    [
                        _PURGED_MARK if isinstance(x, str) and scrubber.own_line_hit(sid, x) else x
                        for x in lines
                    ]
                    for lines in entry[1:]
                ),
            ]
            changed = changed or new != entry
            loaded[sid] = new
        elif any(scrubber.own_line_hit(sid, x) for x in _strings(entry)):
            loaded[sid] = None  # not the shape a cycle reads; it carries nothing, and now names nothing
            changed = True
    if not changed:
        return 0
    conn.execute("UPDATE meta SET value = ? WHERE key = ?", (json.dumps(loaded), _CARRIED_LINES_META))
    return 1


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list | dict):
        for v in value.values() if isinstance(value, dict) else value:
            yield from _strings(v)


def _state_md_scrub(
    paired: _Scrubber, log: _Scrubber, sources: frozenset[str]
) -> Callable[[str], tuple[str, int]]:
    """STATE.md's scrub, section by section (B13 round 9 K51): under the ``## <id>`` of a configured source a
    line goes when the paired scrubber hits it or it names a purged file of that source by its bare rel path
    (``own_line_hit``, as its carried lines are scrubbed); under any other heading ``log`` decides alone."""

    def scrub(text: str) -> tuple[str, int]:
        lines = text.split("\n")
        keep: list[str] = []
        section: str | None = None
        for line in lines:
            if line.startswith("## "):
                section = line[3:]
            if section in sources:
                hit = paired.line_hit(line) or log.own_line_hit(section, line)
            else:
                hit = log.line_hit(line)
            if not hit:
                keep.append(line)
        return "\n".join(keep), len(lines) - len(keep)

    return scrub


def _scrub_file(path: Path, scrub: Callable[[str], tuple[str, int]]) -> bool:
    """Remove hit lines from one text file in place (atomic, its mode kept); True if changed. ``scrub`` is a
    scrubber's :meth:`_Scrubber.scrub`, or STATE.md's (:func:`_state_md_scrub`)."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _SCRUB_MAX_BYTES:
            return False
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    out, removed = scrub(text)
    if not removed:
        return False
    fsutil.atomic_write(path, out)
    return True


def _scrub_logs(dirs: Iterable[Path], scrubber: _Scrubber) -> tuple[list[str], list[str]]:
    """Scrub every regular text file under the log dirs; returns (scrubbed, unscrubbable binary files)."""
    scrubbed: list[str] = []
    skipped: list[str] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.rglob("*")):
            if not p.is_file() or p.is_symlink():
                continue
            if _scrub_file(p, scrubber.scrub):
                scrubbed.append(str(p))
            elif p.suffix in {".gz", ".bz2", ".zip", ".xz"}:
                skipped.append(str(p))
    return scrubbed, skipped


def _rmtree(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _topics_citing(repo: Path, db: Path, docs_paths: set[str]) -> list[str]:
    """Curated pages that still cite a purged page (DEPENDS rows, or its file name in the page text): a human
    must rewrite them, because their prose may be derived from the purged content."""
    if not docs_paths:
        return []
    out: set[str] = set()
    if db.exists():
        conn = _connect(db)
        try:
            for path in sorted(docs_paths):
                out |= {r["page"] for r in conn.execute("SELECT page FROM depends WHERE source = ?", (path,))}
        finally:
            conn.close()
    topics = repo / "topics"
    names = sorted({p.rstrip("/").rsplit("/", 1)[-1] for p in docs_paths}, key=lambda n: (-len(n), n))
    if topics.is_dir() and names:
        body = "|".join(re.escape(n) for n in names)
        rx = re.compile(rf"(?<![A-Za-z0-9._\-])(?:{body})(?![A-Za-z0-9._/\-])")
        for p in sorted(topics.rglob("*.md")):
            try:
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if rx.search(text):
                out.add(p.relative_to(repo).as_posix())
    return sorted(out)


@contextlib.contextmanager
def _maybe_lock(state_paths: StatePaths, lock: bool) -> Iterator[None]:
    if not lock:
        yield
        return
    with SingleWriterLock(state_paths.lock, _LOCK_LABEL):
        yield


def purge(
    config: Config,
    selector: PurgeSelector,
    *,
    reason: PurgeReason,
    gov: GovernanceConfig | None = None,
    dry_run: bool = False,
    push: bool = False,
    lock: bool = True,
    now: datetime | None = None,
    ids: Iterable[tuple[str, str]] = (),
    audit_covered: bool = True,
) -> PurgeReport:
    """Remove the selected items from the docs repo's whole history, the manifest (and any pre-migration
    ``<db>.pre-v*`` copy), the converter cache, the Teams store, staging and logs; expire reflogs, prune, and
    verify no targeted blob survives.

    Refused (HoldActiveError) while a hold covers an affected source.  ``dry_run`` reports without writing.
    ``push`` force-pushes the rewritten refs only when ``allow_remote`` and a tenant-owned remote exist.
    ``ids`` (source, stable id) are targeted beside the selector: a queued entry's stored aliases, so the
    history walk finds pages kept under an id no manifest links any more (B13 round 28 I93, I109).
    The returned report's ``verified`` must be True; the CLI exits non-zero otherwise.
    """
    gov = gov or load_governance(config.config_path)
    repo = expand(config.docs_repo)
    sp = config.state_paths
    _refuse_bad_dir(governance_dir(sp.root))  # before the rewrite, dry run too (B13 round 28 I88)
    if not dry_run and governance_dir(sp.root).is_dir():
        # the audit trail opened first, as a hold opens it (A79): one that cannot be opened stops the purge
        # before anything is erased, never a rewrite left with no audit line (I88). Only in a governance/
        # that is there: never one made up while the real folder is away, which would stand in its way
        with _audit_appender(sp.root):
            pass
    with _maybe_lock(sp, lock and not dry_run):
        report = _purge_locked(
            config,
            repo,
            sp,
            selector=selector,
            reason=reason,
            gov=gov,
            dry_run=dry_run,
            push=push,
            now=now,
            ids=set(ids),
        )
        if report.verified and audit_covered:  # never on a dry run; the queue's run audits its own (C389)
            _drop_covered(sp.root, selector, report)
        return report


def _purge_locked(
    config: Config,
    repo: Path,
    sp: StatePaths,
    *,
    selector: PurgeSelector,
    reason: PurgeReason,
    gov: GovernanceConfig,
    dry_run: bool,
    push: bool,
    now: datetime | None,
    ids: set[tuple[str, str]] | None = None,
) -> PurgeReport:
    has_repo = (repo / ".git").exists()
    seed = set(ids or ())  # a queued entry's stored aliases (B13 round 28 I93, I109)
    mt = _resolve_manifest(sp.db, selector, seed)
    plan = _Plan(ids={(s, i) for s, i, _r, d in mt.items if not d} | mt.aliases | seed)
    plan.rel_paths |= {(s, r) for s, _i, r, d in mt.items if not d}
    worktrees: list[_Worktree] = []
    taken: dict[str, set[tuple[str, str] | None]] = {}
    legacy_live: set[str] = set()  # B13 round 8 J50: an old-quoted form of a purged path that is a live page
    graph: list[tuple[str, list[str], int]] = []
    hlen = 20
    cat: _CatFile | None = None
    try:
        if has_repo:
            worktrees = _worktrees(repo) if dry_run else _preflight(repo)
            hlen = _hash_len(repo)
            graph = _commit_graph(repo, [w.head for w in worktrees if w.head])
            cat = _CatFile(repo)
            # pass 1 to a fixpoint: a glob match reveals an id whose other (renamed) paths are targets too,
            # and that id's manifest rows make its page paths explicit for the next walk, as pass 2 sees them
            for _ in range(4):
                before = (len(plan.ids), len(plan.target_blobs), len(mt.docs_paths))
                rw = _Rewriter(
                    repo,
                    cat,
                    hlen,
                    selector=selector,
                    explicit_paths=mt.docs_paths,
                    plan=plan,
                    others=mt.others,
                )
                for _sha, _parents, _ts in graph:
                    _, raw = cat.read(_sha)
                    rw.walk(_split_commit(raw)[0])
                if plan.ids - {(s, i) for s, i, _r, d in mt.items if not d} - mt.aliases:
                    mt = _resolve_manifest(sp.db, selector, plan.ids)
                    plan.ids |= {(s, i) for s, i, _r, d in mt.items if not d} | mt.aliases
                if (len(plan.ids), len(plan.target_blobs), len(mt.docs_paths)) == before:
                    # pass 1 decided what pass 2 will: a blob it did not target at a docs path stays in HEAD
                    taken = _taken_paths(
                        rw, [w.head for w in worktrees if w.head], mt.docs_paths | plan.dropped_paths
                    )
                    legacy_live = set(
                        _taken_paths(
                            rw,
                            [w.head for w in worktrees if w.head],
                            {p.replace("`", "'") for p in mt.docs_paths | plan.dropped_paths if "`" in p},
                        )
                    )
                    break
        affected_sources = sorted(
            {s for s, _ in plan.ids} | ({selector.source_id} if selector.source_id else set())
        )
        holds = blocking_holds(active_holds(sp.root, gov), affected_sources or None)
        _refuse_if_held(holds, "purge")
        docs_paths = sorted(mt.docs_paths | plan.dropped_paths)
        rel_paths = plan.rel_paths | {(s, r) for s, _i, r, _d in mt.items}
        scrubber = _Scrubber(
            docs_paths, plan.ids, rel_paths, standalone_rel_paths=False, live_paths=legacy_live
        )
        # The history's index files keep the lines of a live page at a taken path: by its path, and its own
        # manifest line by its id.  Logs, run errors and ignored files are scrubbed by every path; logs,
        # agentsync's own ignored files (STATE.md) and STATE.md's carried lines also by a bare rel path.
        index_scrubber = _Scrubber(
            [p for p in docs_paths if p not in taken],
            plan.ids,
            rel_paths,
            standalone_rel_paths=False,
            spare_ids={k for ks in taken.values() for k in ks if k is not None},
            live_paths=legacy_live,
        )
        log_scrubber = _Scrubber(
            docs_paths, plan.ids, rel_paths, standalone_rel_paths=True, live_paths=legacy_live
        )
        cache_victims = _cache_entries(expand(config.cache_dir), mt.action_keys, mt.rendered | plan.rendered)
        piece_victims = _piece_victims(
            expand(config.cache_dir), mt.canonical | plan.canonical | _staged_hashes(sp.db, mt.items)
        )
        citing = _topics_citing(repo, sp.db, set(docs_paths))
        items = tuple(sorted(plan.ids))
        if dry_run:
            # the scrubber's needles are the docs paths, the ids and the source paths: with none of them and
            # no blob, no commit changes
            if plan.target_blobs or docs_paths or plan.ids or rel_paths:
                note = f"up to {plural(len(graph), 'commit')} would be rewritten"
            else:
                note = "nothing is targeted: no commit would be rewritten"
            return PurgeReport(
                selector=selector.kind(),
                reason=reason,
                dry_run=True,
                items=items,
                docs_paths=tuple(docs_paths),
                blobs_targeted=len(plan.target_blobs),
                cache_entries_removed=len(cache_victims) + len(piece_victims),
                citing_pages=tuple(citing),
                remote="dry-run",
                notes=(note,),
                taken_paths=tuple(sorted(taken)),
            )
        at = _iso_fine(_now(now))
        notes: list[str] = []
        paths_left: list[str] = []
        result: _RewriteResult | None = None
        survivors: list[str] = []
        unreachable: list[str] = []
        head_tree: str | None = None
        if has_repo and cat is not None and graph:
            rw = _Rewriter(
                repo, cat, hlen, selector=selector, explicit_paths=mt.docs_paths, plan=plan, others=mt.others
            )
            rw.scrubber = index_scrubber
            result = _apply_rewrite(repo, cat, rw, graph, worktrees)
            cat.close()
            cat = None
            touched = _reset_worktrees(
                worktrees, scrubber, owned=log_scrubber, state_sources={s.id for s in config.sources}
            )
            notes += [f"scrubbed ignored file {t}" for t in touched]
            _expire_and_prune(repo)
            targets = plan.target_blobs | result.replaced_blobs
            survivors = surviving_objects(repo, targets)
            unreachable = unreachable_objects(repo)
            head_tree = gitops.head_tree_sha(repo)
            if survivors:
                where = _reachable_blobs_at(repo, set(survivors))
                notes += [
                    f"blob {s[:12]} still reachable at {where.get(s, '(unreferenced)')}" for s in survivors
                ]
            # Belt and braces: a page the manifest attributes to a purged item must be gone from HEAD, and
            # an item whose page paths held blobs in history cannot be "verified" with nothing targeted.
            paths_left = [p for p in sorted(mt.docs_paths) if _in_head(repo, p)]
            notes += [f"{p} still exists in HEAD" for p in paths_left]
            seen = {p for p, blobs in plan.explicit_seen.items() if blobs}
            if seen and not plan.target_blobs:
                paths_left += sorted(seen - set(paths_left))
                notes.append("the item's page paths hold history blobs but none was targeted")
            notes += [
                f"kept blob {b[:12]} at {p}: it names another item (not purged)"
                for p, b in sorted(plan.kept_at_explicit)
                if b not in plan.target_blobs
            ]
            if result.deleted_refs:
                notes.append(
                    f"deleted {plural(len(result.deleted_refs), 'remote-tracking ref')}; "
                    "remotes are NOT purged"
                )
        cmap = result.commit_map if result else {}
        rows = _manifest_apply(
            sp.db,
            mt.items,
            set(docs_paths) - set(taken),
            action_keys=set(mt.action_keys),
            scrubber=scrubber,
            commit_map=cmap,
            squashed=set(),
            tree_sha=head_tree,
            keep_owners=mt.others - plan.ids,
            line_scrubber=log_scrubber,
        )
        for entry in cache_victims:
            _rmtree(entry)
        store = PieceStore.under(expand(config.cache_dir))
        for canonical_sha in piece_victims:
            store.remove(canonical_sha)
        for backup in migration_backups(sp.db):  # a pre-migration copy still holds the purged rows
            backup.unlink(missing_ok=True)
            notes.append(f"deleted the pre-migration manifest copy {backup.name}")
        for source_id, month in mt.teams_months:
            with contextlib.suppress(FileNotFoundError):
                (sp.teams_store / source_id / f"{month}.json").unlink()
        if sp.staging.is_dir():
            for child in sp.staging.iterdir():
                _rmtree(child)
        scrubbed, unscrubbable = _scrub_logs([expand(config.log_dir), sp.logs], log_scrubber)
        notes += [f"cannot scrub compressed log {p}: delete it" for p in unscrubbable]
        remote = "disabled"
        push_failed = False
        if has_repo:
            names = _git_text(repo, "remote").split()
            if push and result is not None:
                # the local erasure is done: a push that fails must not lose the suppressions and the audit
                # line below, or the next sync can bring the content back
                try:
                    remote = push_rewritten(repo, gov, result.old_refs)
                except GovernanceError as exc:
                    remote = f"push failed, remote state unknown: {exc}"
                    push_failed = True
            elif names:
                remote = f"not pushed: remote(s) {', '.join(sorted(names))} still hold the purged history"
            else:
                remote = "no-remote"
        suppressed: list[str] = []  # the content hashes the list gets, audited by their sha256 (C402)
        if reason is not PurgeReason.UPSTREAM_DELETED:
            # Erasure / DLP / label escalation / operator: the content must not come back while it exists
            # upstream -- by id (every alias), by exact source path (a safe-save gets a new id at the same
            # path) and by canonical hash (a copy under another name).
            globs = [(selector.source_id or "", selector.path_glob)] if selector.path_glob else []
            suppressed = sorted(h for h in mt.canonical | plan.canonical if h and h != _EMPTY_SHA256)
            _add_suppressions(
                sp.root,
                plan.ids,
                globs,
                paths=sorted({(s, r) for s, _i, r, d in mt.items if not d} | plan.rel_paths),
                canonical=suppressed,
            )
        report = PurgeReport(
            selector=selector.kind(),
            reason=reason,
            dry_run=False,
            items=items,
            docs_paths=tuple(docs_paths),
            commits_rewritten=sum(1 for o, n in cmap.items() if o != n),
            blobs_targeted=len(plan.target_blobs),
            survivors=tuple(survivors),
            unreachable_left=len(unreachable),
            paths_left=tuple(paths_left),
            cache_entries_removed=len(cache_victims) + len(piece_victims),
            manifest_rows_removed=rows,
            files_scrubbed=tuple(scrubbed),
            citing_pages=tuple(citing),
            remote=remote,
            notes=tuple(notes),
            taken_paths=tuple(sorted(taken)),
            push_failed=push_failed,
        )
        _audit_purge(
            sp.root,
            at=at,
            selector=selector,
            reason=reason,
            items=mt.items,
            plan=plan,
            docs_paths=docs_paths,
            report=report,
            canonical=suppressed,
        )
        if not report.verified:
            log.error(
                "governance: purge NOT verified: %d surviving object(s)", len(survivors) + len(unreachable)
            )
        return report
    finally:
        if cat is not None:
            cat.close()


def _audit_purge(
    state_dir: Path,
    *,
    at: str,
    selector: PurgeSelector,
    reason: PurgeReason,
    items: Sequence[tuple[str, str, str, bool]],
    plan: _Plan,
    docs_paths: Sequence[str],
    report: PurgeReport,
    canonical: Sequence[str] = (),
) -> None:
    """One ``purge`` line per item and the ``purge-summary`` line. The summary's ``canonical_sha256s`` is the
    sha256 of each content hash the purge put on the suppression list (none for an upstream deletion), never
    the hash itself: :func:`lost_suppressions` finds one the list lost, and :func:`audited_suppressions` keeps
    a copy of the content out without the list (B13 round 30 C402, C401; ruling 33)."""
    rel_by_id = {(s, i): r for s, i, r, _d in items}
    for source_id, stable_id in sorted(plan.ids):
        rel = rel_by_id.get((source_id, stable_id))
        append_audit(
            state_dir,
            {
                "action": "purge",
                "at": at,
                "path_sha256": _sha(rel) if rel is not None else None,
                "reason": reason.value,
                "source_id": source_id,
                "stable_id_sha256": _sha(stable_id),
            },
        )
    append_audit(
        state_dir,
        {
            "action": "purge-summary",
            "at": at,
            "blobs": report.blobs_targeted,
            "canonical_sha256s": sorted({_sha(h) for h in canonical}),
            "commits_rewritten": report.commits_rewritten,
            "docs_path_sha256": sorted(_sha(p) for p in docs_paths),
            "reason": reason.value,
            "selector_kind": selector.kind(),
            "selector_sha256": selector.fingerprint(),
            # the source it was narrowed to (None: every source), so the replay never reads a docs glob
            # narrowed to another source as erasing an item of this one (B13 round 31 C561; ruling 46)
            "source_id": selector.source_id,
            "verified": report.verified,
        },
    )
    record_purges(state_dir)  # outside governance/, after its audit lines (B13 round 30 C381; ruling 34)


_LISTED_STATES = ("live", "dataless")
"""Row states of a file the source still has (``RowState.LIVE``, ``RowState.DATALESS``)."""


KEPT_REASONS = (PurgeReason.UPSTREAM_DELETED, PurgeReason.LABEL_ESCALATION)
"""The reasons :func:`_kept_why` judges: the cycle queues both for a file that may be listed again later."""


def unjudged_note(check: str = "state_dir.manifest") -> str:
    """Why the queue keeps an ``upstream-deleted`` or ``label-escalation`` entry while the manifest cannot be
    read (:func:`_unjudged`): run blind, it erased a current page and its history (B13 round 26 E25; ruling
    14). ``check`` is the status line that FAILs the state file there (:func:`_unjudged_check`): a 0000
    manifest's is state_dir.files, never a state_dir.manifest line status does not print (B13 round 27 P24,
    P46; ruling 17)."""
    return (
        "not judged: agentsync's state file is missing or unreadable, so nothing says whether its file is "
        f"listed or published again; it stays queued until the {check} [FAIL] line is fixed"
    )


UNJUDGED_NOTE = unjudged_note()
""":func:`unjudged_note` of a manifest lost, not a file or damaged (its state_dir.manifest FAIL)."""

UNJUDGED_PURGES = (
    "queued purges wait on agentsync's state file: the state_dir.manifest [FAIL] line says what to do first; "
    f"`{AGENTSYNC_BIN} purge --queue` refuses until then"
)
"""The note after a count of two or more :func:`unjudged_note` entries in the loop, status, doctor and
STATE.md (:func:`unjudged_purges`): no wait and no invitation to ``purge --queue``, which refuses over a lost,
misplaced or unreadable manifest (ruling 14; B13 round 27 P24), and never :data:`KEPT_ESCALATIONS`' words,
which claim a label policy no read confirmed."""


def unjudged_purges(n: int, check: str = "state_dir.manifest") -> str:
    """``n`` :func:`unjudged_note` entries, counted with agreement ("1 queued purge waits", never "1 queued
    purge(s) wait": B13 round 27 P118), naming ``check``, the FAIL that is there (P24, P46)."""
    if n == 1:
        return (
            f"1 queued purge waits on agentsync's state file: the {check} [FAIL] line says what to do first; "
            f"`{AGENTSYNC_BIN} purge --queue` refuses until then"
        )
    return f"{n} {UNJUDGED_PURGES}".replace("state_dir.manifest", check, 1)


NEW_START_NOTE = (
    "not judged yet: no sync has built the manifest, so nothing says whether its file is listed or published "
    "again; it stays queued until the next sync builds the manifest"
)
"""Why the queue keeps an ``upstream-deleted`` or ``label-escalation`` entry with no manifest there and none
lost: the person's new start (heartbeat.json moved aside), since only a sync with a manifest queues these, so
an earlier manifest judged it. Run before the next sync, a purge erased a page whose file was still listed
(B13 round 27 P40; ruling 17)."""


def new_start_purges(n: int) -> str:
    """``n`` :data:`NEW_START_NOTE` entries: no wait and no invitation, the next sync first (P40)."""
    waits, them = ("waits", "it") if n == 1 else ("wait", "them")
    return (
        f"{plural(n, 'queued purge')} {waits} for the next sync to build the manifest (a new start): "
        f"`{AGENTSYNC_BIN} purge --queue` leaves {them} queued until then; run `{AGENTSYNC_BIN} sync` first"
    )


SCHEMA_NOTE = (
    "not judged yet: agentsync's state file is not yet at the schema this build reads (an upgrade the next "
    "sync finishes), so this read does not say whether its file is listed or published again; it is judged "
    "after the next sync"
)
"""Why the setup report's read-only split (:func:`partition_queue_ro`) keeps an ``upstream-deleted`` or
``label-escalation`` entry over a manifest an older build left, which only a sync's open migrates (B13 round
30 C394): never :func:`unjudged_note`'s "missing or unreadable", which no status line FAILs there."""

BUSY_NOTE = (
    "not judged this time: agentsync's state file changed while it was read (a sync is writing it), so this "
    "read does not say whether its file is listed or published again; it is judged the next time"
)
"""Why :func:`partition_queue_ro` keeps such an entry when the manifest changed under every read
(``manifest.ManifestBusyError``; C394)."""


def schema_purges(n: int) -> str:
    """``n`` :data:`SCHEMA_NOTE` entries, counted with agreement: judged after the next sync (C394)."""
    waits, they = ("waits", "it is") if n == 1 else ("wait", "they are")
    return (
        f"{plural(n, 'queued purge')} {waits} for the next sync to bring agentsync's state file to this "
        f"build's schema; {they} judged after it: run `{AGENTSYNC_BIN} sync`"
    )


def busy_purges(n: int) -> str:
    """``n`` :data:`BUSY_NOTE` entries, counted with agreement: judged the next time (C394)."""
    was, they = ("was", "it is") if n == 1 else ("were", "they are")
    return (
        f"{plural(n, 'queued purge')} {was} not judged this time: agentsync's state file changed while it "
        f"was read (a sync is writing it); {they} judged the next time"
    )


UNRESOLVED_HEAD = "kept until its id is found: "
"""The first words of :func:`unresolved_note`, by which :func:`kept_lines` and the CLI count it."""


def unresolved_note(q: QueuedPurge) -> str:
    """Why the queue keeps an ``upstream-deleted`` or ``label-escalation`` entry when the current manifest
    holds nothing for its source, id and stored aliases (no row, page, tombstone or alias): queued before a
    new start replaced the manifest that named it, or found by the queue's own run to reach nothing in the
    docs history (:func:`run_purge_queue`).  Run blind, it targeted nothing, read VERIFIED and dropped its
    only record, while the page's history stayed under the id the lost manifest's alias had linked (B13 round
    27 P112; ruling 17).  ``purge --queue`` looks for its id in history and runs it once it finds one (B13
    round 28 I93).  By hand, a purge by the page's own id keeps another file's live page at that path; a
    purge by the path erases every page ever there, a restored file's live page too, so it is the last
    resort.  A preview's note is the run's: ``--forget`` looks the entry up itself, so a preview that found
    nothing and recorded nothing leaves it the same act (B13 round 31 C565, after round 30 C371)."""
    sel = q.selector
    where = f"mirror/{sel.source_id}/" if sel.source_id else "mirror/"
    forget = f"`{AGENTSYNC_BIN} purge --queue --forget id={sel.stable_id} --source {sel.source_id}`"
    why = q.reason.value  # the queued run's own reason, so a by-hand run suppresses as it would (C193)
    return (
        f"{UNRESOLVED_HEAD}nothing in the manifest names it (a new start replaced the one that recorded its "
        "file's page, or an older copy was put back), so `purge --queue` keeps it until it finds its id in "
        "the docs history; if none is found it stays queued. To erase the page by hand, find it with "
        f"`git log --all --name-only -- {where}` in the docs repo and run "
        f"`{AGENTSYNC_BIN} purge id=<the page's id> --source <its source> --reason {why}` with the id in the "
        f"page's front matter, which keeps another file's live page at that path; `{AGENTSYNC_BIN} purge "
        f"docs=<page path> --reason {why}` is the last resort, for a page that id run targets nothing of. A "
        f"run takes off the queue only what history names: once no page is left, {forget} "
        "takes this entry off, with an audit line"
    )


def unresolved_purges(n: int) -> str:
    """``n`` :func:`unresolved_note` entries, counted with agreement (P112, P118; B13 round 28 I93), a
    preview's as a run's (C565). The by-hand purge takes the page's id and the forget the queued id, named
    apart: for an entry kept until its id is found the two always differ (B13 round 31 C557, after C378)."""
    is_, its, it, stays = ("is", "its", "it", "stays") if n == 1 else ("are", "their", "they", "stay")
    return (
        f"{plural(n, 'queued purge')} {is_} kept until `{AGENTSYNC_BIN} purge --queue` finds {its} id in the "
        f"docs history; if none is found {it} {stays} queued (nothing in the manifest names {it} after a new "
        f"start or a restored copy); `{AGENTSYNC_BIN} purge id=<the page's id> --source <its source> "
        "--reason <its reason>` (the id in the page's front matter) erases a page by hand (each entry's "
        "reason is on its line when a queue run keeps it), and once no page is left "
        f"`{AGENTSYNC_BIN} purge --queue --forget id=<the queued id> --source <its source>` takes an entry "
        "off, with an audit line (the entry's own line from a queue run gives it with the queued id filled "
        "in)"
    )


UNLISTED_HEAD = "not judged yet: no sync since the new start has listed source "
"""The first words of :func:`unlisted_note`, by which :func:`kept_lines`, the queue's run and the report
count it (B13 round 29 C201; ruling 25)."""


def unlisted_note(q: QueuedPurge, config: Config | None = None) -> str:
    """Why the queue keeps an entry queued before the new start whose source no sync since has listed in full
    (no sources row, or no ``last_full_run_id``) while the manifest holds nothing for it: nothing says whether
    its file is still there, so it is never probed, run or invited (B13 round 29 C201: a sync that skipped the
    source, or died after it began, let ``purge --queue`` erase its current page). A source no sync lists (not
    in sources.toml, or paused) says so and names the by-hand purge with the entry's own reason."""
    sel = q.selector
    src = next((x for x in config.sources if x.id == sel.source_id), None) if config is not None else None
    never = None
    if config is not None and src is None:
        never = "it is not in sources.toml"
    elif src is not None and not src.is_live:
        never = f"it is {src.state.value}"
    if never is None:
        return (
            f"{UNLISTED_HEAD}{sel.source_id} in full, so nothing says whether its file is still there; it "
            "stays queued until one does"
        )
    return (
        f"{UNLISTED_HEAD}{sel.source_id}, and none will ({never}), so nothing judges it; to erase its page "
        f"by hand, run `{AGENTSYNC_BIN} purge id={sel.stable_id} --source {sel.source_id} --reason "
        f"{q.reason.value}`"
    )


def unlisted_purges(n: int) -> str:
    """``n`` :func:`unlisted_note` entries of sources a sync will list, counted with agreement: no wait and no
    invitation, a sync that lists the source first (C201)."""
    waits, its, them = ("waits", "its", "it") if n == 1 else ("wait", "their", "them")
    return (
        f"{plural(n, 'queued purge')} {waits} for a sync to list {its} source in full since the new start: "
        f"`{AGENTSYNC_BIN} purge --queue` leaves {them} queued until then"
    )


NOT_LOOKED_UP = "not looked up yet"
"""What a queued entry from before the new start is once its source is listed and the manifest holds nothing
for it, until a queue run probes the docs history for its id: runnable, so the WAITING ON YOU line and the
governance.purge_queue warn invite the dry run first, and a hold suspends it as any queued entry
(:attr:`QueueSplit.not_looked_up`; B13 round 29 C102, C124; ruling 25)."""


def looked_up_words(not_looked_up: Sequence[QueuedPurge], queued: Sequence[QueuedPurge]) -> str:
    """The clause the queued purges' invitation adds for the ones :data:`NOT_LOOKED_UP` among ``queued``
    (those a hold left runnable), after "writes nothing" in the loop's wait and after status's "N purge
    requests queued (...)": each actor named, since status names no dry run before it, so the dry run looks
    each id up in the docs history and ``purge --queue`` leaves queued one whose id is found nowhere; "" when
    there is none (C102, C124; B13 round 30 C318, ruling 43)."""
    n = sum(1 for q in queued if any(q is u for u in not_looked_up))
    if not n:
        return ""
    if n == 1:
        return (
            "; for the 1 from before the new start, the dry run looks its id up in the docs history, and "
            f"`{AGENTSYNC_BIN} purge --queue` leaves it queued if that id is found nowhere"
        )
    return (
        f"; for the {n} from before the new start, the dry run looks their ids up in the docs history, and "
        f"`{AGENTSYNC_BIN} purge --queue` leaves queued any whose id is found nowhere"
    )


def _unjudged_check(db: Path) -> str:
    """The status line that FAILs a manifest no queued purge can be judged over: state_dir.files for a
    regular file this account cannot read and write (its mode), else state_dir.manifest (lost, not a file,
    damaged) (B13 round 27 P24: the words named a state_dir.manifest line status never printed)."""
    try:
        st = db.stat()
    except OSError:
        return "state_dir.manifest"
    if stat.S_ISREG(st.st_mode) and not os.access(db, os.R_OK | os.W_OK):
        return "state_dir.files"
    from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

    if doctor.side_not_a_file_at(db) is not None:  # a -wal or -shm that is not a file: its files line
        return "state_dir.files"
    return "state_dir.manifest"


def _unjudged(db: Path) -> bool:
    """Whether no queued ``upstream-deleted`` or ``label-escalation`` entry can be judged because the manifest
    is lost from a Mac that has synced (``manifest.manifest_lost``), or something other than a regular file
    is there (a folder, a fifo, a socket, a link loop or through a file, a link to nothing whose folder no
    sync can use), judged by stat so nothing opens a fifo. A plain missing manifest with no heartbeat record,
    or a link to nothing in a folder the next sync creates the file through, is the person's new start
    (:data:`NEW_START_NOTE`; B13 round 26 E25, round 27 P40, P46)."""
    if manifest_lost(db):
        return True
    try:
        st = db.stat()
    except FileNotFoundError:
        if not os.path.lexists(db):
            return False
        from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module (through cycle)

        return doctor.dangling_into_unusable(db) is not None
    except OSError:  # a loop, a link through a file, a folder above it this account cannot search
        return True
    return not stat.S_ISREG(st.st_mode)


def _first_run_started(conn: sqlite3.Connection) -> str | None:
    """``started_at`` of this manifest's first run, or None when it records none."""
    row = conn.execute("SELECT MIN(started_at) FROM runs").fetchone()
    return None if row is None or row[0] is None else str(row[0])


def _queued_before(q: QueuedPurge, started: str | None) -> bool:
    """Whether ``q`` was queued before ``started`` (a manifest's first run), both UTC ISO-8601; False when
    either is missing or does not parse."""
    if not started or not q.enqueued_at:
        return False
    try:
        queued = datetime.fromisoformat(q.enqueued_at.replace("Z", "+00:00"))
        first = datetime.fromisoformat(started.replace("Z", "+00:00"))
    except ValueError:
        return False
    # a stamp with no zone (hand-edited, another writer) is UTC, as every stamp agentsync writes is: comparing
    # a naive one with an aware one raised TypeError through status and the loop (P112's reviewer)
    queued, first = (t if t.tzinfo else t.replace(tzinfo=_UTC) for t in (queued, first))
    return queued < first


def _after_new_start(
    conn: sqlite3.Connection,
    m: _ManifestRead,
    q: QueuedPurge,
    started: str | None,
    config: Config | None = None,
) -> str | None:
    """How the split after a new start judges ``q``, an entry the cycle queues (a source + id selector) that
    was queued before this manifest's first run, or that the queue's last run found nothing for
    (``found_nothing``), while the manifest holds nothing for it or its stored aliases (no row, page,
    tombstone or alias: :func:`_resolve_read`); None for any other entry. Read-only and no git (B13 round 29
    ruling 25): :func:`unresolved_note` once a run found nothing (P112); :func:`unlisted_note` while no sync
    since has listed its source in full (C201); else :data:`NOT_LOOKED_UP` (C102, C124), which the queue's
    run probes in history first (B13 round 28 I93, I109)."""
    sel = q.selector
    if q.reason not in KEPT_REASONS or not (sel.source_id and sel.stable_id) or sel.docs_glob:
        return None
    if not (q.found_nothing or _queued_before(q, started)):
        return None
    mt = _resolve_read(conn, m, sel, _stored_ids(q))
    if mt.items or mt.docs_paths or mt.aliases:
        return None
    # the source first: a found_nothing mark from before the new start must never send the run to probe and
    # erase the page of a file no sync since has listed (B13 round 29 C201, its review)
    if _source_unlisted(conn, sel.source_id):
        return unlisted_note(q, config)
    if q.found_nothing:
        return unresolved_note(q)
    return NOT_LOOKED_UP


def _source_unlisted(conn: sqlite3.Connection, source_id: str) -> bool:
    """Whether no pass over this manifest has listed ``source_id`` in full: no sources row (a run that died
    after it began), or no ``last_full_run_id`` (a pass that skipped it or did not complete) (C201)."""
    row = conn.execute("SELECT last_full_run_id FROM sources WHERE source_id = ?", (source_id,)).fetchone()
    return row is None or row[0] is None


def _stored_ids(q: QueuedPurge) -> set[tuple[str, str]]:
    """``q``'s stored aliases as (source, id), the ids a purge of it targets beside its selector."""
    sid = q.selector.source_id
    return {(sid, a) for a in q.aliases} if sid else set()


def _kept_queued(db: Path, q: QueuedPurge, config: Config | None = None) -> str:
    """Why the queue must not run ``q`` now, or "" (:func:`_kept_why` over a fresh read of the manifest);
    :func:`unjudged_note` when the manifest is lost, not a file or unreadable, :data:`NEW_START_NOTE` when
    there is none (the new start), :func:`unresolved_note` when the manifest that replaced the one it was
    queued under holds nothing for it, never "", which ran the entry blind (B13 round 26 E25; round 27 P40,
    P112)."""
    if q.reason not in KEPT_REASONS:
        return ""
    db = expand(db)
    if _unjudged(db):
        return unjudged_note(_unjudged_check(db))
    if not os.path.exists(db):  # noqa: PTH110 - never Path.exists, which raises in a shut folder
        return NEW_START_NOTE
    try:
        Manifest(db).close()  # schema/version check; raises ManifestSchemaError on a mismatch
        conn = _connect(db)
        try:
            if _first_run_started(conn) is None:
                # a manifest no sync has run over (add-source, init or a dry run made it after the new start)
                # is the new start's, never one that holds no such file (B13 round 28 I61)
                return NEW_START_NOTE
            return _kept_why(conn, _read_manifest(conn), q, config=config)
        finally:
            conn.close()
    except (AgentSyncError, sqlite3.Error):  # its cause is said once per run (_unjudged_cause; P25)
        return unjudged_note(_unjudged_check(db))


def _unjudged_cause(db: Path) -> str:
    """Why no queued purge could be judged, in words, the file by its name: never a selector's repr or the
    full path under the home, which a WARNING per entry printed twice over (B13 round 27 P25)."""
    name = db.name
    try:
        st = db.stat()
    except FileNotFoundError:
        return f"{name} in the state folder is missing"
    except OSError as exc:
        return f"{name} in the state folder cannot be reached ({(exc.strerror or 'refused').lower()})"
    if not stat.S_ISREG(st.st_mode):
        return f"{name} in the state folder is not a regular file"
    try:
        Manifest(db).close()
    except (AgentSyncError, sqlite3.Error) as exc:
        cause = exc.__cause__ if isinstance(exc.__cause__, OSError) else exc
        if isinstance(cause, OSError) and cause.strerror:
            return f"{name} in the state folder cannot be opened ({cause.strerror.lower()})"
        if isinstance(exc, sqlite3.Error):
            return f"{name} in the state folder cannot be read ({exc})"
        return f"{name} in the state folder cannot be read"
    return f"{name} in the state folder cannot be read"


def _kept_why(
    conn: sqlite3.Connection,
    m: _ManifestRead,
    q: QueuedPurge,
    state: Mapping[tuple[str, str], str] | None = None,
    *,
    config: Config | None = None,
) -> str:
    """Why the queue must not run ``q`` now, or "".

    An ``upstream-deleted`` entry is queued as its row becomes a tombstone, and a file that came back is
    listed again: under the queued id, or under a later one the queued id is an alias of (a re-key), which a
    purge follows.  Run, the entry would erase that file's page and history.  A ``label-escalation`` entry is
    queued as its row becomes refused, and a file the label policy no longer refuses (the rule was loosened,
    or the label taken off) is published again, its row live or online-only (B13 round 6 G30).  Run, the
    entry would erase that current page and suppress the file, so it never syncs again.  A row that is
    quarantined or refused does not stop either: after a file comes back refused, the queued purge is the
    only thing that erases its earlier text from history, so a rule added back makes the entry runnable
    again.  DLP, erasure and operator entries erase live content on purpose and are never judged here.
    ``state`` (each row's state) saves a caller that judges many entries a pass over the rows per entry."""
    if q.reason not in KEPT_REASONS:
        return ""
    if state is None:
        state = {(r["source_id"], r["stable_id"]): r["state"] for r in m.rows}
    # a row under a stored alias is the same file: a restored older manifest lists it under its retired id,
    # and a run seeded with that id would erase its page (B13 round 28 I109)
    mt = _resolve_read(conn, m, q.selector, _stored_ids(q))
    listed = [(s, i) for s, i, _r, is_dir in mt.items if not is_dir and state.get((s, i)) in _LISTED_STATES]
    note = _kept_note(q, listed)
    if not note:  # after a new start (B13 round 27 P112; round 29 C201): one not looked up yet runs, probed
        after = _after_new_start(conn, m, q, _first_run_started(conn), config)
        note = "" if after in (None, NOT_LOOKED_UP) else str(after)
    return note


def _kept_listed(
    s: str,
    sid: str,
    info: Mapping[tuple[str, str], tuple[str, bool]],
    alias_to_current: Mapping[tuple[str, str], str],
    aliases: Sequence[str] = (),
) -> list[tuple[str, str]]:
    """The listed files a ``source_id`` + ``stable_id`` selector (no ``docs_glob``) names, by lookup: the rows
    :func:`_resolve_read` selects for that shape are the queued id and the id it is an alias of (a re-key),
    and the same for each of the entry's stored ``aliases`` (B13 round 28 I109), and nothing else.  ``info``
    maps each row to (state, is_dir)."""
    cands: list[tuple[str, str]] = []
    for i in (sid, *aliases):
        for k in ((s, i), (s, alias_to_current.get((s, i), i))):
            if k not in cands:
                cands.append(k)
    return [k for k in cands if k in info and not info[k][1] and info[k][0] in _LISTED_STATES]


def _kept_note(q: QueuedPurge, listed: Sequence[tuple[str, str]]) -> str:
    """:func:`_kept_why`'s note for the listed files ``q`` names, or "" when none is listed."""
    if not listed:
        return ""
    sid = q.selector.stable_id
    earlier = sum(1 for _s, i in listed if i in q.aliases and i != sid)  # a restored copy's row (I109)
    later = sum(1 for _s, i in listed if i != sid and i not in q.aliases) if sid else 0
    via = "".join(
        f", {n} of them under {when} id" for n, when in ((later, "a later"), (earlier, "an earlier")) if n
    )
    rows = plural(len(listed), "row")
    if q.reason is PurgeReason.LABEL_ESCALATION:
        return (
            f"stays queued: the label policy no longer refuses the file and its page is current again "
            f"({rows}{via}); running it would erase that page and stop the file syncing. "
            "`purge --queue` skips it while the file is published, and runs it if the policy refuses the "
            f"file again; `{AGENTSYNC_BIN} purge path=<its path> --source <its source> --reason "
            "label-escalation` erases it anyway"
        )
    return (
        f"stays queued: the manifest lists the file as live or online-only ({rows}{via}); "
        "an upstream deletion is not run against a listed file; a later `purge --queue` runs it once the "
        "file is gone"
    )


_SAID_UNJUDGED: set[tuple[str, str]] = set()
"""The (manifest path, cause) pairs :func:`partition_purges` warned of in this process (B13 round 28 I43)."""


@dataclass(frozen=True, slots=True)
class QueueSplit:
    """:func:`partition_queue`: ``runnable`` (what a ``purge --queue`` runs; among them ``not_looked_up``,
    entries from before the new start a run probes in history first, C102, C124) and ``kept``, each with
    why (among them the :data:`UNLISTED_HEAD` and :data:`UNRESOLVED_HEAD` ones). One split every reader takes
    by name (B13 round 29 ruling 25)."""

    runnable: list[QueuedPurge]
    kept: list[tuple[QueuedPurge, str]]
    not_looked_up: list[QueuedPurge] = field(default_factory=list)


def partition_purges(
    state_paths: StatePaths, queue: Sequence[QueuedPurge] | None = None, *, config: Config | None = None
) -> tuple[list[QueuedPurge], list[tuple[QueuedPurge, str]]]:
    """:func:`partition_queue`'s runnable and kept entries."""
    split = partition_queue(state_paths, queue, config=config)
    return split.runnable, split.kept


def partition_queue(
    state_paths: StatePaths, queue: Sequence[QueuedPurge] | None = None, *, config: Config | None = None
) -> QueueSplit:
    """The queued purges (``queue``, default the queue file) a ``purge --queue`` would run, and the ones it
    keeps queued with why: an upstream deletion of a file the manifest lists again, or a label escalation of a
    file the policy publishes again (:func:`_kept_why`, the rule the run itself applies).  It opens the
    manifest read-write, as a ``Manifest`` does, so it may migrate it (the CLI, status, the loop and the
    cycle); :func:`partition_queue_ro` is the same judge over a read that writes nothing (B13 round 30
    ruling 36).  The manifest is read once, and an entry the cycle queues (a source + id selector) is judged
    by lookup, so the cost is rows + entries, not their product.  A manifest that is lost, not a file or
    unreadable keeps those entries with :data:`UNJUDGED_NOTE`, never runnable (B13 round 26 E25: run blind,
    one erased a current page and its history); and with the manifest lost ``purge`` refuses outright, so
    every other entry is kept with that note too and nothing invites the run (ruling 14). Under
    ``manifest.read_only_reads`` (the setup report's hooks) it is :func:`partition_queue_ro`'s split (B13
    round 31 ruling 52, C560)."""
    if reads_only():
        return partition_queue_ro(state_paths, queue, config=config)
    entries = pending_purges(state_paths.root) if queue is None else list(queue)
    db = expand(state_paths.db)
    early = _queue_unopened(entries, db)
    if early is not None:
        return early
    try:
        Manifest(db).close()
        conn = _connect(db)
        try:
            return _judge_queue(conn, entries, config)
        finally:
            conn.close()
    except (AgentSyncError, sqlite3.Error):
        cause = _unjudged_cause(db)
        key = (str(db), cause)
        # once per manifest and cause in a process: status reads the queue in four places, and printed the
        # same timestamped WARNING four times before its NEXT (B13 round 28 I43); the rest at DEBUG
        (log.debug if key in _SAID_UNJUDGED else log.warning)(
            "governance: cannot tell which queued purges stay queued: %s", cause
        )
        _SAID_UNJUDGED.add(key)
        return QueueSplit(*_unjudged_split(entries, unjudged_note(_unjudged_check(db))))


def partition_queue_ro(
    state_paths: StatePaths,
    queue: Sequence[QueuedPurge] | None = None,
    *,
    config: Config | None = None,
    timeout: float = 0.5,
) -> QueueSplit:
    """:func:`partition_queue` for a reader that must write nothing, the setup report (B13 round 30 ruling 36,
    C394: one report run migrated the manifest, chmodded it 0600, switched it to WAL, cleared its converter
    cache index and left a ``.pre-v1`` copy). The same early returns and the same judge, over
    :func:`manifest.read_only_snapshot`, never a migration, and nothing is logged. What it cannot judge keeps
    the judged entries with a note that is true of why (C394): :data:`SCHEMA_NOTE` for a manifest an older
    build left, before the next sync migrates it, or one without a table a ``Manifest`` adds on open;
    :data:`BUSY_NOTE` for one that changed under every read (a sync writing it); :func:`unjudged_note` for one
    that read cannot open, at a newer schema, or that sqlite refuses (the FAIL status prints)."""
    entries = pending_purges(state_paths.root) if queue is None else list(queue)
    db = expand(state_paths.db)
    early = _queue_unopened(entries, db)
    if early is not None:
        return early
    note = ""
    try:
        conn = read_only_snapshot(db, timeout)
        if conn is not None:
            try:
                conn.row_factory = sqlite3.Row
                note = _schema_note(conn, db)
                if not note:
                    return _judge_queue(conn, entries, config)
            finally:
                conn.close()
    except ManifestBusyError:
        note = BUSY_NOTE
    except (AgentSyncError, sqlite3.Error, OSError):
        note = ""
    if note not in (SCHEMA_NOTE, BUSY_NOTE):
        note = unjudged_note(_unjudged_check(db))
    return QueueSplit(*_unjudged_split(entries, note))


_JUDGED_TABLES = frozenset(
    {
        "meta",
        "runs",
        "sources",
        "items",
        "outputs",
        "tombstones",
        "item_aliases",
        "redacted_items",
        "run_changes",
    }
)
"""The tables a manifest at :data:`MANIFEST_SCHEMA_VERSION` holds that :func:`_judge_queue` reads, or that a
``Manifest`` adds on open (``_ensure_aliases``): without one, the read-only split does not judge."""


def _schema_note(conn: sqlite3.Connection, db: Path | None = None) -> str:
    """ "" when ``conn``'s manifest is at this build's schema version with every table the judge reads, so a
    read-only split judges it as a migrated one would; else why not: :data:`SCHEMA_NOTE` for no table yet or
    an older version (the next sync's open creates or migrates it) or a table missing (that open creates
    it), and :data:`UNJUDGED_NOTE` for what ``Manifest`` refuses, by its own check
    (``manifest.check_not_newer``: a manifest or converter key schema version that is newer, missing or not
    an integer) or no meta table beside other tables, where the judge accepted a newer key schema (B13 round
    32 C668; ruling 70). An older key schema is judged as it is: it only clears the cache index, which the
    judge never reads (C560)."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not tables:
        return SCHEMA_NOTE
    if "meta" not in tables:
        return UNJUDGED_NOTE
    try:
        version, _key = check_not_newer(conn, Path("manifest.sqlite") if db is None else db)
    except ManifestSchemaError:
        return UNJUDGED_NOTE
    if version < MANIFEST_SCHEMA_VERSION or not tables >= _JUDGED_TABLES:
        return SCHEMA_NOTE
    return ""


def _queue_unopened(entries: list[QueuedPurge], db: Path) -> QueueSplit | None:
    """The split :func:`partition_queue` and :func:`partition_queue_ro` give before any open: a lost manifest
    keeps every entry, a queue with nothing to judge runs whole, a manifest that is not a file or not there
    yet keeps the judged entries with why; None when the manifest must be read."""
    if entries and manifest_lost(db):
        return QueueSplit([], [(q, UNJUDGED_NOTE) for q in entries])
    if all(q.reason not in KEPT_REASONS for q in entries):
        return QueueSplit(entries, [])
    if _unjudged(db):
        return QueueSplit(*_unjudged_split(entries, unjudged_note(_unjudged_check(db))))
    if not os.path.exists(db):  # noqa: PTH110 - the new start: judged by the next sync's manifest (P40)
        return QueueSplit(*_unjudged_split(entries, NEW_START_NOTE))
    return None


def _judge_queue(conn: sqlite3.Connection, entries: list[QueuedPurge], config: Config | None) -> QueueSplit:
    """The one judge of :func:`partition_queue` and :func:`partition_queue_ro` over an open manifest
    (``conn``, rows by name): it only reads. Raises what sqlite raises."""
    started = _first_run_started(conn)
    if started is None:  # no sync has run over it: the new start's (B13 round 28 I61)
        return QueueSplit(*_unjudged_split(entries, NEW_START_NOTE))
    m = _read_manifest(conn)
    # One pass over the rows for every entry: the cycle queues one source + id selector per confirmed
    # deletion, so a moved folder fills the queue, and status, doctor, the loop and STATE.md read it.
    info = {(r["source_id"], r["stable_id"]): (r["state"], bool(r["is_dir"])) for r in m.rows}
    state = {k: st for k, (st, _d) in info.items()}
    unprobed: list[QueuedPurge] = []
    whys: list[str] = []
    for q in entries:
        sel = q.selector
        if q.reason in KEPT_REASONS and sel.source_id and sel.stable_id and not sel.docs_glob:
            why = _kept_note(
                q, _kept_listed(sel.source_id, sel.stable_id, info, m.alias_to_current, q.aliases)
            )
            if not why and not any((sel.source_id, i) in info for i in (sel.stable_id, *q.aliases)):
                # no row under its id or a stored alias (a row: resolvable; P112, I109, C201, C102)
                after = _after_new_start(conn, m, q, started, config)
                if after == NOT_LOOKED_UP:
                    unprobed.append(q)
                why = "" if after in (None, NOT_LOOKED_UP) else str(after)
            whys.append(why)
        else:
            whys.append(_kept_why(conn, m, q, state, config=config))
    return QueueSplit(
        [q for q, why in zip(entries, whys, strict=True) if not why],
        [(q, why) for q, why in zip(entries, whys, strict=True) if why],
        unprobed,
    )


KEPT_PURGES = (
    "upstream deletions stay queued while their file is listed again; once the file is gone, they wait for "
    f"`{AGENTSYNC_BIN} purge --queue` like any queued purge"
)
"""The note after a count of two or more kept upstream deletions (:func:`partition_purges`) in the loop,
status, doctor and STATE.md (:func:`kept_purges`): no ``purge --queue`` clears them while their file is
listed, so they are no wait until their file is gone.  Nothing runs them on its own: the history rewrite runs
only from ``agentsync purge --queue``."""


def kept_purges(n: int) -> str:
    """``n`` kept upstream deletions, counted with agreement (B13 round 27 P118: "1 upstream deletion(s)
    stay queued")."""
    if n == 1:
        return (
            "1 upstream deletion stays queued while its file is listed again; once the file is gone, it "
            f"waits for `{AGENTSYNC_BIN} purge --queue` like any queued purge"
        )
    return f"{n} {KEPT_PURGES}"


KEPT_ESCALATIONS = (
    "label-escalation purges stay queued while the label policy lets their file publish again: "
    f"`{AGENTSYNC_BIN} purge --queue` skips them, since running one would erase a current page; if the "
    "policy refuses the file again, they wait like any queued purge"
)
""":data:`KEPT_PURGES` for kept label-escalation entries (B13 round 6 G30): the file is published again, not
gone, so the upstream wording would tell the reader the wrong thing."""


def kept_escalations(n: int) -> str:
    """``n`` kept label escalations, counted with agreement (P118)."""
    if n == 1:
        return (
            "1 label-escalation purge stays queued while the label policy lets its file publish again: "
            f"`{AGENTSYNC_BIN} purge --queue` skips it, since running it would erase a current page; if the "
            "policy refuses the file again, it waits like any queued purge"
        )
    return f"{n} {KEPT_ESCALATIONS}"


def _unjudged_split(
    entries: Sequence[QueuedPurge], note: str = UNJUDGED_NOTE
) -> tuple[list[QueuedPurge], list[tuple[QueuedPurge, str]]]:
    """:func:`partition_purges` when the manifest cannot be read, or is not there yet: DLP, erasure and
    operator entries stay runnable, the ones it judges are kept with ``note`` (B13 round 26 E25)."""
    return [q for q in entries if q.reason not in KEPT_REASONS], [
        (q, note) for q in entries if q.reason in KEPT_REASONS
    ]


_UNJUDGED_CHECK = re.compile(r"until the (\S+) \[FAIL\] line is fixed$")


def held_purges(
    state_dir: Path, gov: GovernanceConfig, queued: Sequence[QueuedPurge], *, read_only: bool = False
) -> tuple[list[QueuedPurge], list[tuple[QueuedPurge, list[Hold]]]]:
    """``queued`` (the runnable entries of :func:`partition_purges`) split by the holds in force: the ones a
    ``purge --queue`` would run, and the ones a hold suspends, each with its holds. A hold on ``all`` holds
    every entry; an entry for one source, the holds on it; a sourceless ``docs=`` or ``path=`` entry (the
    cycle never queues one; it comes only from a hand-edited queue or a direct :func:`enqueue_purge` call, B13
    round 30 C356), the holds on the sources it resolves to, read-only and as the purge seeds them, folder
    rows left out (B13 round 29 C205: under a hold on its one source it was invited, then refused); a manifest
    that cannot be read keeps it runnable, as before, and a held source's id found only in history stays a
    known gap (B13 round 28 I91). ``read_only`` (the setup report) resolves through one
    :func:`manifest.open_read_only` read per call and never migrates (B13 round 30 ruling 36, C394). Raises
    what :func:`active_holds` raises; the caller's hold-list-unread branch comes first. Under
    ``manifest.read_only_reads`` it is always ``read_only`` (C560)."""
    read_only = read_only or reads_only()
    holds = active_holds(state_dir, gov)
    one_source = any(h.scope != HOLD_ALL for h in holds)
    db = expand(state_dir) / "manifest.sqlite"
    runnable: list[QueuedPurge] = []
    held: list[tuple[QueuedPurge, list[Hold]]] = []
    conn: sqlite3.Connection | None = None
    opened = False  # the one read-only read, at the first entry needing it; one that raised is not retried
    try:
        for q in queued:
            sid = q.selector.source_id
            sources = [sid] if sid else []
            if not sid and one_source:
                try:
                    if not read_only:
                        mt = _resolve_manifest(db, q.selector, _stored_ids(q))
                    else:
                        if not opened:
                            opened = True
                            conn = open_read_only(db, 0.5)
                            if conn is not None:
                                conn.row_factory = sqlite3.Row
                        mt = _resolve_manifest_ro(conn, q.selector, _stored_ids(q))
                    sources = sorted({s for s, _i, _r, d in mt.items if not d} | {s for s, _ in mt.aliases})
                except (AgentSyncError, sqlite3.Error, OSError):
                    sources = []
            blocking = blocking_holds(holds, sources)
            if blocking:
                held.append((q, blocking))
            else:
                runnable.append(q)
    finally:
        if conn is not None:
            conn.close()
    return runnable, held


def _named_holds(holds: Iterable[Hold]) -> str:
    """Each hold by name, never by where it is printed: ``the hold on all``, ``the hold on source '<id>'``,
    ``the hold set in sources.toml's [governance]``, joined with "and" (B13 round 29 C115, C132)."""
    holds = list(holds)
    scopes = sorted({h.scope for h in holds if h.origin != "config"})
    names = ["the hold on all" if s == HOLD_ALL else f"the hold on source {s!r}" for s in scopes]
    if any(h.origin == "config" for h in holds):
        names.append("the hold set in sources.toml's [governance]")
    return " and ".join(names)


def _hold_names(held: Sequence[tuple[QueuedPurge, list[Hold]]]) -> str:
    """:func:`_named_holds` of what each queued entry of ``held`` waits on."""
    return _named_holds(h for _q, hs in held for h in hs)


def _release_how(holds: Iterable[Hold]) -> str:
    """How the records owner releases each hold, by its command, or sources.toml's line, joined with "or"."""
    holds = list(holds)
    scopes = sorted({h.scope for h in holds if h.origin != "config"})
    how = [f"`{AGENTSYNC_BIN} hold {s} --release --owner <name>`" for s in scopes]
    if any(h.origin == "config" for h in holds):
        how.append("hold = false in sources.toml's [governance]")
    return " or ".join(how)


def held_words(held: Sequence[tuple[QueuedPurge, list[Hold]]]) -> str:
    """The note for the entries a hold suspends (:func:`held_purges`): they wait on each hold, named (never
    "the hold above": the sync prints no hold line; B13 round 29 C115, C132), and after its records owner
    releases it, with that release's command, the next sync asks for ``purge --queue``; a note, never a
    WAITING ON YOU, since the next move is the records owner's, and the release always before any
    ``purge --queue`` (B13 round 28 I91)."""
    scopes = sorted({h.scope for _q, hs in held for h in hs if h.origin != "config"})
    config = any(h.origin == "config" for _q, hs in held for h in hs)
    n = len(held)
    verb, them = ("waits", "it") if n == 1 else ("wait", "them")
    holds = len(scopes) + config
    release = "releases it" if holds == 1 else "releases them"
    return (
        f"{plural(n, 'queued purge')} {verb} on {_hold_names(held)}; once its records owner {release} "
        f"({_release_how(h for _q, hs in held for h in hs)}), the next sync asks you to run "
        f"`{AGENTSYNC_BIN} purge --queue`, which runs "
        f"{them}"
    )


PURGE_REASON_WORDS = {
    PurgeReason.UPSTREAM_DELETED: "a confirmed upstream deletion",
    PurgeReason.LABEL_ESCALATION: "a published file the label policy now refuses",
    PurgeReason.DLP_REMEDIATION: "a published credential",
    PurgeReason.ERASURE_REQUEST: "a request to erase a person's items",
    PurgeReason.OPERATOR: "a purge queued by hand",
}
"""What each queued reason is, in the purge queue's warn (B13 round 28 I91): what triggered it, never its key
again ("1 label-escalation: a label escalation"; B13 round 29 C146)."""


def reason_counts(queued: Sequence[QueuedPurge]) -> str:
    """One count per reason actually queued, e.g. ``1 dlp-remediation: a published credential``, never a
    fixed list that misnamed a queued DLP purge (B13 round 28 I91)."""
    counts: dict[PurgeReason, int] = {}
    for q in queued:
        counts[q.reason] = counts.get(q.reason, 0) + 1
    return ", ".join(f"{n} {r.value}: {PURGE_REASON_WORDS[r]}" for r, n in sorted(counts.items()))


def kept_lines(kept: Sequence[tuple[QueuedPurge, str]]) -> list[str]:
    """The kept entries of :func:`partition_purges` as one counted line per kind: the upstream deletions
    (:func:`kept_purges`) apart from the label escalations (:func:`kept_escalations`), the ones no manifest
    read judged (:func:`unjudged_purges`, naming the FAIL their notes name), the new start's
    (:func:`new_start_purges`) and the unresolvable ones (:func:`unresolved_purges`) apart from all (B13 round
    26 E25; round 27 P40, P112, P118)."""
    unjudged = [why for _q, why in kept if _UNJUDGED_CHECK.search(why) and why.startswith("not judged: ")]
    new_start = sum(1 for _q, why in kept if why == NEW_START_NOTE)
    schema = sum(1 for _q, why in kept if why == SCHEMA_NOTE)
    busy = sum(1 for _q, why in kept if why == BUSY_NOTE)
    unresolved = sum(1 for _q, why in kept if why.startswith(UNRESOLVED_HEAD))
    # a source a sync will list, counted; one no sync lists, its own note with its by-hand purge (C201)
    unlisted = [why for _q, why in kept if why.startswith(UNLISTED_HEAD)]
    never = [why for why in unlisted if "and none will" in why]
    judged = [
        (q, why)
        for q, why in kept
        if why not in unjudged
        and why not in (NEW_START_NOTE, SCHEMA_NOTE, BUSY_NOTE)
        and not why.startswith(UNRESOLVED_HEAD)
        and not why.startswith(UNLISTED_HEAD)
    ]
    escalations = sum(1 for q, _why in judged if q.reason is PurgeReason.LABEL_ESCALATION)
    upstream = len(judged) - escalations
    match = _UNJUDGED_CHECK.search(unjudged[0]) if unjudged else None
    check = match.group(1) if match else "state_dir.manifest"
    return [
        *([kept_purges(upstream)] if upstream else []),
        *([kept_escalations(escalations)] if escalations else []),
        *([unjudged_purges(len(unjudged), check)] if unjudged else []),
        *([new_start_purges(new_start)] if new_start else []),
        *([schema_purges(schema)] if schema else []),
        *([busy_purges(busy)] if busy else []),
        *([unlisted_purges(len(unlisted) - len(never))] if len(unlisted) > len(never) else []),
        *sorted(set(never)),
        *([unresolved_purges(unresolved)] if unresolved else []),
    ]


def forget_queued(
    config: Config,
    selector: PurgeSelector,
    *,
    dry_run: bool = False,
    lock: bool = True,
    now: datetime | None = None,
) -> QueuedPurge:
    """Take off the queue the one entry ``selector`` names (a source and id), only an ``upstream-deleted`` or
    ``label-escalation`` entry whose id reaches nothing: one a queue run looked up and found nothing for
    (``found_nothing``), else one :func:`_forget_probe` looks up here as that run would, dry, and finds
    nothing for, so forgetting one entry never runs the rest of the queue (B13 round 31 C565). A hold covering
    its source refuses either way, dry run included (B13 round 33 C778; ruling 78). It writes a
    ``purge-forgotten`` audit line, under the writer lock; a refused audit trail drops nothing (A79).
    ``dry_run`` makes the same look-up, says what it would take off and writes nothing. Any other entry is
    refused with why it stays queued, a DLP, erasure or operator entry by its kind, which no run makes one
    this takes (B13 round 30 C358): a 0-item VERIFIED purge is P112's blind run and drops nothing, so this
    audited act is the only way off for an entry whose id history names nothing (B13 round 29 C173, C189;
    ruling 26)."""
    sp = config.state_paths
    if not (selector.source_id and selector.stable_id):
        raise GovernanceError("purge --queue --forget takes id=<queued id> with --source <its source>")
    with _maybe_lock(sp, lock and not dry_run):
        queue = pending_purges(sp.root)
        found = [q for q in queue if q.selector == selector]
        if not found:
            raise GovernanceError(
                f"no queued purge of id={selector.stable_id} --source {selector.source_id}; "
                f"`{AGENTSYNC_BIN} purge --queue --dry-run` lists the queue"
            )
        # of entries of one selector, the one this act may take off first (the review's case of two reasons),
        # else a kind it takes, so a DLP entry beside it never says the selector can never be forgotten (C358)
        q = next((e for e in found if e.reason in KEPT_REASONS and e.found_nothing), None) or next(
            (e for e in found if e.reason in KEPT_REASONS), found[0]
        )
        if q.reason not in KEPT_REASONS:
            a = "an" if q.reason.value[0] in "aeiou" else "a"
            raise GovernanceError(
                f"not forgotten: {a} {q.reason.value} entry stays queued: --forget takes only an "
                "upstream-deleted or label-escalation entry whose id reaches nothing in the docs history; "
                f"`{AGENTSYNC_BIN} purge --queue` runs it"
            )
        if q.found_nothing:
            # no look-up here, but the holds are read all the same, and in the probe's words: a hold set after
            # the run that marked it covers its source (B13 round 33 C778; ruling 78). Not caught past a hold
            # list that cannot be read, which raises as in the queue's run
            sources = sorted({str(q.selector.source_id)} | {s for s, _i in _stored_ids(q)})
            try:
                _refuse_if_held(
                    blocking_holds(active_holds(sp.root, load_governance(config.config_path)), sources),
                    "purge",
                )
            except HoldActiveError as exc:
                raise GovernanceError(f"not forgotten: stays queued: {exc}") from exc
        else:
            # no run marked it: looked up here, dry, as the queue's run judges it, so forgetting one entry
            # never runs every other queued erasure first (B13 round 31 C565, C371's half (4))
            _forget_probe(config, q, now)
        if dry_run:
            return q
        with _audit_appender(sp.root) as audit:
            _write_queue(sp.root, [e for e in queue if e is not q])
            audit(
                {
                    "action": "purge-forgotten",
                    "at": _iso(_now(now)),
                    "reason": q.reason.value,
                    "selector_kind": q.selector.kind(),
                    "selector_sha256": q.selector.fingerprint(),
                    "source_id": q.selector.source_id,
                }
            )
        record_purges(sp.root)  # B13 round 30 C381
    return q


@dataclass(frozen=True)
class LostAccepted:
    """What :func:`accept_lost_suppression` decided under the lock: the records it accepts (``lost``), whether
    it writes the ``audit-trail-lost`` line, or would on a dry run (``writes_loss``), whether ``folder_lost``
    went with that line already written (``loss_recorded``), and whether a record it accepts is in the audit
    trail (``in_trail``) or only in purge-record.json (``in_record``), as :func:`split_by_trail` tells (B13
    round 33 C707, C780, C743, C744; ruling 79)."""

    lost: list[dict[str, Any]]
    writes_loss: bool
    loss_recorded: bool
    in_trail: bool
    in_record: bool


def accept_lost_suppression(
    config: Config,
    at: str,
    *,
    dry_run: bool = False,
    folder_lost: bool = False,
    lock: bool = True,
    now: datetime | None = None,
) -> LostAccepted:
    """Accept what the suppression list lost of the purge run at ``at`` (the time status names it by,
    :func:`lost_suppressions`) with a ``suppression-lost-accepted`` audit line, under the writer lock, after
    which that record no longer stops the sync; a refused audit trail clears nothing (A79). ``dry_run``
    returns what it would do and writes nothing. It returns :class:`LostAccepted`, decided under the lock, so
    the command's words follow what the act did, never its flag or a second read (B13 round 33 C707, C780,
    C743, C744; ruling 79). Its items stay out by their id and by :data:`ACCEPT_PATH_KEPT` for a record the
    trail holds or :data:`ACCEPT_PATH_KEPT_RECORD` for one only purge-record.json keeps, and a copy under
    another name of content either fingerprints stays out (:func:`audited_suppressions` never reads this
    line). Every accepted record gives up the list's guard on the other paths it held
    (:data:`ACCEPT_PATH_LOST`); a record whose line holds no content fingerprints, an older build's, also
    loses its guard against such a copy, and a source-path glob purge whose glob the list no longer holds its
    guard against a new file under it (B13 round 31 C537, C577). It is the one way out for a record no copy of
    the list and no run of its purge can put back, as an older build's, whose content hashes nothing records
    (B13 round 30 C344, C401; ruling 33). A purge's time is to the microsecond
    (:func:`_iso_fine`), but lines an older build wrote, or purges given one ``now``, can share one: the act
    then accepts each record that time names, and the CLI says how many.

    A new trail read as the whole history and the old one was lost unsaid (B13 round 32 C606; ruling 63). So
    while the audit trail has lost purge lines purge-record.json keeps (:func:`audit_trail_lost`, judged by
    content: governance/ missing, or re-created by a later write with a new trail), the act refuses, leading
    with the folder's put-back when governance/ is missing and with the trail's otherwise, unless
    ``folder_lost``, the person's word that no copy is left, which first writes :data:`AUDIT_TRAIL_LOST` to
    the new trail and to purge-record.json, once. ``folder_lost`` is refused while the trail has lost nothing
    and holds no such line; once that line is written, a later acceptance needs no ``folder_lost``, and one
    given it writes no second line (B13 round 33 C784, C779, C745, C758, C766; ruling 80)."""
    sp = config.state_paths
    with _maybe_lock(sp, lock and not dry_run):
        unread = audit_unread(sp.root)  # its own error and fix, so no acceptance writes into it (C741)
        if unread is not None:
            raise unread
        recorded_purges(sp.root)  # its own error too: the record gets this act's line after it (C768)
        trail_lost = audit_trail_lost(sp.root)  # by content: a re-created folder's new trail too (review)
        said = audit_trail_loss_said(sp.root)
        if trail_lost and not folder_lost:
            if governance_gone(sp.root):
                lead, put_back = _folder_gone_words(sp.root)
            else:
                lead = TRAIL_LOST_HEAD
                put_back = "the person puts agentsync's audit trail back from a copy they trust"
            raise GovernanceError(
                f"{lead}, so nothing is accepted: {put_back}; only with no copy left, "
                f"`{AGENTSYNC_BIN} purge --accept-lost {at} --folder-lost` accepts it, and first "
                f"{FOLDER_LOST_SAID}"
            )
        if folder_lost and not (trail_lost or said):
            raise GovernanceError(
                f"--folder-lost goes only while agentsync's audit trail ({audit_path(sp.root)}) has lost "
                f"what purge-record.json keeps, and it has not; `{AGENTSYNC_BIN} purge --accept-lost {at}` "
                "alone accepts the loss"
            )
        lost = [r for r in lost_suppressions(sp.root) if r.get("at") == at]
        if not lost:
            raise GovernanceError(
                f"no purge at {at} is one the suppression list lost; `{AGENTSYNC_BIN} status` names each by "
                "its reason and time"
            )
        held, only = split_by_trail(sp.root, lost)
        writes_loss = folder_lost and trail_lost
        done = LostAccepted(
            lost,
            writes_loss=writes_loss,
            loss_recorded=folder_lost and not writes_loss,
            in_trail=bool(held),
            in_record=bool(only),
        )
        if dry_run:
            return done
        with _audit_appender(sp.root) as audit:
            when = _iso(_now(now))
            if writes_loss:  # first, once, so the trail never reads as complete (C606)
                audit({"action": AUDIT_TRAIL_LOST, "at": when})
            for rec in lost:
                audit(
                    {
                        "action": SUPPRESSION_LOST_ACCEPTED,
                        "at": when,
                        "at_of": rec.get("at"),
                        "reason": rec.get("reason"),
                        "selector_kind": rec.get("selector_kind"),
                        "selector_sha256": rec.get("selector_sha256"),
                    }
                )
        record_purges(sp.root)  # the acceptance outside governance/ too, so the record's loss stays cleared
    return done


def _probed(q: QueuedPurge) -> bool:
    """Whether the queue's run resolves ``q`` dry before it runs it: an entry the cycle queues for a file that
    may come back (an ``upstream-deleted`` or ``label-escalation`` source + id selector), whose manifest row a
    new start or a restored older copy may have lost (B13 round 28 I93, I109)."""
    sel = q.selector
    return q.reason in KEPT_REASONS and bool(sel.source_id and sel.stable_id) and not sel.docs_glob


def _targets_nothing(rep: PurgeReport, seed: set[tuple[str, str]]) -> bool:
    """Whether a dry run of a queued entry found nothing to erase: no blob, no docs path and no item beyond
    the stored aliases it was seeded with.  Run, it read VERIFIED having erased nothing and dropped its only
    record (B13 round 27 P112), so it stays queued with :func:`unresolved_note` instead (B13 round 28 I93)."""
    return rep.blobs_targeted == 0 and not rep.docs_paths and set(rep.items) <= seed


def _erased_before(state_dir: Path, q: QueuedPurge) -> bool:
    """Whether an earlier purge already erased ``q``'s item: its id or a stored alias is on the suppression
    list, which every purge but an upstream deletion's fills with each id it erased.  Its run targets nothing
    because nothing is left, as when an operator purge of the same item ran while ``q`` stayed queued: it runs
    and leaves the queue, never kept as one whose id is not found (B13 round 28 I93)."""
    sid = q.selector.source_id
    items = load_suppressions(state_dir).items
    return bool(sid) and any((sid, i) in items for i in (q.selector.stable_id, *q.aliases))


def _forget_probe(config: Config, q: QueuedPurge, now: datetime | None = None) -> None:
    """Judge ``q``, a kept kind no run has marked ``found_nothing``, exactly as :func:`run_purge_queue` does,
    and raise why it stays queued unless that run would keep it as one whose id reaches nothing: a kept note,
    a dry purge seeded with its aliases that targets anything, or an item an earlier purge already erased (B13
    round 31 C565). The dry purge writes nothing and runs under the caller's writer lock on a real forget (a
    ``--dry-run`` forget holds none, as no dry purge does); a hold refuses it, by its
    words. C178's short-circuit is the run's alone: it saves the run a second history walk, and here, before
    the dry purge reads the holds, it invited the `purge --queue` a hold refuses (rulings 19, 32); a live item
    outside the stored aliases is targeted by the dry purge, so it is refused as reaching a page all the
    same."""
    sp = config.state_paths
    why = _kept_queued(sp.db, q, config)
    if why and not (_probed(q) and why.startswith(UNRESOLVED_HEAD)):
        raise GovernanceError(f"not forgotten: {why}")
    reaches = f"not forgotten: stays queued: its id reaches a page; `{AGENTSYNC_BIN} purge --queue` runs it"
    seed = _stored_ids(q)
    try:
        dry = purge(
            config,
            q.selector,
            reason=q.reason,
            gov=load_governance(config.config_path),
            dry_run=True,
            lock=False,
            ids=seed,
            now=now,
        )
    except GovernanceError as exc:
        if not isinstance(exc, HoldActiveError):
            log.warning("governance: queued purge not forgotten: %s", exc)  # its words name the log
        raise GovernanceError(
            f"not forgotten: stays queued: {exc if isinstance(exc, HoldActiveError) else _HELD_WHY}"
        ) from exc
    if not _targets_nothing(dry, seed):
        raise GovernanceError(reaches)
    if _erased_before(sp.root, q):
        raise GovernanceError(
            "not forgotten: stays queued: an earlier purge erased its page; "
            f"`{AGENTSYNC_BIN} purge --queue` runs it and takes it off the queue"
        )


_HELD_WHY = "the purge failed; the log has the error"
"""What a queued entry's report says when its purge raised a :class:`GovernanceError` that is not a hold: a
git failure's text can name a path or an id, and the report is printed, so that text stays in the log."""


def _run_line(state_dir: Path, record: Mapping[str, object]) -> None:
    """One audit line of the queue's run, before the queue file is rewritten: a trail that refuses it is a
    GovernanceError (the CLI's one ``error:`` line, its PermissionError cause kept for the chmod), never a
    bare OSError out of the command with the entry already off the file (B13 round 30 C389)."""
    try:
        append_audit(state_dir, record)
    except OSError as exc:
        raise GovernanceError(
            f"no audit line: the trail refused a {record.get('action')} line: {exc}"
        ) from exc


def run_purge_queue(
    config: Config,
    *,
    gov: GovernanceConfig | None = None,
    dry_run: bool = False,
    lock: bool = True,
    now: datetime | None = None,
) -> list[PurgeReport]:
    """Run every queued purge; a held or failing one stays queued (logged), the rest are dequeued.

    ``dry_run`` reports each queued purge without writing anything, and leaves the queue as it is.  The
    queue file is written after every purge that verified, so a run that stops part-way leaves no entry it
    has already purged; the entry in flight stays in the file.  An entry a verified purge of this run already
    did (:func:`_covers`) is not run again: it leaves the queue with a ``purge-covered`` audit line and a note
    on the covering report; a dry run notes it the same way and does not preview it on its own.  An entry
    kept queued (a listed file's upstream deletion, a published file's label escalation, a hold, a failure)
    gets a report with ``not_run`` set.  An upstream deletion or label escalation by source + id is resolved
    dry first, seeded with its stored aliases: one that targets no item, docs path or blob, and whose item no
    earlier purge erased, stays queued with :func:`unresolved_note` and its ``found_nothing`` mark, never
    VERIFIED having erased nothing; this is the only judgment that reads the docs history (B13 round 28 I93,
    I109).
    """
    gov = gov or load_governance(config.config_path)
    sp = config.state_paths
    reports: list[PurgeReport] = []
    with _maybe_lock(sp, lock):
        remaining: list[QueuedPurge] = []
        stays: list[QueuedPurge] = []  # reported "stays queued": a later purge's cover must not drop them
        covered: set[int] = (
            set()
        )  # indexes in ``queue`` of the later entries a verified purge of this run did
        queue = pending_purges(sp.root)
        unjudged = 0  # entries no manifest read could judge: said once, with the cause
        new_start = 0  # the new start's entries, and those kept until their id is found: one counted
        unresolved = 0  # WARNING per kind after the loop, as P25 (B13 round 28 I65)
        unlisted = 0  # entries whose source no sync since the new start listed (B13 round 29 C201)
        held: dict[str, int] = {}  # each hold's refusal, counted, in first-seen order (B13 round 29 C176)

        def not_run(q: QueuedPurge, why: str) -> None:
            reports.append(
                PurgeReport(
                    selector=q.selector.kind(),
                    reason=q.reason,
                    dry_run=dry_run,
                    items=(),
                    docs_paths=(),
                    remote="not run",
                    notes=(why,),
                    not_run=why,
                )
            )
            remaining.append(q)
            stays.append(q)

        for n, q in enumerate(queue):
            if n in covered:
                # an earlier purge of this run did it (or, in a preview, would): audited and noted on that
                # report.  Skipped before the kept check, which a preview would judge on a manifest it left as
                # it is: the run's covering purge has already erased the row that check reads
                continue
            why = _kept_queued(sp.db, q, config)
            probe = _probed(q) and (not why or why.startswith(UNRESOLVED_HEAD))
            if why and not probe:
                if why.startswith("not judged: "):
                    unjudged += 1  # one WARNING for the run, with its cause, after the loop (P25)
                elif why == NEW_START_NOTE:
                    new_start += 1  # one counted WARNING after the loop (P40; I65)
                elif why.startswith(UNLISTED_HEAD) and "and none will" not in why:
                    unlisted += 1  # one counted WARNING after the loop (C201)
                elif why.startswith(UNRESOLVED_HEAD):
                    unresolved += 1  # one counted WARNING after the loop (P112; I65)
                else:
                    log.warning("governance: %s", why)  # a judged note names its own rows: said per entry
                not_run(q, why)
                continue
            seed = _stored_ids(q)
            if probe and not why:
                # the dry probe can change nothing when the manifest names an item of it outside the seed: the
                # purge targets it, so its history is walked once, not twice (B13 round 29 C178); an item
                # under a stored alias only, a folder row or none at all keeps the probe
                with contextlib.suppress(AgentSyncError, sqlite3.Error):
                    mt = _resolve_manifest(expand(sp.db), q.selector, seed)
                    probe = not any((s, i) not in seed for s, i, _r, d in mt.items if not d)
            try:
                dry: PurgeReport | None = None
                if probe:
                    # B13 round 28 I93, I109: what the entry's id and stored aliases reach, before it runs
                    dry = purge(
                        config,
                        q.selector,
                        reason=q.reason,
                        gov=gov,
                        dry_run=True,
                        lock=False,
                        ids=seed,
                        now=now,
                    )
                    if _targets_nothing(dry, seed) and not _erased_before(sp.root, q):
                        unresolved += 1  # one counted WARNING after the loop (P112; I65)
                        not_run(dataclasses.replace(q, found_nothing=True), unresolved_note(q))
                        continue
                rep = (
                    dry
                    if dry is not None and dry_run
                    else purge(
                        config,
                        q.selector,
                        reason=q.reason,
                        gov=gov,
                        dry_run=dry_run,
                        lock=False,
                        now=now,
                        ids=seed,
                        audit_covered=False,  # the run audits what it covers itself
                    )
                )
            except GovernanceError as exc:
                if isinstance(exc, HoldActiveError):
                    held[str(exc)] = held.get(str(exc), 0) + 1  # one counted WARNING per hold (C176)
                else:
                    log.warning("governance: queued purge kept: %s", exc)  # its note points here: per entry
                not_run(q, f"stays queued: {exc if isinstance(exc, HoldActiveError) else _HELD_WHY}")
                continue
            reports.append(rep)
            if dry_run:
                # a preview folds a later entry this purge covers into its report, as the run does, so it
                # counts what the run would run; each previewed purge is presumed to verify, so the run's
                # "earlier entry" half (an earlier purge that failed) has nothing to fold here
                later = [
                    i
                    for i in range(n + 1, len(queue))
                    if i not in covered and _covers(q.selector, rep, queue[i])
                ]
                rep = dataclasses.replace(
                    rep,
                    notes=(
                        *rep.notes,
                        *(
                            f"would also do the queued {queue[i].reason.value} purge of the same item: the "
                            "run takes it off the queue"
                            for i in later
                        ),
                    ),
                )
                reports[-1] = rep
                covered.update(later)
                remaining.append(q)
            elif not rep.verified:
                remaining.append(q)
            else:
                # purge() left the file as it was (C389): record each entry it covered as done (an erasure
                # request keeps a record that it was fulfilled), then write the file without them, except an
                # entry this run already reported as staying queued: it stays, and the next run clears it
                did = [e for e in remaining if not any(e is k for k in stays) and _covers(q.selector, rep, e)]
                later = [
                    i
                    for i in range(n + 1, len(queue))
                    if i not in covered and _covers(q.selector, rep, queue[i])
                ]
                for e in [*did, *(queue[i] for i in later)]:
                    log.info(
                        "governance: queued %s purge covered by an earlier purge in this run", e.reason.value
                    )
                    _run_line(
                        sp.root,
                        {
                            "action": "purge-covered",
                            "at": _iso(_now(now)),
                            "covered_by_sha256": q.selector.fingerprint(),
                            "reason": e.reason.value,
                            "selector_sha256": e.selector.fingerprint(),
                        },
                    )
                    rep = dataclasses.replace(
                        rep,
                        notes=(
                            *rep.notes,
                            f"also did the queued {e.reason.value} purge of the same item: "
                            "taken off the queue",
                        ),
                    )
                # an entry of q's selector the file keeps (another reason's, staying or still to run) its
                # summary closed in the replay: reopened, so a later loss is refused (C350); and each lost
                # record whose id it erased is covered (C370)
                stay = [
                    *(e for e in remaining if not any(e is d for d in did)),
                    *(queue[i] for i in range(n + 1, len(queue)) if i not in covered and i not in later),
                ]
                for line in [
                    *_reopen_lines(q.selector, rep, stay),
                    *_lost_covered(sp.root, q.selector, rep, queue, now),
                ]:
                    _run_line(sp.root, line)
                reports[-1] = rep
                covered.update(later)
                remaining = [e for e in remaining if not any(e is d for d in did)]
                _write_queue(
                    sp.root, [*remaining, *(queue[i] for i in range(n + 1, len(queue)) if i not in covered)]
                )
        if not dry_run:
            _write_queue(sp.root, remaining)
            record_purges(sp.root)  # its purge-covered lines (B13 round 30 C381)
        if new_start:
            log.warning("governance: %s", new_start_purges(new_start))
        if unresolved:
            log.warning("governance: %s", unresolved_purges(unresolved))
        if unlisted:
            log.warning("governance: %s", unlisted_purges(unlisted))
        for why, k in held.items():
            log.warning("governance: %s kept: %s", plural(k, "queued purge"), why)
        if unjudged:
            log.warning(
                "governance: cannot judge %s: %s",
                plural(unjudged, "queued purge"),
                _unjudged_cause(expand(sp.db)),
            )
    return reports


# ---------------------------------------------------------------------------------------------------------
# history compaction
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CompactionReport:
    """Result of one compaction: how many commits were squashed into the new root, and verification."""

    cutoff: str
    dry_run: bool
    squashed: int
    kept: int
    new_root: str | None
    survivors: tuple[str, ...] = ()
    unreachable_left: int = 0
    dangling_recovery_hints: int = 0
    note: str = ""

    @property
    def verified(self) -> bool:
        """True when a real compaction left no dropped object readable (a no-op is trivially verified)."""
        return not self.dry_run and not self.survivors and self.unreachable_left == 0


def _squash_set(graph: Sequence[tuple[str, list[str], int]], cutoff_ts: int) -> set[str]:
    parents = {sha: ps for sha, ps, _ in graph}
    stack = [sha for sha, _ps, ts in graph if ts < cutoff_ts]
    out: set[str] = set()
    while stack:
        c = stack.pop()
        if c in out:
            continue
        out.add(c)
        stack.extend(parents.get(c, []))
    return out


def compaction_due(
    repo: Path,
    gov: GovernanceConfig,
    *,
    now: datetime | None = None,
    graph: Sequence[tuple[str, list[str], int]] | None = None,
) -> bool:
    """True when some commit (other than a lone root) is older than history_days + compaction_slack_days, so a
    scheduled compaction should run (the slack keeps history shas stable between weekly-ish runs). ``graph``:
    the history's :func:`_commit_graph` when the caller read it already, as :func:`compaction_state` does once
    for every test it makes (B13 round 40 C1847)."""
    if graph is None:
        repo = expand(repo)
        if not (repo / ".git").exists():
            return False
        graph = _commit_graph(repo, [])
    cutoff = int((_now(now) - timedelta(days=gov.history_days + gov.compaction_slack_days)).timestamp())
    old = _squash_set(graph, cutoff)
    return len(old) > 1 or any(ps for sha, ps, _ in graph if sha in old)


def _lone_old_root(graph: Sequence[tuple[str, list[str], int]], days: int, now: datetime | None) -> bool:
    """True when history (``graph``, :func:`_commit_graph`'s) holds a commit older than ``days`` though
    :func:`compaction_due` says none is due: the one old commit is a lone root, which compaction keeps (the
    snapshot a compaction left keeps its old date, and a first commit may have aged before syncs began; B13
    round 39 C1678)."""
    cutoff = int((_now(now) - timedelta(days=days)).timestamp())
    return any(ts < cutoff for _sha, _ps, ts in graph)


def compaction_state(repo: Path, gov: GovernanceConfig, *, now: datetime | None = None) -> tuple[str, str]:
    """``("ok" | "due" | "overdue", one line)`` for doctor / status / STATE.md (C15 section 9 item 39).

    ``due``: history holds a commit older than ``history_days + compaction_slack_days`` (the next RECONCILE
    compacts it); ``overdue``: older than ``history_days + 2 x compaction_slack_days`` (the scheduled run did
    not happen, or a hold / failure keeps blocking it)."""
    if gov.archive:
        return "ok", ARCHIVE_KEEPS_HISTORY
    span = gov.history_days + gov.compaction_slack_days
    repo = expand(repo)
    # the history is read once for every test below: it was read twice on each path (C1847)
    graph = _commit_graph(repo, []) if (repo / ".git").exists() else []
    if not compaction_due(repo, gov, now=now, graph=graph):
        if _lone_old_root(graph, span, now):  # never "no commit", which git log would contradict (C1678)
            return "ok", (
                f"nothing older than {plural(span, 'day')} but the root commit, which compaction keeps "
                f"(history_days {gov.history_days} + slack)"
            )
        return "ok", f"no commit older than {plural(span, 'day')} (history_days {gov.history_days} + slack)"
    late = dataclasses.replace(gov, compaction_slack_days=2 * gov.compaction_slack_days)
    if compaction_due(repo, late, now=now, graph=graph):
        return (
            "overdue",
            f"history holds commits older than "
            f"{plural(gov.history_days + 2 * gov.compaction_slack_days, 'day')}: "
            "retention compaction has not run",
        )
    return "due", f"history holds commits older than {plural(span, 'day')}; the next RECONCILE compacts them"


def compact_history(
    config: Config,
    keep_days: int | None = None,
    *,
    gov: GovernanceConfig | None = None,
    dry_run: bool = False,
    lock: bool = True,
    now: datetime | None = None,
) -> CompactionReport:
    """Squash every commit older than ``keep_days`` (default ``[governance] history_days``) into one root
    snapshot of the newest such commit, replay newer commits on it, expire reflogs, prune, and verify that no
    dropped object survives.  Refused while any hold is active, and for ``keep_days`` below 1."""
    gov = gov or load_governance(config.config_path)
    if gov.archive:
        raise GovernanceError(f"history compaction refused: {ARCHIVE_KEEPS_HISTORY} ([governance] archive)")
    days = gov.history_days if keep_days is None else keep_days
    if days < 1:  # KISS K13b: 0 would squash every commit, the session's own included
        raise GovernanceError(f"keep_days must be >= 1, got {days}")
    repo = expand(config.docs_repo)
    sp = config.state_paths
    _refuse_if_held(active_holds(sp.root, gov), "history compaction")
    cutoff_dt = _now(now) - timedelta(days=days)
    cutoff = _iso(cutoff_dt)
    if not (repo / ".git").exists():
        return CompactionReport(cutoff, dry_run, 0, 0, None, note="no docs repo")
    with _maybe_lock(sp, lock and not dry_run):
        worktrees = _worktrees(repo) if dry_run else _preflight(repo)
        graph = _commit_graph(repo, [w.head for w in worktrees if w.head])
        squash = _squash_set(graph, int(cutoff_dt.timestamp()))
        kept = len(graph) - len(squash)
        if not squash:
            return CompactionReport(cutoff, dry_run, 0, kept, None, note="nothing older than the cutoff")
        order = [sha for sha, _ps, _ts in graph if sha in squash]
        parents = {sha: ps for sha, ps, _ in graph}
        head = gitops.head_sha(repo)
        head_anc: set[str] = set()
        if head:
            stack = [head]
            while stack:
                c = stack.pop()
                if c not in head_anc:
                    head_anc.add(c)
                    stack.extend(parents.get(c, []))
        tips = [s for s in order if s in head_anc] or order
        base = tips[-1]
        if len(squash) == 1 and not parents.get(base):
            return CompactionReport(
                cutoff, dry_run, 0, kept, None, note="history already starts at the cutoff"
            )
        if dry_run:
            return CompactionReport(
                cutoff, True, len(squash), kept, None, note=f"would squash into {base[:12]}"
            )
        cat = _CatFile(repo)
        try:
            hlen = _hash_len(repo)
            before = {
                line.split()[0] for line in _git_text(repo, "rev-list", "--objects", "--all").splitlines()
            }
            rw = _Rewriter(repo, cat, hlen, selector=None, explicit_paths=set(), plan=_Plan())
            message = (
                f"agentsync: history before {cutoff} compacted\n\n"
                f"{plural(len(squash), 'commit')} older than {plural(days, 'day')} "
                f"{'was' if len(squash) == 1 else 'were'} squashed into this snapshot "
                "([governance] history_days); their content is no longer recoverable from this repo.\n\n"
                f"Agentsync-Compacted: {len(squash)}\nAgentsync-Cutoff: {cutoff}\n"
            ).encode()
            result = _apply_rewrite(
                repo, cat, rw, graph, worktrees, squash=squash, squash_base=base, squash_message=message
            )
        finally:
            cat.close()
        _reset_worktrees(worktrees, None)
        _expire_and_prune(repo)
        after = {line.split()[0] for line in _git_text(repo, "rev-list", "--objects", "--all").splitlines()}
        survivors = surviving_objects(repo, before - after)
        unreachable = unreachable_objects(repo)
        dangling = 0
        if sp.db.exists():
            conn = _connect(sp.db)
            try:
                marks = ",".join("?" * len(squash))
                dangling = conn.execute(
                    f"SELECT COUNT(*) FROM tombstones WHERE last_commit IN ({marks})",
                    sorted(squash),
                ).fetchone()[0]
            finally:
                conn.close()
            _manifest_apply(
                sp.db,
                [],
                set(),
                action_keys=set(),
                scrubber=_Scrubber([], [], [], standalone_rel_paths=False),
                commit_map=result.commit_map,
                squashed=squash,
                tree_sha=gitops.head_tree_sha(repo),
            )
        new_root = result.commit_map[base]
        report = CompactionReport(
            cutoff, False, len(squash), kept, new_root, tuple(survivors), len(unreachable), dangling
        )
        append_audit(
            sp.root,
            {
                "action": "compact",
                "at": _iso(_now(now)),
                "cutoff": cutoff,
                "kept": kept,
                "squashed": len(squash),
                "verified": report.verified,
            },
        )
        return report


# ---------------------------------------------------------------------------------------------------------
# Time Machine exclusions (C15 req 42)
# ---------------------------------------------------------------------------------------------------------


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, check=False, timeout=120)


def time_machine_exclusions(config: Config) -> tuple[Path, ...]:
    """Paths that hold tenant content a purge must reach and must not be backed up: mirror/, archive/, the
    docs repo's ``.git`` (every version of every mirror page: a purge cannot reach a backup), the converter
    cache, the SQLite manifest, its ``-wal``/``-shm`` siblings and any pre-migration ``<db>.pre-v*`` copy (the
    same rows and cursors; KISS K12), the Teams store and staging (curated topics/ stay backed up as worktree
    files).

    A folder above the state folder that refuses this account a search makes the backups' lookup raise
    PermissionError: none is listed, and status's not-checked line covers the state folder's paths. Only
    here: purge and the cycle still stop on it, so no pre-migration copy that holds purged rows is passed
    over unseen (B13 round 22 Z46, Z9: the whole governance check became one generic FAIL, the config hold
    and governance.remote with it)."""
    sp = config.state_paths
    try:
        backups = migration_backups(sp.db)
    except PermissionError:
        backups = []
    return (
        expand(config.docs_repo) / "mirror",
        expand(config.docs_repo) / "archive",
        expand(config.docs_repo) / ".git",
        expand(config.cache_dir),
        sp.db,
        sp.db.with_name(sp.db.name + "-wal"),
        sp.db.with_name(sp.db.name + "-shm"),
        sp.teams_store,
        sp.staging,
        *backups,
    )


_TM_TRANSIENT = ("-wal", "-shm")


def time_machine_status(
    config: Config, *, runner: Runner | None = None
) -> list[tuple[Path, bool | str | None]]:
    """(path, excluded?) per exclusion path; None when the path does not exist, and the system's words (a
    str) when this account cannot read whether it is excluded: a file it cannot open, a folder it cannot look
    inside. Never False for that: the exclusion was there, and the sync the warn named could not fix a mode
    (B13 round 20 X12, X27).

    Read with getxattr(2); an injected ``runner`` (tests) is asked ``xattr -p`` instead."""
    out: list[tuple[Path, bool | str | None]] = []
    for p in time_machine_exclusions(config):
        try:
            if not p.exists():
                out.append((p, None))
                continue
        except PermissionError as exc:  # inside a folder this account cannot look in
            out.append((p, exc.strerror or str(exc)))
            continue
        if runner is None:
            out.append((p, _xattr_state(p, TM_EXCLUDE_XATTR)))
            continue
        cp = runner(["/usr/bin/xattr", "-p", TM_EXCLUDE_XATTR, str(p)])
        out.append((p, cp.returncode == 0))
    return out


def ensure_time_machine_exclusions(config: Config, *, runner: Runner | None = None) -> list[str]:
    """Apply the exclusions to every existing, durable path that lacks one (C15 req 42 outside
    ``install-agent``: ``init``, the first ``sync``); an empty list when nothing needed doing.

    Skipped off macOS and when ``AGENTSYNC_TM_EXCLUDE=0``; ``-wal``/``-shm`` come and go with connections, so
    they are applied when present but never re-checked (a ``tmutil`` call costs seconds). A path this account
    cannot read is not missing: no setxattr or ``tmutil`` at every cycle for it (B13 round 20 X12)."""
    if os.environ.get("AGENTSYNC_TM_EXCLUDE", "1") == "0" or not Path(_TMUTIL).exists():
        return []
    run = runner or _run
    missing = [
        p
        for p, excluded in time_machine_status(config, runner=runner)
        if excluded is False and not p.name.endswith(_TM_TRANSIENT)
    ]
    if runner is None:
        missing = [p for p in missing if not _set_tm_exclusion(p)]
    if not missing:
        return []
    cp = run([_TMUTIL, "addexclusion", *map(str, missing)])
    if cp.returncode == 0:
        return [f"excluded {p}" for p in missing]
    return [f"failed {p}: {cp.stderr.strip()}" for p in missing]


def apply_time_machine_exclusions(config: Config, *, runner: Runner | None = None) -> list[str]:
    """``tmutil addexclusion`` (sticky, no admin) on every path in ONE call, creating missing dirs.

    Returns one line per path: ``excluded <p>`` | ``pending <p>`` (a file not created yet) |
    ``failed <p>: <stderr>``; a failed batch is retried per path so the failure names its path.  Measured on
    macOS 15.7: ~11 s per path, so callers run it once at install, never per cycle.
    """
    run = runner or _run
    lines: dict[Path, str] = {}
    todo: list[Path] = []
    for p in time_machine_exclusions(config):
        if not p.exists():
            if p.suffix:
                lines[p] = f"pending {p}"
                continue
            p.mkdir(parents=True, exist_ok=True, mode=0o700)
        todo.append(p)
    if todo:
        cp = run([_TMUTIL, "addexclusion", *map(str, todo)])
        if cp.returncode == 0:
            lines.update({p: f"excluded {p}" for p in todo})
        else:
            for p in todo:
                one = run([_TMUTIL, "addexclusion", str(p)])
                lines[p] = f"excluded {p}" if one.returncode == 0 else f"failed {p}: {one.stderr.strip()}"
    return [lines[p] for p in time_machine_exclusions(config)]


# ---------------------------------------------------------------------------------------------------------
# offboarding / uninstall
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OffboardLocation:
    """One place agentsync keeps data: ``kind`` (launch-agent | keychain-item | cache-dir | log-dir |
    docs-repo | config-file | state-dir), where, whether it exists, and what offboarding does with it."""

    kind: str
    location: str
    exists: bool
    action: str


@dataclass(frozen=True, slots=True)
class OffboardReport:
    """The exact list of locations, what was removed (empty on a dry run), errors and manual follow-ups."""

    dry_run: bool
    locations: tuple[OffboardLocation, ...]
    removed: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    manual_steps: tuple[str, ...] = ()


def _keychain_accounts(service: str, keychain: Path | None, run: Runner) -> list[str]:
    """Accounts of every generic-password item with exactly this service (attributes only, no secrets)."""
    argv = [_SECURITY, "dump-keychain"] + ([str(keychain)] if keychain else [])
    cp = run(argv)
    if cp.returncode != 0:
        return []
    accounts: set[str] = set()
    for block in cp.stdout.split("keychain: ")[1:]:
        if 'class: "genp"' not in block:
            continue
        svce = re.search(r'"svce"<blob>=(?:0x[0-9A-F]+\s+)?"((?:[^"\\]|\\.)*)"', block)
        if svce is None or svce.group(1) != service:
            continue
        acct = re.search(r'"acct"<blob>=(?:0x[0-9A-F]+\s+)?"((?:[^"\\]|\\.)*)"', block)
        accounts.add(acct.group(1) if acct else "")
    return sorted(accounts)


def _launch_labels(config: Config) -> list[str]:
    return [f"{config.launchd_label_prefix}.poll", f"{config.launchd_label_prefix}.reconcile"]


def _plist_path(label: str) -> Path:
    from agentsync.ops import launchd  # noqa: PLC0415 - keep plistlib/launchctl out of import time

    return launchd.plist_path(label)


def offboard_plan(
    config: Config,
    *,
    purge_data: bool = False,
    keychain_service: str = KEYCHAIN_SERVICE,
    keychain: Path | None = None,
    runner: Runner | None = None,
) -> tuple[OffboardLocation, ...]:
    """The exact, ordered list of locations :func:`offboard` handles (read-only)."""
    run = runner or _run
    locs: list[OffboardLocation] = []
    for label in _launch_labels(config):
        p = _plist_path(label)
        locs.append(
            OffboardLocation("launch-agent", str(p), p.exists(), f"launchctl bootout {label} + remove plist")
        )
    app = _launcher_bundle()
    if app is not None and app.exists():
        # The TCC-approved launcher left behind is a standing grant (review deploy-ops-offboard).
        locs.append(OffboardLocation("launcher-app", str(app), True, "remove (after the LaunchAgents)"))
        ident = launchd.launcher_identifier(app)
        locs.append(OffboardLocation("tcc-grant", f"tcc:{ident}", True, f"tccutil reset All {ident}"))
    for acct in _keychain_accounts(keychain_service, keychain, run):
        locs.append(
            OffboardLocation(
                "keychain-item", f"keychain:{keychain_service}/{acct}", True, "delete-generic-password"
            )
        )
    for kind, p in (("cache-dir", config.cache_dir), ("log-dir", config.log_dir)):
        e = expand(p)
        locs.append(OffboardLocation(kind, str(e), e.exists(), "remove"))
    keep = "keep (purge_data=false): hand to the retention owner"
    docs = expand(config.docs_repo)
    locs.append(OffboardLocation("docs-repo", str(docs), docs.exists(), "remove" if purge_data else keep))
    cfg_path = expand(config.config_path)
    locs.append(
        OffboardLocation("config-file", str(cfg_path), cfg_path.exists(), "remove" if purge_data else keep)
    )
    policy_file = cfg_path.parent / POLICY_FILE_NAME
    if policy_file.exists():
        locs.append(OffboardLocation("config-file", str(policy_file), True, "remove" if purge_data else keep))
    ctx = cfg_path.parent
    for src in config.sources:
        if src.kind is SourceKind.INBOX and src.path is not None and is_under(expand(src.path), ctx):
            inbox = expand(src.path)
            locs.append(
                OffboardLocation("inbox-dir", str(inbox), inbox.exists(), "remove" if purge_data else keep)
            )
    state = expand(config.state_dir)
    locs.append(OffboardLocation("state-dir", str(state), state.exists(), "remove"))
    for kind, path in _uv_tool_paths():
        if path.exists() or path.is_symlink():
            locs.append(OffboardLocation(kind, str(path), True, "remove (uv tool uninstall agentsync)"))
    return tuple(locs)


def _launcher_bundle() -> Path | None:
    """The installed launcher bundle ($AGENTSYNC_LAUNCHER or ~/Applications/AgentSyncLauncher.app)."""
    raw = os.environ.get(launchd.LAUNCHER_ENV, "").strip()
    if raw.lower() == "none":
        return None
    if raw:
        exe = Path(raw).expanduser()
        return launchd.launcher_app(exe) or (exe if exe.suffix == ".app" else None)
    return launchd.default_launcher_app()


def _uv_tool_paths() -> list[tuple[str, Path]]:
    """Where ``uv tool install agentsync`` put the program: its environment, then the bin shim."""
    tool_dir = Path(os.environ.get("UV_TOOL_DIR") or Path.home() / ".local" / "share" / "uv" / "tools")
    bin_dir = Path(os.environ.get("UV_TOOL_BIN_DIR") or Path.home() / ".local" / "bin")
    return [("uv-tool-env", expand(tool_dir) / "agentsync"), ("uv-tool-shim", expand(bin_dir) / "agentsync")]


def _safe_to_remove(path: Path) -> str | None:
    """Why ``path`` must never be removed wholesale (None = fine)."""
    p = expand(path)
    home = Path.home()
    if is_cloud_path(p):
        return "inside ~/Library/CloudStorage"
    if len(p.parts) < 3 or p in (home, *home.parents):
        return "too close to / or $HOME"
    return None


def offboard(
    config: Config,
    *,
    purge_data: bool = False,
    dry_run: bool = True,
    confirm: str | None = None,
    gov: GovernanceConfig | None = None,
    keychain_service: str = KEYCHAIN_SERVICE,
    keychain: Path | None = None,
    runner: Runner | None = None,
    launchd_uninstall: Callable[[str], bool] | None = None,
) -> OffboardReport:
    """Uninstall: list (dry run, the default) or remove every local copy agentsync made.

    Destructive only with ``dry_run=False`` AND ``confirm`` equal to the docs repo path; refused while any
    hold is active.  Order: LaunchAgents, Keychain items, cache, logs, (docs repo, sources.toml when
    ``purge_data``), state dir last (it holds the lock, taken first).  Idempotent.
    """
    gov = gov or load_governance(config.config_path)
    run = runner or _run
    locs = offboard_plan(
        config, purge_data=purge_data, keychain_service=keychain_service, keychain=keychain, runner=run
    )
    sp = config.state_paths
    holds = active_holds(sp.root, gov)
    manual = [
        "Revoke the refresh tokens: ask IT to revoke sessions for your account, or sign out everywhere at "
        "https://myaccount.microsoft.com (deleting the Keychain item does not revoke them).",
        "Time Machine snapshots taken before the exclusions may hold copies: check `tmutil listbackups`; "
        "deleting a backup needs an administrator.",
        "Clones, remotes and backups made from the docs repo are copies no local step can reach.",
        f"Export {audit_path(sp.root)} to the retention owner before the state dir is removed.",
        "Remove agentsync-launcher from System Settings > Privacy & Security > Full Disk Access / Files and "
        "Folders if it is listed; on a managed Mac ask IT to withdraw any PPPC profile naming it.",
    ]
    if not purge_data:
        manual.append(f"The docs repo {expand(config.docs_repo)} is kept: hand it to the retention owner.")
    if holds:
        manual.insert(0, "BLOCKED: " + "; ".join(h.describe() for h in holds))
    if dry_run:
        return OffboardReport(True, locs, manual_steps=tuple(manual))
    expected = str(expand(config.docs_repo))
    if confirm != expected:
        raise GovernanceError(f"offboarding removes data: pass confirm={expected!r} (the docs repo path)")
    _refuse_if_held(holds, "offboarding")
    uninstall = launchd_uninstall or _default_launchd_uninstall
    removed: list[str] = []
    errors: list[str] = []
    for loc in locs:
        if loc.kind != "launch-agent":
            continue
        label = Path(loc.location).name.removesuffix(".plist")
        try:
            if uninstall(label):
                removed.append(loc.location)
        except OSError as exc:
            errors.append(f"{label}: {exc}")
    lock = SingleWriterLock(sp.lock, _LOCK_LABEL) if sp.root.is_dir() else None
    if lock is not None:
        lock.acquire()
    try:
        for loc in locs:
            if loc.kind == "launcher-app":
                p = Path(loc.location)
                why = _safe_to_remove(p)
                if why:
                    errors.append(f"{p}: not removed ({why})")
                elif p.exists():
                    _rmtree(p)
                    removed.append(str(p))
            elif loc.kind == "tcc-grant":
                ident = loc.location.split(":", 1)[1]
                cp = run([_TCCUTIL, "reset", "All", ident])
                if cp.returncode == 0:
                    removed.append(loc.location)
                else:
                    errors.append(f"{loc.location}: tccutil rc {cp.returncode}: {cp.stderr.strip()}")
            elif loc.kind == "keychain-item":
                acct = loc.location.split("/", 1)[1]
                argv = [_SECURITY, "delete-generic-password", "-s", keychain_service, "-a", acct]
                argv += [str(keychain)] if keychain else []
                cp = run(argv)
                while cp.returncode == 0:  # duplicates: delete until "not found" (44)
                    if loc.location not in removed:
                        removed.append(loc.location)
                    cp = run(argv)
                if cp.returncode != 44:
                    errors.append(f"{loc.location}: security rc {cp.returncode}: {cp.stderr.strip()}")
            elif loc.kind in ("cache-dir", "log-dir", "docs-repo", "config-file", "inbox-dir", "state-dir"):
                if not loc.action.startswith("remove"):
                    continue
                p = Path(loc.location)
                why = _safe_to_remove(p) if loc.kind != "config-file" else None
                if why:
                    errors.append(f"{p}: not removed ({why})")
                    continue
                if loc.kind == "docs-repo" and p.exists() and not (p / ".git").exists():
                    errors.append(f"{p}: not removed (not a git repo; refusing to guess)")
                    continue
                if p.exists() or p.is_symlink():
                    _rmtree(p)
                    removed.append(str(p))
    finally:
        if lock is not None:
            with contextlib.suppress(OSError):
                lock.release()
    for loc in locs:  # the program itself goes last (this process may be running from it)
        if loc.kind in ("uv-tool-env", "uv-tool-shim"):
            p = Path(loc.location)
            why = _safe_to_remove(p)
            if why:
                errors.append(f"{p}: not removed ({why})")
            elif p.is_symlink() or p.is_file():
                p.unlink()
                removed.append(str(p))
            elif p.exists():
                _rmtree(p)
                removed.append(str(p))
    log.warning("governance: offboarded; removed %d location(s), %d error(s)", len(removed), len(errors))
    return OffboardReport(False, locs, tuple(removed), tuple(errors), tuple(manual))


def _default_launchd_uninstall(label: str) -> bool:
    from agentsync.ops import launchd  # noqa: PLC0415 - only needed on a real uninstall

    return launchd.uninstall(label)
